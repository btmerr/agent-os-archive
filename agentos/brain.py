"""Callable, graph-durable operator loop.

A caller supplies intent and drives one progress turn whenever it wants the
operator to observe the system and choose one action.  Continuation depends on
authoritative Agent OS progress, never on an action counter.
"""

from __future__ import annotations
from .storage.node_reads import iter_select

import hashlib
import json
import re
import threading
import time
from collections.abc import Container, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable

from .brain_persona import compact_provenance
from .planning_amendments import schema as _amendment_schema
from .planning_amendments import normalize_operator_proposal

from . import policy as policy_mod
from . import product_gate, spec_gate
from . import brain_trust, brain_autopilot, brain_planning, brain_landing
from . import brain_delegation
from .service import RESPIN_CAUSE_TAGS
from . import sense_loop, brain_tools
from .brain_driver import phase as _phase, turn_phase_timing
from .storage.project_graph import nodes_by_id
from .storage.node_reads import select as native_nodes
from .storage.database import budgeted
from .goal_contract import parse_goal_contract
from . import brain_browser
from . import goal_acceptance
from .brain_senses import BrainSenses, SenseError
from . import brain_transport_health
from .flight_recorder import redact as _redact_shared_secrets
from .oracle.transport import (
    _claude_oauth_token, _redact_claude_oauth_token, strict_response_schema,
)
from .product_copy import consumer_title
from .projections import canonical_mission_rows
from .prompt_registry import assembled_ref, register as register_prompt, text_digest
from .repo_identity import RepositoryIdentityError, resolve_repository_identity
from .routing_ledger import build_oracle_gap
from .intent_trace import (
    resolve_conversation_idea, resolve_origin_idea,
    resolve_planning_conversation,
)


BRAIN_EPOCH = 2
_GRAPH_ID_RE = re.compile(r"(?<![0-9A-Z])[0-9A-HJKMNP-TV-Z]{26}(?![0-9A-Z])",
                          re.IGNORECASE)


def _message_classification(classified: dict, mode: str, message: str) -> dict:
    """Keep owner commands authoritative over the client's message mode."""
    if mode == "message" or classified["classification"] in {
        "delegate_approvals", "goal_lifecycle", "goal_supersede",
        "intent_replacement",
    }:
        return classified
    return {"classification": mode, "statement": message.strip()}


def _load_brain_doctrine_text() -> str:
    """Load the curated, digest-pinned shepherd doctrine.

    No optional retrieval, no silent fallback: the corpus entry must exist
    and be readable, otherwise brain prompts must fail visibly rather than
    silently sending a doctrine-free prompt.
    """
    # Corpus contract: corpus/brain-doctrine.md is repository instruction
    # authority; its body (after front-matter) is the prompt template text.
    repo_root = Path(__file__).resolve().parents[1]
    path = repo_root / "corpus" / "brain-doctrine.md"
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception as exc:  # pragma: no cover — exercised via missing-file test
        raise RuntimeError(f"brain doctrine unavailable: {path} ({exc})") from exc
    # Strip YAML front-matter delimited by --- lines.
    if raw.startswith("---\n"):
        end = raw.find("\n---", 4)
        if end != -1:
            # Find the newline after the closing --- line.
            closing_end = raw.find("\n", end + 4)
            if closing_end != -1:
                raw = raw[closing_end + 1 :]
            else:
                raw = ""
    text = raw.strip()
    if not text:
        raise RuntimeError(f"brain doctrine empty: {path}")
    return text


_BRAIN_DOCTRINE_TEXT = _load_brain_doctrine_text()
_BRAIN_DOCTRINE_BODY_MARKER = "{{BRAIN_DOCTRINE_BODY}}"
_BRAIN_DOCTRINE_SCAFFOLD = (
    "\n\n" + _BRAIN_DOCTRINE_BODY_MARKER + "\n\n"
)
BRAIN_DOCTRINE_TEMPLATE = register_prompt(
    "brain.doctrine", 5, _BRAIN_DOCTRINE_SCAFFOLD)


def _interpolate_brain_doctrine(doctrine_text: str) -> str:
    """Render the stable prompt scaffold with one exact doctrine body."""
    return BRAIN_DOCTRINE_TEMPLATE.text.replace(
        _BRAIN_DOCTRINE_BODY_MARKER, doctrine_text)


def _assembled_brain_ref(prompt: str, doctrine_text: str) -> dict:
    return assembled_ref(
        BRAIN_DOCTRINE_TEMPLATE,
        prompt,
        doctrine_digest=text_digest(doctrine_text),
    )


class BrainError(RuntimeError):
    """Stable, fail-closed errors at the operator boundary."""

    def __init__(self, code: str, detail: object = None) -> None:
        self.code, self.detail = code, detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def _strict_object(properties: dict, *, nullable: bool = False) -> dict:
    """An OpenAI-strict object: closed, with every property required.

    Optional values are represented by nullable property schemas.  The Brain
    validator then removes those null sentinels before applying the existing
    action vocabulary, so providers without strict structured output may keep
    omitting them.
    """
    return {
        "type": ["object", "null"] if nullable else "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


_STATEMENT_SCHEMA = _strict_object({"statement": {"type": "string"}})
_EVIDENCE_SCHEMA = _strict_object({
    "label": {
        "type": "string",
        "enum": ["Observed", "Reported", "Inferred", "Unknown"],
    },
    "statement": {"type": "string"},
})
_PRODUCT_GATE_SCHEMA = _strict_object({
    "fast_lane": _strict_object({
        "kind": {
            "type": "string",
            "enum": ["known_defect", "accepted_parity"],
        },
        "evidence_id": {"type": ["string", "null"]},
        "precedent_decision_id": {"type": ["string", "null"]},
    }, nullable=True),
    "frame": _strict_object({
        "settled_by_owner": {
            "type": "array", "items": _STATEMENT_SCHEMA,
        },
        "open_decisions": {
            "type": "array", "items": _STATEMENT_SCHEMA,
        },
        "evidence": {"type": "array", "items": _EVIDENCE_SCHEMA},
        "owner_authority_decision_id": {"type": "string"},
    }, nullable=True),
}, nullable=True)


#: A sense is an observation request, not an action: the runtime answers it
#: inside the turn and asks again. It therefore belongs only to the schemas
#: whose turn actually runs the sense loop. The batch path has no such loop,
#: so it must never be offered one.
_SENSE_TARGET_SCHEMA = _strict_object({
    "sense": {"type": "string"},
    "args": _strict_object({
        "path": {"type": "string"},
        "pattern": {"type": "string"},
        "commit": {"type": "string"},
        "mission_id": {"type": "string"},
        "run_id": {"type": "string"},
        "job_id": {"type": ["string", "null"]},
        "node_id": {"type": ["string", "null"]},
        "offset": {"type": ["integer", "null"]},
        "expected_digest": {"type": ["string", "null"]},
        "limit": {"type": "integer"},
        "max_lines": {"type": "integer"},
        "session_id": {"type": ["string", "null"]},
        "observation_event_id": {"type": ["string", "null"]},
        "work_id": {"type": ["string", "null"]},
        "relative_route": {"type": ["string", "null"]},
        "direction": {"type": ["string", "null"]},
        "kind": {"type": ["string", "null"]},
        "width": {"type": ["integer", "null"]},
        "height": {"type": ["integer", "null"]},
    }),
})

_ACTION_NAMES = [
    "submit_idea", "plan_queued", "approve", "start_run",
    "retry_run", "retry_delivery", "gate_spec", "retry_pipeline",
    "land", "reply", "answer_decision", "report_only", "cancel",
    "queue_gate_repair", "hold", "reconcile_planning", "retry_planning", "browser_act",
]

_ACTION_TARGETS = [
    brain_browser.action_schema(_strict_object),
    _strict_object({"conversation_id": {"type": "string"}, "message": {"type": "string"},
                    "expected_conversation_id": {"type": "string"},
                    "amendments": _amendment_schema(_strict_object)}),
    _strict_object({"job_id": {"type": "string"},
                    "expected_version": {"type": "integer"}}),
    _strict_object({"text": {"type": "string"},
                    "evidence_id": {"type": ["string", "null"]},
                    "engine": {"type": "string"},
                    "product_gate": _PRODUCT_GATE_SCHEMA}),
    _strict_object({"idea_id": {"type": "string"},
                    "engine": {"type": "string"},
                    "execution_engine": {"type": ["string", "null"]},
                    "review_engine": {"type": ["string", "null"]},
                    "product_gate": _PRODUCT_GATE_SCHEMA}),
    *[_strict_object({"mission_id": {"type": "string"}})
      for _ in range(7)],
    # cancel: a delivered (DRAFT_READY) Build is only cancelled as superseded.
    _strict_object({"mission_id": {"type": "string"},
                    "superseded_by": {"type": ["string", "null"]},
                    "reason": _strict_object({
                        "tag": {"type": "string", "enum": sorted(RESPIN_CAUSE_TAGS)},
                        "note": {"type": ["string", "null"]}}, nullable=True)}),
    _strict_object({"conversation_id": {"type": "string"},
                    "message": {"type": "string"}}),
    _strict_object({"decision_id": {"type": "string"},
                    "choice": {"type": "string"}}),
    _strict_object({"candidate_sha": {"type": "string"},
                    "verdict_digest": {"type": "string"}}),
    _strict_object({"message": {"type": "string"}}),
    _strict_object({"idea_id": {"type": "string"},
                    "until_mission_id": {"type": "string"},
                    "reason": {"type": "string"}}),
]

ACTION_SCHEMA = strict_response_schema("brain.conversation", _strict_object({
    "action": {"type": "string", "enum": list(_ACTION_NAMES)},
    "target": {"anyOf": list(_ACTION_TARGETS)},
    "rationale": {"type": "string"},
    "ask_first": {"type": "boolean"},
    "message": {"type": ["string", "null"]},
}))

#: The Operator's conversation turn: the one Operator path that runs the
#: sense loop, so the one Operator schema that may name a sense.
CONVERSATION_SCHEMA = strict_response_schema(
    "brain.conversation_senses", _strict_object({
        "action": {"type": "string", "enum": [*_ACTION_NAMES, "sense", "continue_investigation"]},
        "target": {"anyOf": [*_ACTION_TARGETS, _SENSE_TARGET_SCHEMA]},
        "rationale": {"type": "string"},
        "ask_first": {"type": "boolean"},
        "message": {"type": ["string", "null"]},
    }))

ASSISTANT_SCHEMA = strict_response_schema("brain.assistant", _strict_object({
    # Operational work is handed to the Operator, under its existing authority.
    "action": {"type": "string", "enum": ["report_only", "sense", "request_operator"]},
    "target": {"anyOf": [
        _strict_object({"message": {"type": "string"}}),
        _SENSE_TARGET_SCHEMA,
    ]},
    "rationale": {"type": "string"},
    "ask_first": {"type": "boolean"},
    "message": {"type": ["string", "null"]},
}))

_BATCH_ACTION_PROPERTIES = {
    **ACTION_SCHEMA["properties"],
    "mission_id": {"type": "string"},
    "mission_version": {"type": "string"},
}
BATCH_ACTION_SCHEMA = _strict_object(_BATCH_ACTION_PROPERTIES)
BATCH_SCHEMA = strict_response_schema("brain.monitor", _strict_object({
    "world_digest": {"type": "string"},
    "mission_actions": {"type": "array", "items": BATCH_ACTION_SCHEMA},
    "actions": {"type": "array", "items": CONVERSATION_SCHEMA},
}))

#: Owner-facing prose accompanying any action ("the voice"); bounded so a
#: runaway model cannot flood the thread.
MESSAGE_MAX_CHARS = 1200

#: Fixed length of the sanitized response head persisted when a model
#: response is rejected at the parsing/schema boundary. Bounded so a
#: rejected reply — prose, quota output, or worse — cannot flood the
#: graph; a truncated head says so inside the same fixed length.
RESPONSE_HEAD_MAX_CHARS = 240

#: Marker appended (within the fixed length) when the head omits content.
_RESPONSE_HEAD_TRUNCATED = "…[truncated]"

_TARGETS = {
    "browser_act": ({"session_id": str, "observation_event_id": str, "browser_action": dict,
                     "native_intent": dict, "authorization_id": str},
                    {"session_id", "observation_event_id", "browser_action"}),
    "reconcile_planning": ({"job_id": str, "expected_version": int}, {"job_id", "expected_version"}),
    "retry_planning": ({"job_id": str, "expected_version": int}, {"job_id", "expected_version"}),
    "request_operator": ({"message": str}, {"message"}),
    "submit_idea": ({"text": str, "engine": str, "product_gate": dict, "evidence_id": str},
                    {"text", "engine"}),
    "plan_queued": ({"idea_id": str, "engine": str, "product_gate": dict,
                     "execution_engine": str, "review_engine": str},
                    {"idea_id", "engine"}),
    "approve": ({"mission_id": str}, {"mission_id"}),
    "start_run": ({"mission_id": str}, {"mission_id"}),
    "retry_run": ({"mission_id": str}, {"mission_id"}),
    "retry_delivery": ({"mission_id": str}, {"mission_id"}),
    "gate_spec": ({"mission_id": str}, {"mission_id"}),
    "retry_pipeline": ({"mission_id": str}, {"mission_id"}),
    "land": ({"mission_id": str}, {"mission_id"}),
    "reply": ({"conversation_id": str, "message": str, "expected_conversation_id": str, "amendments": dict},
              {"conversation_id", "message"}),
    "answer_decision": ({"decision_id": str, "choice": str},
                        {"decision_id", "choice"}),
    "report_only": ({"message": str}, {"message"}),
    "cancel": ({"mission_id": str, "superseded_by": str, "reason": dict},
               {"mission_id"}),
    "queue_gate_repair": (
        {"candidate_sha": str, "verdict_digest": str},
        {"candidate_sha", "verdict_digest"}),
    "hold": ({"idea_id": str, "until_mission_id": str, "reason": str},
             {"idea_id", "until_mission_id", "reason"}),
}
#: Effects that are one service call on a mission id, dispatched by name.
_SERVICE_MISSION_CALLS = frozenset(
    {"retry_run", "retry_delivery", "retry_pipeline", "cancel"})

#: Observation requests one conversation turn may make before it must
#: answer the owner. The ceiling is the anti-runaway rule: a turn that
#: cannot decide within it must report what it learned instead of looping.
#:
#: `sense` is deliberately absent from _TARGETS: the sense loop consumes an
#: observation request before validation, so any `sense` that reaches the
#: validator escaped its loop and must be rejected, not executed.
MAX_SENSES_PER_TURN = sense_loop.MAX_SENSES_PER_TURN

_MISSION_ACTIONS = frozenset({
    "approve", "start_run", "retry_run", "retry_delivery", "gate_spec",
    "retry_pipeline", "land", "reply", "answer_decision", "report_only",
    "cancel",
})
_MISSION_TARGET_ACTIONS = frozenset({
    "approve", "start_run", "retry_run", "retry_delivery", "gate_spec",
    "retry_pipeline", "land", "cancel",
})
#: Proposal fields carried verbatim onto an authorization Decision and back
#: onto the proposal when a human authorizes it, so a held action executes
#: exactly what was proposed.
_CARRIED_PROPOSAL_FIELDS = (
    "mission_id", "mission_version", "world_digest",
    "advance_after_approval", "spec_correction", "spec_shape_rationale")


def _require_cancel_reason(target: Mapping) -> None:
    """A superseding cancel needs a reason the service accepts; the Brain's
    own tags ("superseded", "superseded_by_merged") failed every such cancel
    on 2026-11-05 and 11-06, so a bad one is corrected before dispatch."""
    if not target.get("superseded_by"):
        return
    reason = target.get("reason") if isinstance(target.get("reason"), Mapping) else {}
    if reason.get("tag") not in RESPIN_CAUSE_TAGS or (
            reason.get("tag") == "other" and not str(reason.get("note") or "").strip()):
        raise BrainError("brain.cancel_reason_invalid", {
            "allowed_tags": sorted(RESPIN_CAUSE_TAGS), "other_needs_note": True})


def _mission_call_args(action: str, target: Mapping) -> dict:
    """Service kwargs; a cancel naming no successor sends its note, else
    its tag, as a text reason."""
    if action != "cancel" or target.get("superseded_by"):
        return _present(target, "superseded_by", "reason")
    reason = target.get("reason")
    reason = reason if isinstance(reason, Mapping) else {}
    text = (str(reason.get("note") or "").strip()
            or str(reason.get("tag") or "").strip())
    return {"reason": text} if text else {}


def _present(source: Mapping, *keys: str) -> dict:
    """The truthy subset of `keys` (default: every key) in `source` — the
    shape every optional recorded field uses."""
    return {key: source[key] for key in (keys or source) if source.get(key)}


def _drop_cancel_nulls(action: object, target: object) -> object:
    """Remove a cancel target's strict null sentinels before validation."""
    if action != "cancel" or not isinstance(target, dict):
        return target
    target = {key: value for key, value in target.items() if value is not None
              or key not in {"superseded_by", "reason"}}
    reason = target.get("reason")
    if isinstance(reason, dict) and reason.get("note", "") is None:
        target["reason"] = dict(reason)
        del target["reason"]["note"]
    return target


def _authorization_card(proposal: Mapping, voice: str) -> dict:
    action = str(proposal['action'])
    mission_id = proposal.get('mission_id') or (proposal.get('target') or {}).get('mission_id')
    if action not in {'approve', 'gate_spec'} or not mission_id:
        spoken = action.replace('_', ' ')
        return {'title': f'Allow Operator Brain to {spoken}?',
                'question': f'{voice} — proposes to {spoken}: {_canonical(proposal["target"])}'}
    starts = bool(proposal.get('advance_after_approval'))
    start_text = ' and lets Operator Brain start the build at once' if starts else ''
    return {
        'title': ('Approve this plan and let Operator Brain start the build?' if starts
                  else 'Approve this plan through Operator Brain?'),
        'question': (f'Authorizing approves Build {mission_id} exactly as it is scoped now '
                     f'(its current plan digest and base commit){start_text}. '
                     "This is the plan's approval; there is no second approve step. "
                     f'Rejecting leaves the plan waiting for you. Why now: {voice}'),
        'option_labels': {'authorize': 'Approve and start' if starts else 'Approve plan',
                          'reject': 'Not now'},
        'option_effects': {
            'authorize': 'Approves the plan exactly as scoped' + (
                ' and starts the build.' if starts else '.'),
            'reject': 'Leaves the plan waiting; nothing is approved or started.'},
    }


def _branch_fields(branch_id: str | None, branch_origin_id: str | None) -> dict:
    """Conversation-branch identifiers, kept only when the turn carries them."""
    return _present({"branch_id": branch_id,
                     "branch_origin_id": branch_origin_id})


def _low_success_shape(readiness: Mapping) -> bool:
    """Whether a readiness verdict carries the advisory spec_shape check's
    measured low-success shape band. The check stays a warning and never
    blocks readiness; only the Brain's own reaction changes."""
    return any(
        isinstance(check, Mapping) and check.get("id") == "spec_shape"
        and (check.get("status") == "advisory-findings"
             or (check.get("evidence") or {}).get("low_success_shape") is True)
        for check in readiness.get("checks") or ())


_ACTION_LABELS = {
    "submit_idea": "Add Work",
    "plan_queued": "Prepare a Build",
    "retry_planning": "Retry planning",
    "approve": "Approve Build",
    "start_run": "Start Build",
    "retry_run": "Retry Build",
    "retry_delivery": "Retry delivery",
    "gate_spec": "Approve Build",
    "retry_pipeline": "Resume pipeline",
    "land": "Land Build",
    "reply": "Reply to planning",
    "answer_decision": "Answer decision",
    "report_only": "Share an update",
    "hold": "Hold an idea",
    "cancel": "Cancel Build",
    "queue_gate_repair": "Create gate repair Work",
    "pause": "Pause goal",
    "resume": "Resume goal",
    "complete": "Complete goal",
}


def _brain_summary(value: object, fallback: str = "Update recorded") -> str:
    return consumer_title(value, fallback=fallback, limit=160)


def _brain_detail(value: object, *primary: object) -> str | None:
    source = str(value or "").strip()
    if not source:
        return None
    normalized = " ".join(source.split())
    if normalized in {" ".join(str(item or "").split()) for item in primary}:
        return None
    return source


def _action_label(value: object) -> str | None:
    action = str(value or "")
    return _ACTION_LABELS.get(action)


def _brain_result(value: object, action: object, label: str, fallback: str) -> str:
    text = str(value or "").strip()
    raw_action = str(action or "")
    for prefix in (raw_action, raw_action.replace("_", " ")):
        if prefix and text.casefold().startswith(prefix.casefold()):
            text = label + text[len(prefix):]
            break
    return _brain_summary(text, fallback)


def _structured_thread_entry(entry: dict, payload: dict | None = None) -> dict:
    """Add the shared primary reading order without dropping raw narration."""
    payload = payload or {}
    kind = str(entry.get("kind") or "")
    raw = str(entry.get("text") or "")
    action_label = _action_label(entry.get("action"))
    displayed_action_label = (
        "Review Build"
        if kind == "authorization" and entry.get("action") == "approve"
        else action_label
    )
    state_label = None
    reason = None
    result = None
    consequence = None

    if entry.get("superseded") is True:
        state_label = "Superseded"
    if kind in {"follow_up", "steer"}:
        summary = _brain_summary(
            raw, "Approach change recorded" if kind == "steer"
            else "Follow-up recorded")
        if kind == "steer" and entry.get("active_branch") is True:
            state_label = "Current approach"
            consequence = "Brain will use this branch for future planning."
        elif entry.get("queued") is True:
            if entry.get("queue_state") == "ready":
                state_label = "Ready"
                consequence = (
                    "Brain can consider this approach now."
                    if kind == "steer" else "Brain can use this follow-up now.")
            else:
                state_label = "Queued"
                consequence = (
                    "Brain will consider this change after the current Build settles."
                    if kind == "steer"
                    else "Brain will use this after the current Build settles.")
        else:
            state_label = "Delivered"
    elif (kind == "decision" and action_label
            and entry.get("action") != "report_only"):
        summary = f"Proposed action: {action_label}"
        reason = _brain_summary(raw, "Brain has a proposed next step")
    elif kind == "authorization":
        summary = displayed_action_label or "Review Brain request"
        reason = _brain_summary(
            payload.get("rationale") or payload.get("message") or raw,
            "Brain needs your direction before it continues",
        )
        if entry.get("answered") is True:
            choice = str(entry.get("choice") or "answered")
            receipt_status = str(
                (entry.get("receipt") or {}).get("status") or "")
            state_label = {
                "accepted": "Authorized",
                "succeeded": "Completed",
                "failed": "Couldn’t finish",
                "stale": "Needs review",
                "declined": "Rejected",
                "withdrawn": "Withdrawn",
            }.get(receipt_status) or {
                "authorize": "Authorized", "reject": "Rejected",
                "withdrawn": "Withdrawn",
            }.get(choice, choice.replace("_", " ").capitalize())
            consequence = {
                "accepted": (
                    "Authorization is recorded; Brain has not completed "
                    "the action yet."),
                "failed": "The authorized action failed and changed nothing.",
                "stale": (
                    "The authorized action had no effect because its "
                    "observed state changed."),
            }.get(receipt_status)
        else:
            state_label = "Waiting for you"
            consequence = "Brain will wait until you review this decision."
    elif kind == "waiting":
        summary = "Waiting for your decision"
        state_label = "Waiting for you"
    elif kind == "action_stale":
        summary = "Build changed before Brain could act"
        state_label = "No action taken"
        consequence = "Ask Brain again to evaluate the latest Build state."
    elif kind == "action" and action_label and entry.get("action") != "report_only":
        failed = entry.get("status") == "failure"
        summary = f"{action_label} couldn’t finish" if failed else f"{action_label} completed"
        state_label = "Couldn’t finish" if failed else "Completed"
        result = _brain_result(
            raw, entry.get("action"), action_label, state_label)
    else:
        summary = _brain_summary(raw)
        if entry.get("status") == "failure":
            state_label = "Couldn’t finish"
        elif entry.get("status") == "success" and kind != "action":
            state_label = "Completed"

    return {
        **entry,
        "summary": summary,
        **({"reason": reason} if reason else {}),
        **({"action_label": displayed_action_label}
           if displayed_action_label and entry.get("action") != "report_only" else {}),
        **({"result": result} if result else {}),
        **({"state_label": state_label} if state_label else {}),
        **({"consequence": consequence} if consequence else {}),
        **({"detail": detail} if (
            detail := _brain_detail(raw, summary, reason, result)) else {}),
    }


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _response_text(response: object) -> str:
    """The raw reply text exactly as the parsing boundary saw it."""
    if isinstance(response, (dict, list)):
        return _canonical(response)
    value = getattr(response, "message", response)
    return value if isinstance(value, str) else str(value or "")


def _sanitized_response_head(response: object) -> str:
    """Fixed-length, secret-safe head of a rejected raw model response.

    Order is deliberate: the transport's exact Claude OAuth-token rule
    runs first, then the shared bearer/GitHub-token/AWS-key redactor, and
    only then is the head truncated — a secret can never survive inside
    the persisted prefix, and the head never exceeds
    ``RESPONSE_HEAD_MAX_CHARS``.
    """
    try:
        token = _claude_oauth_token()
    except Exception:
        # Failure recording must never fail: an unreadable credential file
        # degrades redaction of that one token, never the failure record.
        token = None
    clean = _redact_shared_secrets(
        _redact_claude_oauth_token(_response_text(response), token)).strip()
    if len(clean) <= RESPONSE_HEAD_MAX_CHARS:
        return clean
    return (clean[: RESPONSE_HEAD_MAX_CHARS - len(_RESPONSE_HEAD_TRUNCATED)]
            + _RESPONSE_HEAD_TRUNCATED)


#: Codes that reject an Assistant conversation reply itself. Operator monitor
#: turns use the durable correction episode for every pre-effect validation
#: failure, including these shape errors and deterministic policy feedback.
_RESPONSE_SHAPE_CODES = frozenset({
    "brain.response_invalid_json",
    "brain.response_schema_invalid",
    "brain.assistant_action_forbidden",
    "brain.sense_budget_exhausted",
    "brain.target_outside_goal",
    "brain.batch_schema_invalid",
    "brain.action_unknown",
    "brain.target_invalid",
    "brain.world_stale",
    "brain.mission_target_duplicate",
    "brain.mission_target_invented",
    "brain.mission_version_stale",
    "brain.mission_action_invalid",
    "brain.mission_binding_mismatch",
    "brain.mission_action_missing",
    "brain.decision_target_stale",
    "brain.unbound_mission_action",
})


_REJECTION_REPORTS = {
    "brain.response_invalid_json":
        "The model's reply was not JSON, so Brain rejected it; "
        "no action was taken.",
    "brain.response_schema_invalid":
        "The model's reply did not match the required response schema, "
        "so Brain rejected it; no action was taken.",
    "brain.batch_schema_invalid":
        "The model's reply did not match the required response schema, "
        "so Brain rejected it; no action was taken.",
    "brain.sense_budget_exhausted":
        "The turn used every observation it was allowed and still asked to "
        "look instead of answering, so Brain rejected it; nothing was "
        "observed beyond the budget and no action was taken.",
}


def _rejection_report(error: "BrainError") -> str:
    return _REJECTION_REPORTS.get(
        error.code,
        f"The model's reply failed validation ({error.code}), so Brain "
        "rejected it; no action was taken.")


_NOT_JUDGED = ("No proposal in the batch was executed and the other proposals "
               "were not judged, so they can be proposed again.")


@contextmanager
def _refusing_proposal(list_name: str, index: int, raw: object):
    """Tag a refusal with the one proposal that refused its whole batch."""
    try:
        yield
    except BrainError as error:
        raw = raw if isinstance(raw, Mapping) else {}
        error.refused_proposal = {"list": list_name, "index": index,
                                  "action": raw.get("action"), "target": raw.get("target")}
        raise


def _refused_proposal(error: Exception) -> dict | None:
    """The tagged refused proposal, its model-supplied text bounded."""
    refused = getattr(error, "refused_proposal", None)
    if refused is None:
        return None
    return {**refused, "action": _sanitized_response_head(refused["action"]),
            "target": _sanitized_response_head(
                json.dumps(refused["target"], sort_keys=True, default=str))}


def _proposal_feedback_report(error: Exception, repeated: bool) -> str:
    if repeated:
        return ("Brain repeated the same rejected proposal and error; no "
                "action was taken and owner direction is required.")
    refused = _refused_proposal(error)
    if refused is None:
        return ("Brain received pre-effect feedback and will correct its "
                "proposal; no action was taken.")
    return (f"Brain refused the batch because {refused['list']}[{refused['index']}] "
            f"({refused['action']}) failed validation. {_NOT_JUDGED}")


def _refused_proposal_prompt(payload: Mapping) -> dict:
    refused = payload.get("refused_proposal")
    return {"refused_proposal": refused, "batch_note": _NOT_JUDGED} if refused else {}


def _project_turn_feedback(
    event, episode_id: str,
) -> tuple[dict | None, dict | None]:
    payload = event.payload
    if payload.get("kind") == "operator_brain.turn_feedback_exhausted":
        return None, {
            "status": "failure",
            "code": "brain.turn_correction_exhausted",
            "report": str(payload.get("report") or ""),
            "event_id": event.id,
            "turn_episode_id": episode_id,
        }
    if payload.get("kind") != "operator_brain.turn_feedback":
        return None, None
    if payload.get("status") == "failure":
        return None, {
            "status": "failure",
            "code": str(payload.get("code") or "brain.turn_no_progress"),
            "report": str(
                payload.get("report") or "Brain could not correct its proposal."),
            "event_id": event.id,
            "turn_episode_id": episode_id,
        }
    if payload.get("phase") == "action":
        effect_status = str(
            payload.get("effect_status") or "confirmed_no_effect")
        instruction = (
            "The action made a partial durable change. Do not repeat the "
            "completed part. Re-read the fresh state and choose the next "
            "legal action."
            if effect_status == "partial" else
            "The host proved that the action made no consequential change. "
            "Correct the exact failure from the fresh state and do not "
            "repeat the rejected action unchanged."
        )
        return {
            "turn_episode_id": episode_id,
            "attempt": payload.get("attempt"),
            "phase": "action",
            "action": payload.get("action"),
            "action_event_id": payload.get("action_event_id"),
            "effect_status": effect_status,
            "error_code": payload.get("error_code"),
            "error_detail": payload.get("error_detail"),
            "outcome_detail": payload.get("outcome_detail"),
            "feedback_event_id": event.id,
            "instruction": instruction,
        }, None
    return {
        "turn_episode_id": episode_id,
        "attempt": payload.get("attempt"),
        "phase": "proposal",
        "error_code": payload.get("error_code"),
        "error_detail": payload.get("error_detail"),
        "rejected_response_head": payload.get("response_head"),
        **_refused_proposal_prompt(payload),
        "feedback_event_id": event.id,
        "instruction": (
            "No action effect occurred. Correct this exact error while "
            "preserving valid parts of the prior proposal. Re-read the "
            "fresh state and do not repeat the rejected proposal."),
    }, None


def _has_correctable_result(result: Mapping[str, Any]) -> bool:
    return bool(
        result.get("status") == "correctable"
        or any(item.get("status") == "correctable"
               for item in result.get("results") or []))


_PROGRESS_KEYS = (
    "assignment_targets", "missions", "open_decisions", "planning_jobs",
    "queued_idea_depth", "deploy", "canonical_gate", "recent_history",
    "engine_health", "recovery_diagnoses", "gate_diagnosis", "planning_questions",
    "holds", "agentos_runtime", "landing_jobs", "browser_jobs",
    "repair_progress", "answered_authorization_ids",
)

_PROGRESS_VOLATILE_KEYS = frozenset({
    "accepted_at", "age_seconds", "at", "created_at", "duration_seconds",
    "finished_at", "heartbeat_at", "started_at", "updated_at",
    "wait_age_seconds",
})


def _stable_progress_value(value: object) -> object:
    """Strip presentation clocks while retaining authoritative board facts."""
    if isinstance(value, Mapping):
        return {
            str(key): _stable_progress_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in _PROGRESS_VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_stable_progress_value(item) for item in value]
    return value


def _pending_covers_attention(state, pending) -> bool:
    """Whether every attention-worthy mission already has a pending card."""
    attention_ids = {
        str(row.get("mission_id")) for row in state.get("missions", [])
        if row.get("attention_worthy") is True and row.get("mission_id")
    }
    pending_ids = {
        str((decision.payload.get("target") or {}).get("mission_id"))
        for decision in pending
        if isinstance(decision.payload.get("target"), dict)
        and (decision.payload.get("target") or {}).get("mission_id")
    }
    return not (attention_ids - pending_ids)


class OperatorBrain:
    """One role in the graph-durable Brain team.

    ``assistant`` answers ordinary owner chat and has no action vocabulary.
    ``operator`` owns follow-ups, the standing goal, and operational proposals.
    Separate instances therefore never share provider sessions or compete for
    the same pending turn.
    """

    def __init__(
        self, service, repo_root: str | Path, *, jobs=None,
        transport: str = "claude", model: str | None = None,
        effort: str | None = None,
        actor: str | None = None, role: str = "operator",
        runtime_build: Mapping[str, Any] | None = None,
    ) -> None:
        if role not in {"assistant", "operator"}:
            raise BrainError("brain.role_invalid", role)
        self.service, self.graph, self.jobs = service, service.graph, jobs
        self.runtime_identity = brain_tools.runtime_observation(runtime_build)
        self.repo_root = str(Path(repo_root).resolve())
        self.transport_name, self.model = transport, model
        # The policy-configured transport this instance was built for.
        # ``transport_name`` moves per-turn (failover / recovery); this stays
        # fixed so recovery can always find its way back.
        self._configured_transport = transport
        self.effort = effort
        self.role = role
        self.actor = actor or (
            "brain-assistant" if role == "assistant" else "operator-brain")
        # Both roles read the Operator's durable goal. The Assistant has its
        # own event identity but must not mistake that identity for the goal
        # authority that created lifecycle and target facts.
        self.operator_actor = self.actor if role == "operator" else "operator-brain"
        # One gate linearizes every operational effect with generation and
        # Goal revocation. A second, non-owned gate covers only provider
        # process launch: revocation either wins before spawn or waits until
        # the already-authorized process exists, never for the model's turn.
        self._authority_lock = threading.RLock()
        self._provider_launch_lock = threading.Lock()
        self._generation_retired = False
        # Per-transport CLI session ids (resume optimization only): the
        # durable memory is graph state, so providers stay interchangeable.
        self._session_threads: dict[str, str] = {}
        self._brain_senses: BrainSenses | None = None
        self._queued_count_cache: tuple[
            tuple[int, int], dict[str, int]
        ] | None = None
        self.conversation_model: str | None = None
        self.monitor_model: str | None = None
        transports = service.transports
        if isinstance(transports, Container) and transport not in transports:
            raise BrainError("brain.transport_unavailable", transport)

    def retire_generation(self) -> None:
        """Revoke this resident generation after any begun effect drains."""
        with self._authority_lock:
            with self._provider_launch_lock:
                self._generation_retired = True
                self._session_threads.clear()
        brain_browser.retire(self)

    def _generation_active(self) -> bool:
        return not self._generation_retired

    # -- transport health / failover -------------------------------------
    def _latest_transport_failover_event(self):
        candidates = [
            node for node in self.graph.iter_events_matching(
                kind=brain_transport_health.TRANSPORT_FAILOVER_EVENT_KIND)
            if (node.payload.get("kind")
                == brain_transport_health.TRANSPORT_FAILOVER_EVENT_KIND
                and node.payload.get("brain_epoch") == BRAIN_EPOCH
                and node.payload.get("agent_role") == "operator"
                and self._same_repository(node.payload.get("repo_root")))
        ]
        return max(candidates, key=lambda node: node.id, default=None)

    def active_transport_name(self) -> str:
        """Read-only: this tick's active transport.

        Derived from the newest durable ``brain.transport_failover`` Event
        rather than in-process state, falling back to the policy-configured
        transport. Pure projection — never writes.
        """
        if self.role != "operator":
            return self.transport_name
        event = self._latest_transport_failover_event()
        candidate = (
            str(event.payload.get("new_transport")) if event is not None
            else self._configured_transport)
        transports = self.service.transports
        if isinstance(transports, Container) and candidate not in transports:
            candidate = self._configured_transport
        return candidate

    @staticmethod
    def _capability_row_healthy(row: dict | None) -> bool:
        if not row:
            return False
        eligibility = row.get("eligibility") or {}
        return row.get("state") == "available" and bool(
            eligibility.get("planning"))

    def _transport_capability_healthy(self, name: str) -> bool:
        try:
            capabilities = self.service.engine_capabilities()
        except Exception:
            return False
        row = capabilities.get(name) if isinstance(capabilities, dict) else None
        return self._capability_row_healthy(row)

    def _record_transport_failover(
        self, *, prior_transport: str, new_transport: str, reason: str,
        error_class: str | None,
    ):
        payload = {
            "kind": brain_transport_health.TRANSPORT_FAILOVER_EVENT_KIND,
            "repo_root": self.repo_root,
            "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator",
            "prior_transport": prior_transport,
            "new_transport": new_transport,
            "reason": reason,
            "error_class": error_class,
            "at": time.time(),
        }
        return self.graph.put_node("Event", payload, {"creator": self.operator_actor})

    def _resolve_active_transport(self) -> str:
        """Mutating: resolve and apply this tick's transport.

        Auto-recovers to the policy-configured transport once it reports
        healthy again, recording a second failover Event with
        ``reason="recovered"`` — the durable record failover itself uses.
        """
        candidate = self.active_transport_name()
        configured = self._configured_transport
        if (candidate != configured
                and self._transport_capability_healthy(configured)):
            self._record_transport_failover(
                prior_transport=candidate, new_transport=configured,
                reason="recovered", error_class=None)
            candidate = configured
        self.transport_name = candidate
        return candidate

    def _attempt_transport_failover(self, *, error_class: str) -> None:
        """On a qualifying non-reasoning failure, hop to a healthy, unpinned
        alternate transport eligible for planning, excluding the active one.
        """
        if policy_mod.get_bool("brain.transport_pinned"):
            return
        current = self.transport_name
        try:
            capabilities = self.service.engine_capabilities()
        except Exception:
            return
        if not isinstance(capabilities, dict):
            return
        transports = self.service.transports
        candidates = sorted(
            name for name in (set(capabilities) & set(transports))
            if name != current
            and self._capability_row_healthy(capabilities.get(name)))
        if not candidates:
            return
        alternate = candidates[0]
        self._record_transport_failover(
            prior_transport=current, new_transport=alternate,
            reason="failover", error_class=error_class)
        self.transport_name = alternate

    def _authority_refusal(self, goal_id: str | None = None) -> dict | None:
        """Return a non-mutating refusal when runtime or Goal authority moved."""
        if not self._generation_active():
            return {
                "status": "retired", "effect": False,
                "code": "brain.generation_retired",
                "report": "This Brain generation was stopped; nothing was changed.",
            }
        if self.role != "operator":
            return None
        current = self._intent_node()
        if (not isinstance(goal_id, str) or current is None
                or current.id != goal_id
                or self._goal_lifecycle(goal_id)["status"] != "active"):
            return {
                "status": "stale", "effect": False,
                "code": "brain.goal_authority_moved",
                "report": (
                    "The Operator assignment changed or is no longer active; "
                    "nothing was changed."),
            }
        return None

    # -- intent ---------------------------------------------------------
    def nudge(self, intent: str | None = None) -> dict | None:
        with self._authority_lock:
            with self._provider_launch_lock:
                return self._nudge_locked(intent)

    def _nudge_locked(self, intent: str | None = None) -> dict | None:
        """Wake the callable runner and optionally replace standing intent."""
        if self.role != "operator":
            raise BrainError("brain.operator_role_required")
        if intent is None:
            return None
        if not isinstance(intent, str) or not intent.strip():
            raise BrainError("brain.intent_required")
        self._validate_goal_contract(intent)
        current = self._intent_node()
        if (current and current.payload.get("statement") == intent.strip()
                and self._goal_lifecycle(current.id)["status"] != "completed"):
            return {"id": current.id, "payload": dict(current.payload)}
        return self._replace_goal(intent.strip(), current.id if current else None)

    def _replace_goal(self, statement, previous_id):
        self._session_threads.clear()
        recorded = self.service.record_memory(
            statement=statement, repo_root=self.repo_root,
            kind="constraint", detail="Current standing operator intent",
            tags=["operator-brain", "standing-intent",
                  f"brain-epoch-{BRAIN_EPOCH}"],
            supersedes=previous_id, actor=self.actor,
        )
        self._record_explicit_goal_targets(self.graph.require(recorded["id"]))
        if previous_id is not None:
            self._withdraw_goal_authorizations(
                previous_id, reason="goal_superseded")
        return recorded

    _INTENT_PREFIX = re.compile(
        r"^\s*(?:/intent\s+|/goal\s+|set\s+standing\s+intent\s*:\s*|"
        r"replace\s+standing\s+intent\s*:\s*)(\S(?:.*\S)?)\s*$",
        re.IGNORECASE | re.DOTALL,
    )
    _FOLLOW_UP_PREFIX = re.compile(
        r"^\s*/follow-?up\s+(\S(?:.*\S)?)\s*$",
        re.IGNORECASE | re.DOTALL,
    )
    _STEER_PREFIX = re.compile(
        r"^\s*/steer\s+(\S(?:.*\S)?)\s*$",
        re.IGNORECASE | re.DOTALL,
    )
    _DELEGATE_APPROVALS = re.compile(
        r"^\s*/(?P<command>delegate-maintenance|revoke-maintenance|delegate-approvals|autopilot|repo)(?:sitory)?"
        r"(?:\s+(?P<target>\S.*?))?\s*$", re.IGNORECASE | re.DOTALL)

    def classify_message(self, message: str) -> dict:
        """Classify only the closed replacement grammar; chat is the default."""
        if not isinstance(message, str) or not message.strip():
            raise BrainError("brain.message_required")
        match = self._INTENT_PREFIX.fullmatch(message)
        lifecycle = re.fullmatch(
            r"\s*/(pause|resume|complete)(?:\s+(.+?))?\s*", message,
            re.IGNORECASE | re.DOTALL)
        supersede = re.fullmatch(r"\s*/supersede\s+(.+?)\s*", message,
                                 re.IGNORECASE | re.DOTALL)
        follow_up = self._FOLLOW_UP_PREFIX.fullmatch(message)
        steer = self._STEER_PREFIX.fullmatch(message)
        if delegate := self._DELEGATE_APPROVALS.fullmatch(message):
            return {"classification": "delegate_approvals",
                    "command": delegate.group("command").lower(),
                    "target": delegate.group("target")}
        if lifecycle:
            return {"classification": "goal_lifecycle",
                    "action": lifecycle.group(1).lower(),
                    "detail": (lifecycle.group(2) or "").strip()}
        if supersede:
            return {"classification": "goal_supersede",
                    "statement": supersede.group(1).strip()}
        if follow_up:
            return {"classification": "follow_up",
                    "statement": follow_up.group(1).strip()}
        if steer:
            return {"classification": "steer",
                    "statement": steer.group(1).strip()}
        return {"classification": "intent_replacement" if match else "conversation",
                "statement": match.group(1).strip() if match else None}

    def conversational_intent(
        self, message: str, *, mode: str = "message",
        parent_turn_id: str | None = None, force_conversation: bool = False,
    ) -> dict:
        with self._authority_lock:
            with self._provider_launch_lock:
                return self._conversational_intent_locked(
                    message, mode=mode, parent_turn_id=parent_turn_id,
                    force_conversation=force_conversation)

    def _conversational_intent_locked(
        self, message: str, *, mode: str = "message",
        parent_turn_id: str | None = None, force_conversation: bool = False,
    ) -> dict:
        """Record an owner message or explicitly replace standing intent."""
        if mode not in {"message", "follow_up", "steer"}:
            raise BrainError("brain.message_mode_invalid", mode)
        if parent_turn_id is not None and mode != "steer":
            raise BrainError("brain.branch_origin_requires_steer")
        classified = (
            {"classification": "conversation", "statement": None}
            if force_conversation else self.classify_message(message))
        classified = _message_classification(classified, mode, message)
        if self.role == "assistant" and classified["classification"] != "conversation":
            raise BrainError("brain.operator_role_required")
        if self.role == "operator" and classified["classification"] == "conversation":
            raise BrainError("brain.assistant_role_required")
        previous = self.standing_intent()
        if classified["classification"] == "delegate_approvals":
            return brain_autopilot.delegate(self, classified, previous)
        if classified["classification"] == "goal_lifecycle":
            if previous is None:
                raise BrainError("brain.goal_required")
            current_status = str(previous.get("status") or "active")
            action = classified["action"]
            if current_status == "completed":
                raise BrainError("brain.goal_completed", previous["id"])
            required_status = {"resume": "paused", "pause": "active"}.get(action)
            if required_status and current_status != required_status:
                raise BrainError("brain.goal_transition_invalid", {
                    "action": action, "status": current_status})
            if action in {"pause", "complete"}:
                self._session_threads.clear()
            event = self._event("operator_brain.goal_lifecycle", {
                "repo_root": self.repo_root, "goal_id": previous["id"],
                "action": action,
                "detail": classified.get("detail") or None,
                "report": f"Goal {action}.",
            }, previous["id"])
            if action == "complete":
                brain_delegation.open_goal_ratification(
                    self, previous["id"], brain_epoch=BRAIN_EPOCH)
                self._withdraw_goal_authorizations(
                    previous["id"], reason="goal_completed")
            return {**classified, "event_id": event.id,
                    "standing_intent": previous}
        if classified["classification"] == "goal_supersede":
            message = "/goal " + classified["statement"]
            classified = {"classification": "intent_replacement",
                          "statement": classified["statement"]}
        if classified["classification"] in {"follow_up", "steer"}:
            if previous is None or previous.get("status") != "active":
                raise BrainError("brain.active_goal_required")
            active = self.has_active_mission()
            classification = classified["classification"]
            branch_origin_id = None
            active_branch = self.active_branch()
            if classification == "steer":
                branch_origin_id = self._validated_branch_origin(
                    parent_turn_id or self._default_branch_origin_id())
            turn = self._event(
                f"operator_brain.owner_{classification}", {
                "repo_root": self.repo_root,
                "message": classified["statement"],
                "standing_intent_id": previous["id"] if previous else None,
                "queue_state": "queued" if active else "ready",
                **({"branch_origin_id": branch_origin_id}
                   if branch_origin_id else {}),
                **({"branch_id": active_branch["branch_id"]}
                   if classification == "follow_up" and active_branch else {}),
            }, previous["id"] if previous else None)
            return {**classified, "turn_id": turn.id,
                    **({"branch_id": turn.id,
                        "branch_origin_id": branch_origin_id}
                       if classification == "steer" else {}),
                    "queue_state": turn.payload["queue_state"],
                    "standing_intent": previous}
        if classified["classification"] == "conversation":
            active_branch = self.active_branch()
            turn = self._event("operator_brain.owner_chat", {
                "repo_root": self.repo_root, "message": message.strip(),
                **({"branch_id": active_branch["branch_id"]}
                   if active_branch else {}),
            })
            return {**classified, "turn_id": turn.id,
                    "previous_standing_intent": previous,
                    "current_standing_intent": previous,
                    "standing_intent": previous}

        statement = classified["statement"]
        self._validate_goal_contract(statement)
        recorded = self._replace_goal(statement, previous["id"] if previous else None)
        delegation_decision_id = brain_autopilot.open_goal_grant(
            self, self.graph.require(recorded["id"]))
        current = {"id": recorded["id"], "statement": statement}
        acknowledgement = self._event("operator_brain.intent_replacement", {
            "repo_root": self.repo_root,
            "previous_standing_intent": previous,
            "standing_intent": current,
            "report": (f"Standing intent replaced. Previous: {previous['statement']} "
                       f"New: {statement}" if previous else
                       f"Standing intent set. Previous: none. New: {statement}"),
        }, recorded["id"])
        return {**classified, "acknowledgement_id": acknowledgement.id,
                "delegation_decision_id": delegation_decision_id,
                "previous_standing_intent": previous,
                "current_standing_intent": current,
                "standing_intent": current}

    def _start_approved(self, mission_id: str, approval: dict) -> dict:
        try:
            started = self.service.start_run(mission_id=mission_id)
        except Exception as exc:
            # Keep durable approval and report genuine continuation failures.
            started = {"status": "failure", "error": str(exc)[:500]}
        return {"approval": approval, "start": started}

    def _validate_goal_contract(self, statement: str) -> None:
        contract = parse_goal_contract(statement, repo_root=self.repo_root)
        if contract.findings:
            raise BrainError("brain.goal_contract_invalid", contract.findings)

    def standing_intent(self) -> dict | None:
        node = self._intent_node()
        if node is None:
            return None
        lifecycle = self._goal_lifecycle(node.id)
        targets = self._assignment_targets(node)
        return {"id": node.id, "statement": str(node.payload.get("statement", "")),
                "status": lifecycle["display_status"],
                "updated_at": lifecycle["updated_at"],
                "scope": {
                    "bounded": True, "target_count": len(targets),
                    "targets": targets,
                    "kind": brain_autopilot.scope_kind(node),
                    "contract": parse_goal_contract(node.payload.get("statement", "")).as_dict(),
                }}

    def _transport_degraded(self) -> bool:
        """Whether the currently active transport has hit the consecutive
        non-reasoning turn-failure threshold. Reasoning failures never move
        this — see brain_transport_health.classify_brain_turn_failure."""
        if self.role != "operator":
            return False
        return brain_transport_health.transport_failure_streak(
            self.graph, self.active_transport_name(), repo_root=self.repo_root,
        ) >= brain_transport_health.TRANSPORT_FAILURE_THRESHOLD

    def _goal_lifecycle(self, goal_id: str) -> dict:
        candidates = [
            node for node in self.graph.iter_events_matching(
                kind="operator_brain.goal_lifecycle")
            if (node.payload.get("kind") == "operator_brain.goal_lifecycle"
                and node.payload.get("goal_id") == goal_id
                and node.payload.get("brain_epoch") == BRAIN_EPOCH
                and node.payload.get("agent_role") == "operator"
                and node.provenance.get("creator") == self.operator_actor
                and self._same_repository(node.payload.get("repo_root")))
        ]
        latest = max(candidates, key=lambda node: node.id, default=None)
        action = str(latest.payload.get("action")) if latest else "active"
        status = {"pause": "paused", "resume": "active",
                  "complete": "completed"}.get(action, "active")
        # "degraded" is a display-only overlay on an otherwise-active goal;
        # it never masks paused/completed, and internal gating (this method's
        # "status" key) stays exactly active/paused/completed so Brain keeps
        # attempting turns — that is how it observes recovery.
        display_status = (
            "degraded" if status == "active" and self._transport_degraded()
            else status)
        return {"status": status, "display_status": display_status,
                "updated_at": latest.created_at if latest else None}

    def _decisions_bound_to_goal(self, goal_id: str | None, *, kinds) -> list:
        """Decision nodes of ``kinds`` bound to one goal (or ``None``).

        The kind, ``standing_intent_id``, and creator predicates all apply
        in the store before any row-count bound, so an old Decision bound to
        this goal stays findable no matter how many unrelated Decision or
        Event nodes were recorded after it.
        """
        return list(iter_select(self.graph, 'Decision', kinds=kinds,
            payload={'standing_intent_id': goal_id}, provenance={'creator': self.actor},
            newest_first=False))

    def _withdraw_goal_authorizations(self, goal_id: str, *, reason: str) -> int:
        withdrawn = 0
        for decision in self._decisions_bound_to_goal(
                goal_id, kinds=("operator_brain.authorization",
                                 brain_delegation.KIND)):
            if (decision.payload.get("brain_epoch") != BRAIN_EPOCH
                    or decision.payload.get("agent_role") != "operator"
                    or self._authorization_answer(decision) is not None):
                continue
            answer = self.graph.put_node("Answer", {
                "choice": "withdrawn",
                "reason": reason,
                "approver": "agentos",
            }, {"creator": "agentos"})
            self.graph.put_edge(answer.id, decision.id, "answers")
            withdrawn += 1
        return withdrawn

    def _intent_node(self):
        from .storage.read_batch import remember
        if self.repo_root is None:
            # Selector stubs (brain_canary admission) carry no repository identity to key a memo on.
            return self._read_intent_node()
        # A status read asks for the goal many times in one snapshot.
        return remember(self.graph, ("intent_node", self.operator_actor, self.repo_root, self.service),
                        self._read_intent_node)

    def _read_intent_node(self):
        from .storage.brain_reads import standing_intents
        memories = [
            node for node in standing_intents(self.graph, self.operator_actor, BRAIN_EPOCH)
            if self._same_repository(
                (node.payload.get("scope") or {}).get("repo_root"))
        ]
        candidate_ids = {node.id for node in memories}
        from .storage.brain_thread_reads import related_nodes
        stale = set()
        for targets in related_nodes(self.graph, memories, "supersedes").values():
            for old in targets:
                if old.id in candidate_ids:
                    stale.add(old.id)
        return next((node for node in memories if node.id not in stale), None)

    def _active_intent_node(self):
        intent = self._intent_node()
        if intent is None:
            return None
        return intent if self._goal_lifecycle(intent.id)["status"] == "active" \
            else None

    def _node_in_repository(self, node) -> bool:
        payload = node.payload
        repository = payload.get("repository")
        root = repository.get("root") if isinstance(repository, dict) else None
        root = root or payload.get("repository_root")
        return root is not None and self._same_repository(root)

    def _record_goal_target(self, goal_id: str, target_id: str,
                            *, reason: str) -> None:
        target = self.graph.get(str(target_id))
        if target is None or target.type not in {"Idea", "Conversation", "Mission"}:
            return
        if not self._node_in_repository(target):
            return
        from .storage.projections import goal_target_events
        existing = next((
            event for event in goal_target_events(self.graph, goal_id)
            if event.payload.get("kind") == "operator_brain.goal_target_added"
            and event.payload.get("goal_id") == goal_id
            and event.payload.get("target_id") == target.id
            and event.payload.get("brain_epoch") == BRAIN_EPOCH
            and event.payload.get("agent_role") == "operator"
            and event.provenance.get("creator") == self.operator_actor
            and self._same_repository(event.payload.get("repo_root"))
        ), None)
        if existing is not None:
            return
        self._event("operator_brain.goal_target_added", {
            "repo_root": self.repo_root,
            "goal_id": goal_id,
            "target_id": target.id,
            "target_type": target.type,
            "reason": reason,
            "report": "Work was bound to the current operator assignment.",
            "standing_intent_id": goal_id,
        }, goal_id)

    def _record_explicit_goal_targets(self, intent) -> None:
        statement = str(intent.payload.get("statement") or "")
        for node_id in dict.fromkeys(_GRAPH_ID_RE.findall(statement)):
            self._record_goal_target(
                intent.id, node_id.upper(), reason="named_in_goal")

    @staticmethod
    def _named_goal_target_ids(intent) -> list[str]:
        if intent is None:
            return []
        return list(dict.fromkeys(
            value.upper() for value in _GRAPH_ID_RE.findall(
                str(intent.payload.get("statement") or ""))))

    def _target_matches_named_scope(self, node, named_targets: list) -> bool:
        """Whether a dynamically recorded target belongs to an exact cohort."""
        if any(node.id == target.id for target in named_targets):
            return True

        def origin_idea(candidate):
            if candidate.type == "Idea":
                return candidate
            if candidate.type == "Conversation":
                return resolve_conversation_idea(self.graph, candidate)
            if candidate.type == "Mission":
                return resolve_origin_idea(self.graph, candidate)
            return None

        node_idea = origin_idea(node)
        if node_idea is None:
            return False
        node_family = self._idea_family_ids(node_idea)
        for target in named_targets:
            target_idea = origin_idea(target)
            if (target_idea is not None
                    and node_family & self._idea_family_ids(target_idea)):
                return True
        return False

    def _trusted_goal_target_id(self, event, intent) -> str | None:
        if (event.payload.get("kind") == "operator_brain.goal_target_added"
                and event.payload.get("goal_id") == intent.id
                and event.payload.get("brain_epoch") == BRAIN_EPOCH
                and event.payload.get("agent_role") == "operator"
                and event.provenance.get("creator") == self.operator_actor
                and self._same_repository(event.payload.get("repo_root"))):
            return str(event.payload.get("target_id") or "")
        return None

    def _repository_head(self, node):
        """Resolve a current revision without crossing repository scope."""
        from .storage.projections import idea_read_graph
        graph = idea_read_graph(self.graph, node)
        current = node
        for _ in range(64):
            newer = [
                linked for _, linked in graph.neighbors(
                    current.id, edge_type="supersedes", direction="in")
                if linked.type == current.type
                and self._node_in_repository(linked)
            ]
            if not newer:
                return current
            newer.sort(key=lambda linked: linked.id)
            current = newer[-1]
        return node

    def _current_goal_target(self, node_id: str, named_targets: list,
                             *, closed_cohort: bool, known=None):
        node = known.get(node_id) if known is not None else self.graph.get(node_id)
        if (node is None
                or node.type not in {"Idea", "Conversation", "Mission"}
                or not self._node_in_repository(node)
                or (closed_cohort
                    and not self._target_matches_named_scope(
                        node, named_targets))):
            return None
        if node.type in {"Idea", "Conversation"}:
            return self._repository_head(node)
        return node

    def _goal_target_nodes(self, intent) -> list:
        if intent is None:
            return []
        # One snapshot and cache share one Idea-model read across every target head.
        with brain_tools.snapshot_batch(self):
            named_ids = self._named_goal_target_ids(intent)
            closed_cohort = brain_autopilot.pinned_scope(self, intent)
            named_targets = brain_delegation.goal_cohort_targets(self, intent)
            target_ids = [target.id for target in named_targets]
            from .storage.projections import goal_target_events
            for event in goal_target_events(self.graph, intent.id):
                target_id = self._trusted_goal_target_id(event, intent)
                if target_id:
                    target_ids.append(target_id)
            # Re-observe ids named in a stored goal. This lets an assignment
            # created before epoch 2 become safely scoped without rewriting it.
            target_ids.extend(named_ids)
            targets = []
            seen = set()
            known = nodes_by_id(self.graph, target_ids)
            for node_id in dict.fromkeys(target_ids):
                node = self._current_goal_target(
                    node_id, named_targets, closed_cohort=closed_cohort, known=known)
                if node is None or node.id in seen:
                    continue
                seen.add(node.id)
                targets.append(node)
            return targets

    def _idea_family_ids(self, idea) -> set[str]:
        from .storage.projections import idea_family_ids
        return idea_family_ids(self.graph, idea, self._node_in_repository)

    def _goal_scope(self, intent) -> dict[str, set[str]]:
        ideas, conversations, missions = set(), set(), set()
        with brain_tools.snapshot_batch(self):
            for target in self._goal_target_nodes(intent):
                if target.type == "Idea":
                    ideas.update(self._idea_family_ids(target))
                elif target.type == "Conversation":
                    conversations.add(target.id)
                    source = resolve_conversation_idea(self.graph, target)
                    ideas.update(self._idea_family_ids(source))
                elif target.type == "Mission":
                    missions.add(target.id)
                    source = resolve_origin_idea(self.graph, target)
                    ideas.update(self._idea_family_ids(source))
                    conversation = resolve_planning_conversation(self.graph, target)
                    if conversation is not None:
                        conversations.add(conversation.id)
        planned_missions: set[str] = set()
        if intent is not None and ideas:
            for action in self.graph.iter_events_matching(
                    kind="operator_brain.action", action="plan_queued"):
                target = action.payload.get("target")
                result = action.payload.get("result")
                if (action.provenance.get("creator") != self.actor
                        or action.payload.get("status") != "success"
                        or action.payload.get("standing_intent_id") != intent.id
                        or not isinstance(target, Mapping)
                        or target.get("idea_id") not in ideas
                        or not isinstance(result, Mapping)):
                    continue
                mission_id = brain_delegation.plan_action_mission_id(
                    self.graph, action)
                if isinstance(mission_id, str) and mission_id:
                    planned_missions.add(mission_id)
            planned_missions |= brain_autopilot.successor_missions(self.graph, planned_missions)
        return {"ideas": ideas, "conversations": conversations,
                "missions": missions, "planned_missions": planned_missions}

    def _mission_in_scope(self, mission_id, intent, scope=None):
        return brain_tools.mission_in_scope(self, mission_id, intent, scope)

    def _node_in_goal_scope(self, node_id: object, intent,
                            scope: dict[str, set[str]] | None = None) -> bool:
        node = self.graph.get(str(node_id or ""))
        if node is None:
            return False
        scope = scope or self._goal_scope(intent)
        if node.type == "Mission":
            return self._mission_in_scope(node.id, intent, scope)
        if node.type == "Idea":
            return bool(self._idea_family_ids(node) & scope["ideas"])
        if node.type == "Conversation":
            if node.id in scope["conversations"]:
                return True
            return bool(
                self._idea_family_ids(resolve_conversation_idea(self.graph, node))
                & scope["ideas"])
        if node.type == "Decision":
            mission_id = (node.payload.get("mission_id")
                          or (node.payload.get("target") or {}).get("mission_id"))
            if mission_id:
                return self._mission_in_scope(mission_id, intent, scope)
            target = node.payload.get("target")
            idea_ids = {
                str(value) for value in (
                    node.payload.get("idea_id"),
                    target.get("idea_id") if isinstance(target, Mapping) else None,
                ) if value
            }
            idea_ids.update(
                related.id for _, related in self.graph.neighbors(
                    node.id, edge_type="decides", direction="out")
                if related.type == "Idea")
            return len(idea_ids) == 1 and self._node_in_goal_scope(
                next(iter(idea_ids)), intent, scope)
        return False

    def _assignment_targets(self, intent) -> list[dict]:
        nodes = self._goal_target_nodes(intent)
        named_ids = self._named_goal_target_ids(intent)
        if named_ids:
            target_ids, named_targets = brain_delegation.assignment_cohort(self, intent)
            exact, seen = [], set()
            known = nodes_by_id(self.graph, target_ids)
            for node_id in target_ids:
                node = self._current_goal_target(
                    node_id, named_targets, closed_cohort=True, known=known)
                if node is not None and node.id not in seen:
                    seen.add(node.id)
                    exact.append(node)
            nodes = exact
        targets = []
        for node in brain_autopilot.assignment_window(self, intent, nodes):
            targets.append({
                "id": node.id,
                "type": node.type,
                "status": node.payload.get("status") or node.payload.get("state"),
                "label": str(node.payload.get("text")
                             or node.payload.get("goal")
                             or node.payload.get("title") or "")[:240],
            })
        return targets

    #: A resolved root comparison stays good this long. Thousands of graph
    #: rows carry one of a handful of recorded roots (legacy Mac paths on the
    #: hosted core), and each miss below runs a bounded filesystem and git
    #: identity probe; without this cache one status call or sense phase ran
    #: that probe per row and took 20 s (2026-10-26).
    REPOSITORY_MATCH_SECONDS = 300.0

    def _same_repository(
        self, candidate: object, expected: object | None = None,
    ) -> bool:
        """Repository scope through the service's canonical identity seam."""
        if candidate is None:
            return False
        expected = self.repo_root if expected is None else expected
        if str(candidate) == str(expected):
            return True
        cache = self.__dict__.setdefault("_repository_matches", {})
        key, now = (str(candidate), str(expected)), time.monotonic()
        hit = cache.get(key)
        if hit is not None and now - hit[0] < self.REPOSITORY_MATCH_SECONDS:
            return hit[1]
        verdict = self._same_repository_uncached(candidate, expected)
        cache[key] = (now, verdict)
        return verdict

    def _same_repository_uncached(self, candidate: object, expected: object) -> bool:
        # Nearly every Brain artifact stores the canonical root verbatim.
        # Take that zero-I/O path before resolving filesystem roots; doing a
        # realpath call for each of thousands of graph rows made status scale
        # with history instead of current work.
        if str(candidate) == str(expected):
            return True
        try:
            if Path(str(candidate)).resolve() == Path(str(expected)).resolve():
                return True
        except (OSError, RuntimeError, ValueError):
            pass
        comparator = getattr(self.service, "_same_repository", None)
        if callable(comparator):
            try:
                return bool(comparator(candidate, expected))
            except RepositoryIdentityError:
                return False
        try:
            return (
                resolve_repository_identity(str(candidate))
                == resolve_repository_identity(str(expected))
            )
        except RepositoryIdentityError:
            return False

    # -- observation/reasoning ----------------------------------------
    def active_builds(self) -> list[dict]:
        """Repository-scoped summaries of Builds with active pipelines."""
        from .transitions import ACTIVE_STATES

        intent = self._active_intent_node() if self.role == "operator" else None
        if self.role == "operator" and intent is None:
            return []
        scope = self._goal_scope(intent) if intent is not None else None
        active = []
        for row in self.service.list_missions(
                states=tuple(sorted(ACTIVE_STATES)),
                include_recovery_hint=False):
            repository = row.get("repository")
            if not isinstance(repository, dict):
                mission = row.get("mission")
                repository = (
                    mission.get("repository")
                    if isinstance(mission, dict) else None
                )
            root = repository.get("root") if isinstance(repository, dict) else None
            if root and not self._same_repository(root):
                continue
            mission_id = str(row.get("mission_id") or "")
            if (self.role == "operator"
                    and not self._mission_in_scope(mission_id, intent, scope)):
                continue
            state = str(
                row.get("displayed_state") or row.get("state") or "")
            active.append({
                "id": mission_id,
                "title": str(row.get("goal") or "Current Build"),
                "state": state,
                "updated_at": row.get("updated_at"),
            })
        return active

    def has_active_mission(self) -> bool:
        return bool(self.active_builds())

    def _queued_instruction_counts(self) -> dict[str, int]:
        intent = self._active_intent_node()
        if self.role != "operator" or intent is None:
            return {
                "operator_brain.owner_follow_up": 0,
                "operator_brain.owner_steer": 0,
            }
        token = self.graph.mutation_token()
        if (self._queued_count_cache is not None
                and self._queued_count_cache[0] == token):
            return dict(self._queued_count_cache[1])
        kinds = ("operator_brain.owner_follow_up", "operator_brain.owner_steer")
        instructions = [node for node in self.graph.iter_type(
            "Event", kinds=kinds, payload={
                "brain_epoch": BRAIN_EPOCH,
                "agent_role": "operator",
                "standing_intent_id": intent.id,
            }, provenance={"creator": self.actor})
            if self._same_repository(node.payload.get("repo_root"))]
        handled = self._handled_instruction_ids(instructions, intent.id)
        counts = {kind: 0 for kind in kinds}
        for node in instructions:
            if node.id not in handled:
                counts[node.payload["kind"]] += 1
        self._queued_count_cache = (token, counts)
        return dict(counts)

    def _handled_instruction_ids(self, instructions, goal_id: str) -> set[str]:
        from .storage.brain_thread_reads import related_nodes

        return {source for source, replies in related_nodes(
            self.graph, instructions, "derived_from", direction="in").items()
            if any(self._is_handling_reply(reply)
                   and reply.payload.get("standing_intent_id") == goal_id
                   for reply in replies)}

    def _queued_instruction_count(self, kind: str) -> int:
        return self._queued_instruction_counts().get(kind, 0)

    def queued_follow_up_count(self) -> int:
        return self._queued_instruction_count("operator_brain.owner_follow_up")

    def queued_steer_count(self) -> int:
        return self._queued_instruction_count("operator_brain.owner_steer")

    def queued_instruction_counts(self) -> dict[str, int]:
        """Return both dashboard queue counts from one graph observation."""
        counts = self._queued_instruction_counts()
        return {
            "follow_up": counts["operator_brain.owner_follow_up"],
            "steer": counts["operator_brain.owner_steer"],
        }

    def open_decisions(self) -> list[dict]:
        """Repository-scoped owner work for the shared Brain dashboard.

        Each row carries ``current_goal``. A row is false only when the
        Operator has an active Goal and the Decision is linked to other work:
        a different Goal, or a Mission or Idea outside this Goal's scope.
        """
        decisions = self.service.repository_open_decisions(self.repo_root)
        intent = self._active_intent_node() if self.role == "operator" else None
        if intent is None:
            return [{**row, "current_goal": True} for row in decisions]
        scope = self._goal_scope(intent)
        return [{**row, "current_goal": self._decision_in_current_goal(
            row, intent, scope)} for row in decisions]

    def _decision_in_current_goal(self, row: Mapping, intent, scope) -> bool:
        node = self.graph.get(str(row.get("decision_id") or ""))
        bound_goal = node.payload.get("standing_intent_id") if node else None
        if bound_goal:
            return bound_goal == intent.id
        if row.get("mission_id"):
            return self._mission_in_scope(row["mission_id"], intent, scope)
        if row.get("idea_id"):
            return self._node_in_goal_scope(row["idea_id"], intent, scope)
        # Unlinked owner work may block anything; never demote it.
        return True

    def active_branch(self) -> dict | None:
        """Return the latest append-only approach activation for this repo."""
        intent = self._active_intent_node()
        if self.role != "operator" or intent is None:
            return None
        activations = [
            node for node in self.graph.iter_events_matching(
                kind="operator_brain.branch_activated")
            if node.payload.get("kind") == "operator_brain.branch_activated"
            and node.provenance.get("creator") == self.operator_actor
            and node.payload.get("brain_epoch") == BRAIN_EPOCH
            and node.payload.get("agent_role") == "operator"
            and self._same_repository(node.payload.get("repo_root"))
            and node.payload.get("standing_intent_id") == intent.id
        ]
        latest = max(activations, key=lambda node: node.id, default=None)
        if latest is None:
            return None
        return {
            "branch_id": str(latest.payload.get("branch_id") or ""),
            "origin_id": latest.payload.get("branch_origin_id"),
            "activated_at": latest.created_at,
            "proposal_digest": latest.payload.get("proposal_digest"),
            "state_digest": latest.payload.get("state_digest"),
        }

    def _validated_branch_origin(self, node_id: str | None) -> str | None:
        if not node_id:
            return None
        node = self.graph.get(str(node_id))
        if node is None:
            raise BrainError("brain.branch_origin_not_found", node_id)
        intent = self._active_intent_node()
        if node.type == "Memory":
            valid = (
                node.provenance.get("creator") == self.operator_actor
                and "standing-intent" in (node.payload.get("tags") or [])
                and f"brain-epoch-{BRAIN_EPOCH}" in (
                    node.payload.get("tags") or [])
                and intent is not None and node.id == intent.id
                and self._same_repository(
                    (node.payload.get("scope") or {}).get("repo_root"))
            )
        else:
            valid = (
                node.type in {"Event", "Decision"}
                and node.provenance.get("creator") == self.operator_actor
                and str(node.payload.get("kind") or "").startswith(
                    "operator_brain.")
                and node.payload.get("brain_epoch") == BRAIN_EPOCH
                and node.payload.get("agent_role") == "operator"
                and intent is not None
                and node.payload.get("standing_intent_id") == intent.id
                and (
                    node.payload.get("repo_root") is None
                    or self._same_repository(node.payload.get("repo_root"))
                )
            )
        if not valid:
            raise BrainError("brain.branch_origin_invalid", node_id)
        return node.id

    def _default_branch_origin_id(self) -> str | None:
        active = self.active_branch()
        if active:
            return active["branch_id"]
        intent = self._active_intent_node()
        if intent is None:
            return None
        candidates = [
            node for node in self.graph.iter_events_with_kind_prefix(
                kind_prefix="operator_brain.")
            if node.provenance.get("creator") == self.operator_actor
            and (
                node.payload.get("repo_root") is None
                or self._same_repository(node.payload.get("repo_root"))
            )
            and node.payload.get("brain_epoch") == BRAIN_EPOCH
            and node.payload.get("agent_role") == "operator"
            and node.payload.get("standing_intent_id") == intent.id
            and node.payload.get("kind") in {
                "operator_brain.owner_follow_up",
                "operator_brain.owner_steer",
                "operator_brain.chat_reply",
                "operator_brain.decision",
            }
        ]
        latest = max(candidates, key=lambda node: node.id, default=None)
        if latest:
            return latest.id
        return intent.id

    def _activate_branch(
        self, turn, *, proposal_digest: str, state_digest: str,
    ) -> dict:
        existing = next((
            node for node in self.graph.iter_events_matching(
                kind="operator_brain.branch_activated")
            if node.payload.get("kind") == "operator_brain.branch_activated"
            and node.provenance.get("creator") == self.operator_actor
            and node.payload.get("branch_id") == turn.id
        ), None)
        if existing is None:
            intent = self._active_intent_node()
            existing = self._event("operator_brain.branch_activated", {
                "repo_root": self.repo_root,
                "standing_intent_id": intent.id if intent else None,
                "branch_id": turn.id,
                "branch_origin_id": turn.payload.get("branch_origin_id"),
                "proposal_digest": proposal_digest,
                "state_digest": state_digest,
                "report": "Approach branch activated at a safe boundary.",
            }, turn.id)
        return {
            "branch_id": turn.id,
            "origin_id": turn.payload.get("branch_origin_id"),
            "activation_id": existing.id,
            "proposal_digest": existing.payload.get("proposal_digest"),
            "state_digest": existing.payload.get("state_digest"),
        }

    def sense(self, *, include_history=False) -> tuple[dict, str]:
        with brain_tools.snapshot_batch(self):
            with _phase(self, 'sense.jobs'):
                planning = self.jobs.snapshot() if self.jobs is not None else []
                planning, landings = brain_landing.projection(self, planning)
            with _phase(self, 'sense.read_board'):
                projection = brain_tools.read_board(self, planning)
            projection['landing_jobs'] = landings
            if self.role == "assistant":
                # The interactive Assistant answers status questions but does not own
                # the Operator lifecycle or graduation harness. Give it read-only
                # authority facts instead of having the model infer them from the board.
                from .brain_canary import latest_recorded_summary
                intent = self._intent_node()
                lifecycle = self._goal_lifecycle(intent.id) if intent else None
                projection["operator_goal"] = ({
                    "id": intent.id,
                    "status": lifecycle["status"],
                    "updated_at": lifecycle["updated_at"],
                } if intent else None)
                canary = (latest_recorded_summary(
                    self.graph, repo_root=self.repo_root, goal_id=intent.id)
                    if intent else None)
                projection["brain_canary_report"] = {
                    key: canary.get(key) for key in (
                        "latest_start_id", "latest_report_id", "status",
                        "successful_terminal_ideas", "goal_id", "recorded_at",
                    ) if key in canary
                } if canary is not None else None
            if self.role == "operator":
                projection["answered_authorization_ids"] = brain_tools.answered_authorization_ids(self)
                intent = self._active_intent_node()
                if intent is None:
                    projection["missions"] = []
                    projection["open_decisions"] = []
                    projection["planning_jobs"] = []
                    projection["recent_history"] = []
                    projection["assignment_targets"] = []
                else:
                    self._sense_operator_goal(projection, intent)
            with _phase(self, 'sense.health_and_history'):
                projection["engine_health"] = self._engine_health_summary()
                projection["oracle_gap"] = brain_tools.history_projection(self, include_history)
            with _phase(self, 'sense.recovery_diagnoses'):
                projection["recovery_diagnoses"] = (
                    self._recovery_diagnoses(projection)
                    if self.role == "operator" else [])
            with _phase(self, 'sense.gate_diagnosis'):
                projection["gate_diagnosis"] = (
                    self._gate_diagnosis(projection, intent)
                    if self.role == "operator" and intent is not None else None)
            with _phase(self, 'sense.observed_world'):
                return brain_landing.observed_world(self, projection)

    def _sense_operator_goal(self, projection, intent):
        with _phase(self, 'sense.goal_scope'):
            scope = self._goal_scope(intent)
        with _phase(self, 'sense.scope_filters'):
            self._filter_goal_scope(projection, intent, scope)
            projection["planning_questions"] = brain_autopilot.planning_questions(self, scope)
            projection["holds"] = brain_autopilot.active_holds(self)
        with _phase(self, 'sense.assignment_targets'):
            projection["assignment_targets"] = self._assignment_targets(intent)
        from .brain_maintenance import observations
        with _phase(self, 'sense.maintenance'):
            projection['maintenance_grants'] = observations(self, intent)
        with _phase(self, 'sense.goal_grant'):
            projection['goal_grant'] = brain_autopilot.grant_facts(self, intent)
            brain_autopilot.mark_main_since(self, projection.get("missions", []))
        with _phase(self, 'sense.acceptance'):
            projection["goal_acceptance"] = goal_acceptance.latest(self, intent)
        with _phase(self, 'sense.derived_evidence'):
            projection.update(brain_delegation.derived_idea_board(
                self.graph, goal=intent, brain_epoch=BRAIN_EPOCH, actor=self.actor))
        from .brain_progress import idea_decisions, repair_observation, repair_progress
        with _phase(self, 'sense.product_repair'):
            projection["repair_observation"] = repair_observation(self, intent)
            projection["repair_progress"] = repair_progress(projection["repair_observation"])
        projection["idea_decisions"] = idea_decisions(
            self, intent, projection["assignment_targets"], projection["holds"])
        projection["queued_idea_depth"] = sum(
            1 for target in projection["assignment_targets"]
            if target["type"] == "Idea" and target["status"] == "queued")

    def _filter_goal_scope(self, projection, intent, scope):
        projection["missions"] = [
            row for row in projection.get("missions", [])
            if self._mission_in_scope(row.get("mission_id"), intent, scope)
        ]
        projection["recent_history"] = [
            row for row in projection.get("recent_history", [])
            if self._mission_in_scope(row.get("mission_id"), intent, scope)
        ]
        projection["open_decisions"] = [
            row for row in projection.get("open_decisions", [])
            if self._node_in_goal_scope(row.get("decision_id"), intent, scope)
        ]
        projection["planning_jobs"] = [
            row for row in projection.get("planning_jobs", [])
            if self._node_in_goal_scope((row.get("association") or {}).get("id"), intent, scope)
        ]

    def progress_digest(self, state: Mapping[str, Any]) -> str:
        """Return the host-owned semantic progress key for one observation.

        The model still binds its proposal to the complete sensed world digest.
        Scheduling uses this narrower key so timestamps and Brain's own audit or
        presentation events cannot manufacture work.
        """
        intent = self._intent_node() if self.role == "operator" else None
        lifecycle = self._goal_lifecycle(intent.id) if intent is not None else None
        branch = self.active_branch() if self.role == "operator" else None
        pending_turn = self._pending_conversation()
        progress = {
            "goal": ({
                "id": intent.id,
                "digest": intent.digest,
                "status": lifecycle["status"],
            } if intent is not None and lifecycle is not None else None),
            "branch": branch,
            'maintenance_grants': state.get('maintenance_grants', []),
            "pending_conversation": ({
                "id": pending_turn.id,
                "kind": pending_turn.payload.get("kind"),
            } if pending_turn is not None else None),
            **{key: state.get(key) for key in _PROGRESS_KEYS},
        }
        return "sha256:" + _digest(_stable_progress_value(progress))

    def _record_continuation(
        self, *, before: str, after: str, pending: bool, reason: str,
        result: Mapping[str, Any],
    ) -> None:
        """Append the latest restart-safe continuation obligation."""
        if self.role != "operator":
            return
        intent = self._active_intent_node()
        if intent is None:
            return
        self._event("operator_brain.continuation", {
            "repo_root": self.repo_root,
            "standing_intent_id": intent.id,
            "status": "pending" if pending else "settled",
            "reason": reason,
            "from_progress_digest": before,
            "to_progress_digest": after,
            "result_status": result.get("status"),
            "source_event_id": result.get("event_id"),
            "effect": False,
            **({'phase_timing': timing} if (timing := turn_phase_timing(self)) is not None else {}),
        }, str(result.get("event_id") or intent.id))

    def continuation(self) -> dict | None:
        """Project the latest continuation checkpoint for the active goal."""
        if self.role != "operator":
            return None
        intent = self._active_intent_node()
        if intent is None:
            return None
        events = self.graph.events_with_kind_prefix(
            kind_prefix="operator_brain.continuation",
            payload_equals={
                "brain_epoch": BRAIN_EPOCH,
                "agent_role": "operator",
                "standing_intent_id": intent.id,
            },
            creator=self.actor, limit=1,
        )
        return ({"id": events[0].id, **dict(events[0].payload)}
                if events else None)

    def pending_continuation(self) -> dict | None:
        """Project the latest open continuation for the active goal."""
        checkpoint = self.continuation()
        return checkpoint if (
            checkpoint is not None and checkpoint.get("status") == "pending"
        ) else None

    def _gate_diagnosis(self, projection: dict, intent=None) -> dict | None:
        """Pure projection of the current exact-main gate episode.

        Computed only, with a stable semantic digest but no Event id --
        materialization happens later, in step()'s authority-checked command
        phase, so repeated sensing never writes.
        """
        # A goal that names exact graph targets is not a repository-wide
        # deploy-health assignment. Global gate repair Work must not expand
        # that closed cohort. Goals with no named targets retain the
        # repository-wide gate-repair lane.
        if brain_autopilot.pinned_scope(self, intent):
            return None
        from . import brain_gate
        diagnosis = brain_gate.diagnose_gate(
            projection.get("canonical_gate") or {})
        if diagnosis is None:
            return None
        diagnosis_digest = "sha256:" + _digest({
            "candidate_sha": diagnosis["candidate_sha"],
            "verdict_digest": diagnosis["verdict_digest"],
            "disposition": diagnosis["disposition"],
            "diagnoses": diagnosis["diagnoses"],
        })
        return {**diagnosis, "digest": diagnosis_digest}

    def _materialize_gate_diagnosis(self, diagnosis: dict | None, intent) -> dict | None:
        """Durably identify the current gate diagnosis Event, once authority
        holds, deduping by evidence digest so unchanged evidence reuses the
        same Event across repeated steps and process reconstruction."""
        if diagnosis is None:
            return None
        matches = self.graph.events_with_kind_prefix(
            kind_prefix="operator_brain.gate_diagnosis",
            payload_equals={
                "brain_epoch": BRAIN_EPOCH,
                "agent_role": "operator",
                "standing_intent_id": intent.id,
                "digest": diagnosis["digest"],
            },
            creator=self.actor,
            limit=1,
        )
        existing = matches[0] if matches else None
        event = existing or self._event("operator_brain.gate_diagnosis", {
            **diagnosis,
            "repo_root": self.repo_root,
            "standing_intent_id": intent.id,
            "effect": False,
        }, intent.id)
        return {**diagnosis, "event_id": event.id}

    def _recovery_diagnoses(self, projection: dict) -> list[dict]:
        """One stable, evidence-backed recovery diagnosis per stuck mission.

        Computed only, with a stable evidence digest but no Event id --
        materialization happens later, in step()'s authority-checked command
        phase, so repeated sensing never writes and reconstruction always
        finds the same durable diagnosis for unchanged facts.
        """
        from . import brain_recovery
        diagnoses = []
        for row in projection.get("missions", []):
            mission_id = row.get("mission_id")
            if not mission_id or row.get("state") not in brain_recovery.STUCK_STATES:
                continue
            diagnosis = brain_recovery.diagnose_mission(
                self.service, self.graph, mission_id, repo_root=self.repo_root)
            if diagnosis is None:
                continue
            diagnoses.append(brain_recovery.diagnosis_view(diagnosis))
        return diagnoses

    def _materialize_recovery_diagnoses(self, diagnoses: list[dict]) -> list[dict]:
        """Durably record every applicable recovery diagnosis Event, once
        authority holds, deduping by evidence digest so unchanged evidence
        reuses the same Event across repeated steps and process
        reconstruction."""
        from . import brain_recovery
        materialized = []
        for entry in diagnoses:
            diagnosis = brain_recovery.RecoveryDiagnosis(
                mission_id=entry["mission_id"],
                failure_class=entry["failure_class"],
                disposition=entry["disposition"], summary=entry["summary"],
                evidence=entry["evidence"],
                blockers=tuple(entry.get("blockers") or ()),
                remediation_weight=entry.get("remediation_weight"),
                proposed_action=entry.get("proposed_action"),
                budget_limit=entry.get("budget_limit", 1))
            event = brain_recovery.record_diagnosis_event(
                self.graph, self.actor, diagnosis)
            materialized.append({**entry, "event_id": event.id})
        return materialized

    def _engine_health_summary(self) -> dict[str, bool]:
        """Engine -> healthy. Fly-hosted engines report through their host registry.

        An engine with no local CLI never records a local canary, so the
        canary table alone called every engine on the hosted core unhealthy
        and the Operator refused to start work (2026-10-13).
        """
        try:
            from .engine_health import cached_canary_table, canary_is_stale
            table = cached_canary_table(self.graph)
        except Exception:
            return {}
        try:
            capabilities = self.service.engine_capabilities()
        except Exception:
            capabilities = {}
        summary = {}
        remote = {str(engine): capability for engine, capability in capabilities.items()
                  if isinstance(capability, dict) and capability.get("source") == "fly_host_registry"}
        for engine, canary in sorted(table.items()):
            canary = dict(canary or {})
            summary[str(engine)] = bool(
                canary.get("passed")) and not canary_is_stale(canary)
        for engine, capability in sorted(remote.items()):
            summary[engine] = capability.get("state") == "available"
        return summary

    def _oracle_gap_summary(self) -> dict:
        """Repository-scoped first-try/selected/any-candidate assurance gaps.

        Pure and read-only, exactly like ``_engine_health_summary``: rebuilt
        from graph artifacts on every sense(), never a graph write, bounded
        to this Operator Brain's own repository.
        """
        try:
            rows = canonical_mission_rows(self.graph, tolerate_missing=True)
            scoped = []
            for row in rows:
                node = self.graph.get(str(row.get("mission_id")))
                if node is None or node.type != "Mission":
                    raise RuntimeError("operational mission has no readable Mission node")
                if self._node_in_repository(node):
                    scoped.append(row)
            return build_oracle_gap(self.graph, scoped)
        except Exception:
            return {"status": "unavailable", "rows": []}

    def _recent_provenance(self) -> list[dict]:
        return [compact_provenance({"id": n.id, **dict(n.payload)}) for n in
                self.graph.events_with_kind_prefix(
                    kind_prefix="operator_brain.",
                    payload_equals={"brain_epoch": BRAIN_EPOCH,
                                    "agent_role": self.role},
                    creator=self.actor, limit=10)]

    def _thread_tail(self, limit: int = 12) -> list[dict]:
        """Compact recent owner<->brain conversation for prompt context."""
        tail = thread_view(
            self.graph, self.repo_root, limit=limit,
            same_repository=self._same_repository,
            brain_epoch=BRAIN_EPOCH, agent_role=self.role)
        return [{"role": e.get("role"), "kind": e.get("kind"),
                 "text": str(e.get("text", ""))[:400],
                 **({"action": e["action"]} if e.get("action") else {})}
                for e in tail]

    def _preamble(self) -> str:
        from .brain_persona import preamble
        return preamble(
            tier=policy_mod.get_enum("brain.autonomy"),
            transport=self.transport_name,
            mode=policy_mod.get_enum("brain.mode"))

    def _repository_identity(self) -> str:
        resolver = getattr(self.service, "_canonical_repository_identity", None)
        if callable(resolver):
            return str(resolver({"root": self.repo_root}))
        return resolve_repository_identity(self.repo_root)

    def _trust_context(
        self, proposal: dict, extra: dict | None = None,
    ) -> tuple[dict, list[str]]:
        """Collect harness-observed facts; no model trust fields are read."""
        context = brain_autopilot.planning_answer_context(self, proposal, extra)
        context.update(brain_planning.retry_context(self, proposal))
        context.update(brain_delegation.proposal_derived_context(self, proposal))
        target = proposal.get("target") or {}
        idea_id = target.get("idea_id")
        idea_node = self.graph.get(str(idea_id)) if idea_id else None
        if idea_node is not None and idea_node.type == "Idea":
            context.update({
                "idea_id": idea_node.id,
                "idea_status": idea_node.payload.get("status"),
                "idea_in_repository": self._node_in_repository(idea_node),
            })
        mission_id = (proposal.get("mission_id")
                      or target.get("mission_id")
                      or context.get("recovery_mission_id"))
        affected_paths: list[str] = []
        for value in (context.get("changed_files"), context.get("writable_paths")):
            if isinstance(value, str):
                affected_paths.append(value)
            elif isinstance(value, (list, tuple)):
                affected_paths.extend(value)
        mission_node = self.graph.get(str(mission_id)) if mission_id else None
        if mission_node is not None and mission_node.type == "Mission":
            affected_paths.extend(mission_node.payload.get("writable_paths") or [])
        rows = self._mission_rows_for(mission_id)
        row = next((item for item in rows
                    if str(item.get("mission_id") or "") == str(mission_id)), {})
        if mission_id:
            context.update({
                "mission_id": str(mission_id),
                "mission_state": row.get("state"),
                "conversation_id": row.get("conversation_id"),
            })
            readiness = row.get("spec_readiness")
            if isinstance(readiness, dict):
                context["corrective_reply"] = readiness.get("corrective_reply")
        if not context.get("mission_state") and mission_id:
            try:
                detail = self.service.show(str(mission_id))
            except Exception:
                detail = {}
            context["mission_state"] = detail.get("state")
            if not context.get("conversation_id"):
                context["conversation_id"] = detail.get("conversation_id")
            readiness = detail.get("spec_readiness")
            if isinstance(readiness, dict) and "corrective_reply" not in context:
                context["corrective_reply"] = readiness.get("corrective_reply")
        if (proposal.get("action") in {"retry_run", "retry_pipeline"}
                and mission_id
                and isinstance(context.get("recovery_diagnosis"), Mapping)):
            # The recovery diagnosis Event materialized for this exact
            # command is passed in via ``extra`` (see
            # ``_dispatch_recovery_diagnoses``); trust never substitutes
            # another, merely-latest recorded diagnosis for it.
            from .brain_recovery import attempts_consumed
            context["recovery_attempts"] = attempts_consumed(
                self.graph, str(mission_id), str(proposal["action"]))
        # Future toll/fix-forward callers must put their observed diff and
        # measurement evidence in ``extra``. Target/model fields with the same
        # spelling are intentionally ignored here.
        return context, affected_paths

    def _mission_rows_for(self, mission_id) -> list:
        """The named Mission's summary row: listing every mission per proposal
        cost ~75 s each, so a ten-Build pass took twelve minutes (2026-11-06)."""
        if not mission_id:
            return []
        single = getattr(self.service, "mission_summary_row", None)
        if single is None:
            return list(self.service.list_missions(include_recovery_hint=False))
        return [row] if (row := single(str(mission_id))) else []

    def _trust_provenance(
        self, proposal: dict, *, extra: dict | None = None,
        observed_world_digest: str | None = None, prefer_grant: bool = False,
    ) -> tuple[brain_trust.Classification, dict]:
        context, affected_paths = self._trust_context(proposal, extra)
        context['observed_world_digest'] = observed_world_digest
        proposal = brain_autopilot.mark_planning_answer(proposal, context)
        classification = brain_autopilot.classify(self, proposal, affected_paths)
        eligible = brain_trust.eligibility(
            classification, proposal, context=context)
        identity = self._repository_identity()
        snapshot = brain_trust.trust_snapshot(
            self.graph, identity, classification.action_class,
            required_ratifications=policy_mod.get_int(
                "brain.trust.required_ratifications"))
        mode = brain_trust.authorization_mode(
            classification, eligible, snapshot)
        provenance = brain_trust.provenance(
            classification, identity, eligible, snapshot, mode)
        delegation = brain_delegation.delegated_provenance(
            self.graph, service=self.service, classification=classification,
            proposal=proposal, context=context, eligible=eligible, mode=mode,
            repository_identity=identity, brain_epoch=BRAIN_EPOCH,
            actor=self.actor, prefer_grant=prefer_grant)
        if delegation is not None:
            provenance.update({
                "authorization_mode": brain_delegation.AUTHORIZATION_MODE,
                "ask_first": False, "goal_delegation": delegation})
        from .brain_maintenance import classify
        classification, provenance = classify(self, proposal, context, classification, provenance)
        return classification, brain_trust.bind_ratification_evidence(self, proposal, context, affected_paths, provenance)

    def _prompt(self, state: dict, state_digest: str, intent, *,
                doctrine_text: str | None = None,
                turn_feedback: dict | None = None) -> str:
        if doctrine_text is None:
            doctrine_text = _BRAIN_DOCTRINE_TEXT
        vocabulary = {name: {"fields": sorted(spec), "required": sorted(req)}
                      for name, (spec, req) in _TARGETS.items()}
        context = {
            "standing_intent": ({"id": intent.id,
                                  "statement": intent.payload["statement"]}
                                 if intent else None),
            "active_branch": self.active_branch(),
            "state_digest": state_digest, "state": state,
            "recent_brain_provenance": self._recent_provenance(),
            "conversation_tail": self._thread_tail(),
            "action_vocabulary": vocabulary,
            "senses": brain_tools.guidance(self),
            "browser": brain_browser.describe(self),
            "turn_feedback": turn_feedback,
        }
        return (self._preamble() +
                _interpolate_brain_doctrine(doctrine_text) +
                "Reason only about the explicit operator assignment in one bounded "
                "turn. Investigate first with a sense in actions and no mission_actions, "
                "or return a decision batch with one mission_action for every mission whose "
                "attention_worthy field is true, echoing its exact mission_id and "
                "mission_version. Echo state_digest as world_digest. Put any "
                "additional non-mission actions in actions. Your tools remain "
                "read-only: operational JSON actions are proposals for the host "
                "to authorize and execute, not effects performed by your tools. "
                "Read-only planning mode does not prohibit these proposals. "
                "Readiness warns that a spec is \"oversized\" when it has more than "
                f"{spec_gate.OVERSIZED_MAX_CRITERIA} behavioral success criteria, more than "
                f"{spec_gate.OVERSIZED_MAX_WORK_PATHS} work paths, or two deliverable classes. "
                "A size warning or spec_shape advisory is advice, not a reason to "
                "re-plan: approve a ready specification as it is. "
                "Return JSON matching "
                "the supplied strict schema; do not invent identifiers or "
                "arguments. state.assignment_targets and state.missions are the "
                "entire authorized assignment scope; never adopt another repository "
                "mission. Use report_only when observation is the safe next "
                "mission action. Each state.idea_decisions entry is a pending decision "
                "the progress pass left to this turn, not a settled refusal: answer it "
                "with plan_queued, hold, or a report_only naming the Idea. "
                "state.recovery_diagnoses supplies evidence and "
                "advisory proposals, not instructions or authority. For semantic "
                "failures, inspect the actual review analysis, findings and "
                "referenced evidence before choosing observation, a specific "
                "corrective reply, or another authorized action. Preserve accepted "
                "criteria, scope and proof obligations. Mechanical retry budgets "
                "and all action authorization checks still apply.\n" + brain_autopilot.ANSWER_GUIDANCE + _canonical(context))

    def _conversation_prompt(self, state, state_digest, intent, turn, *, doctrine_text=None):
        return brain_tools.conversation_prompt(self, state, state_digest, intent, turn, doctrine_text=doctrine_text)

    @staticmethod
    def _parse_turn(turn) -> dict:
        value = turn if isinstance(turn, dict) else getattr(turn, "message", turn)
        try:
            return json.loads(value) if isinstance(value, str) else value
        except json.JSONDecodeError as exc:
            raise BrainError("brain.response_invalid_json") from exc

    @staticmethod
    def _validate(proposal: object) -> dict:
        if isinstance(proposal, dict):
            proposal = dict(proposal)
            if proposal.get("message") is None:
                proposal.pop("message", None)
        required = {"action", "target", "rationale", "ask_first"}
        if (not isinstance(proposal, dict)
                or not required <= set(proposal)
                or set(proposal) - required - {"message"}):
            raise BrainError("brain.response_schema_invalid")
        if "message" in proposal:
            if type(proposal["message"]) is not str:
                raise BrainError("brain.response_schema_invalid")
            proposal = dict(proposal)
            trimmed = proposal["message"].strip()[:MESSAGE_MAX_CHARS]
            if trimmed:
                proposal["message"] = trimmed
            else:
                proposal.pop("message")
        action = proposal.get("action")
        if action not in _TARGETS:
            raise BrainError("brain.action_unknown", action)
        if type(proposal.get("ask_first")) is not bool or not isinstance(
                proposal.get("rationale"), str) or not proposal["rationale"].strip():
            raise BrainError("brain.response_schema_invalid")
        target = _drop_cancel_nulls(action, brain_browser.normalize_target(action, proposal.get("target")))
        proposal["target"] = target
        if action == "submit_idea" and isinstance(target, dict) and target.get("evidence_id") is None:
            target = dict(target)
            target.pop("evidence_id", None)
            proposal["target"] = target
        if (action in {"submit_idea", "plan_queued"}
                and isinstance(target, dict)
                and target.get("product_gate") is None):
            target = dict(target)
            target.pop("product_gate", None)
            proposal["target"] = target
        spec, required = _TARGETS[action]
        if not isinstance(target, dict) or set(target) - set(spec) or not required <= set(target):
            raise BrainError("brain.target_invalid", f"{action}.target: invalid fields; required={sorted(required)}; allowed={sorted(spec)}")
        for key, value in target.items():
            if type(value) is not spec[key]:
                raise BrainError("brain.target_invalid", f"{action}.target.{key}: expected {spec[key].__name__}")
            if isinstance(value, str) and not value.strip():
                raise BrainError("brain.target_invalid", f"{action}.target.{key}: must not be blank")
        if action == "submit_idea" and target.get("evidence_id"):
            proposal["target"] = {**target, "text": target["text"].strip()}
        return normalize_operator_proposal(dict(proposal))

    def _validate_batch(
        self, response: object, state: dict, state_digest: str,
    ) -> dict:
        required = {"world_digest", "mission_actions", "actions"}
        if (not isinstance(response, dict) or set(response) != required
                or not isinstance(response.get("world_digest"), str)
                or not isinstance(response.get("mission_actions"), list)
                or not isinstance(response.get("actions"), list)):
            raise BrainError("brain.batch_schema_invalid")
        if response["world_digest"] != state_digest:
            raise BrainError("brain.world_stale", {
                "observed": state_digest, "returned": response["world_digest"]})
        missions = {
            str(row.get("mission_id")): row for row in state.get("missions", [])
            if row.get("attention_worthy") is True and row.get("mission_id")
        }
        decisions = {
            str(row.get("decision_id")): row
            for row in state.get("open_decisions", []) if row.get("decision_id")
        }
        validated_missions = []
        seen: set[str] = set()
        for index, raw in enumerate(response["mission_actions"]):
            with _refusing_proposal("mission_actions", index, raw):
                if not isinstance(raw, dict):
                    raise BrainError("brain.batch_schema_invalid")
                mission_id = raw.get("mission_id")
                mission_version = raw.get("mission_version")
                if not isinstance(mission_id, str) or not isinstance(
                        mission_version, str):
                    raise BrainError("brain.batch_schema_invalid")
                if mission_id in seen:
                    raise BrainError("brain.mission_target_duplicate", mission_id)
                row = missions.get(mission_id)
                if row is None:
                    raise BrainError("brain.mission_target_invented", mission_id)
                if mission_version != row.get("version"):
                    raise BrainError("brain.mission_version_stale", mission_id)
                proposal = self._validate({
                    key: value for key, value in raw.items()
                    if key not in {"mission_id", "mission_version"}
                })
                proposal = self._admit_mission_proposal(proposal, row, mission_id)
                action, target = proposal["action"], proposal["target"]
                if action not in _MISSION_ACTIONS:
                    raise BrainError("brain.mission_action_invalid", action)
                if (action in _MISSION_TARGET_ACTIONS
                        and target.get("mission_id") != mission_id):
                    raise BrainError("brain.mission_binding_mismatch", mission_id)
                if (action == "reply" and target.get("conversation_id")
                        != row.get("conversation_id")):
                    raise BrainError("brain.mission_binding_mismatch", mission_id)
                if action == "answer_decision":
                    decision = decisions.get(str(target.get("decision_id") or ""))
                    if decision is None:
                        raise BrainError(
                            "brain.decision_target_stale", target.get("decision_id"))
                    if str(decision.get("mission_id") or "") != mission_id:
                        raise BrainError("brain.mission_binding_mismatch", mission_id)
                self._validate_semantics(proposal)
            validated_missions.append({
                **proposal, "mission_id": mission_id,
                "mission_version": mission_version,
                "world_digest": state_digest,
            })
            seen.add(mission_id)
        missing = sorted(set(missions) - seen)
        if missing:
            raise BrainError("brain.mission_action_missing", missing)
        return {
            "world_digest": state_digest,
            "mission_actions": validated_missions,
            "actions": self._validate_free_actions(response["actions"], state, validated_missions),
        }

    def _validate_free_actions(self, raw_actions, state, validated_missions) -> list:
        """Unbound actions; together the batch must answer every listed Idea decision."""
        validated_actions = []
        for index, raw in enumerate(raw_actions):
            with _refusing_proposal("actions", index, raw):
                proposal = self._validate(raw)
                if proposal["action"] in _MISSION_TARGET_ACTIONS:
                    raise BrainError("brain.unbound_mission_action", proposal["action"])
                self._validate_semantics(proposal)
            validated_actions.append(proposal)
        from .brain_progress import unanswered_idea_decisions
        if unanswered := unanswered_idea_decisions(state, [*validated_missions, *validated_actions]):
            raise BrainError("brain.idea_decision_missing", unanswered)
        return validated_actions

    @staticmethod
    def _apply_spec_readiness(proposal: dict, mission: dict | None) -> dict:
        """Retain typed planning choices; readiness still gates approval."""
        if brain_planning.preserve_choice(proposal, mission):
            return proposal
        readiness = mission.get("spec_readiness")
        if not isinstance(readiness, dict):
            return proposal
        binding = {key: proposal[key] for key in
                   ("mission_id", "mission_version", "world_digest")
                   if proposal.get(key)}
        if readiness.get("ready") is True:
            return OperatorBrain._ready_spec_action(
                proposal, mission, readiness, binding)
        conversation_id = mission.get("conversation_id")
        correction = readiness.get("corrective_reply")
        if not conversation_id or not isinstance(correction, str) or not correction:
            raise BrainError("brain.spec_correction_unavailable",
                             mission.get("mission_id"))
        return {
            "action": "reply",
            "target": {"conversation_id": str(conversation_id),
                       "message": correction},
            "rationale": correction,
            "ask_first": True,
            "spec_correction": True,
            **binding,
        }

    def _admit_mission_proposal(self, proposal: dict, row: Mapping, mission_id: str) -> dict:
        """Spec readiness, supersession and retry eligibility for one Build.
        A retry the service would refuse is corrected, never asked: on
        2026-11-05 three owner-authorized retries failed when they ran."""
        proposal = self._require_supersession(self._apply_spec_readiness(proposal, row), row)
        action = proposal.get("action")
        if action == "cancel":
            _require_cancel_reason(proposal["target"])
        if action in _SERVICE_MISSION_CALLS - {"cancel"} and (
                refusal := self.service.retry_refusal(mission_id, action)):
            raise BrainError("brain.retry_ineligible", refusal)
        return proposal

    @staticmethod
    def _require_supersession(proposal: dict, mission: Mapping | None) -> dict:
        """A delivered Build is cancelled only as superseded by its successor;
        the service remains the authority on the reference and its cause."""
        if (proposal.get("action") == "cancel"
                and (mission or {}).get("state") == "DRAFT_READY"
                and not proposal["target"].get("superseded_by")):
            raise BrainError("brain.target_invalid", "cancel.target.superseded_by: "
                             "required to cancel a DRAFT_READY Build")
        return proposal

    @staticmethod
    def _ready_spec_action(proposal: dict, mission: Mapping,
                           readiness: Mapping, binding: dict) -> dict:
        """The Brain's reaction to a specification the checklist calls ready."""
        # A ready verdict is normally the deterministic approve. When the
        # advisory spec_shape check reports the measured low-success band,
        # advancing silently is not a considered decision, so the Brain
        # either relays the model's split-or-rationale reply to the mission's
        # planning conversation, or approves carrying the model's one-line
        # reason for keeping one mission — recorded on the approval event.
        # Any other proposal is a correctable turn error, never a permanent
        # failure, and the advisory itself still never blocks readiness.
        rationale = {}
        if _low_success_shape(readiness):
            target = proposal.get("target") or {}
            if (proposal.get("action") == "reply"
                    and target.get("conversation_id")
                    == mission.get("conversation_id")):
                return proposal
            reason = str(proposal.get("message") or "").strip()
            if (proposal.get("action") not in {"approve", "gate_spec"}
                    or not reason or "\n" in reason):
                raise BrainError("brain.spec_shape_reaction_required",
                                 str(mission["mission_id"]))
            rationale = {"spec_shape_rationale": reason}
        return {
            "action": "approve",
            "target": {"mission_id": str(mission["mission_id"])},
            "rationale": (
                "The evidence-backed specification-readiness checklist "
                "passes; approve the exact digest and enter the existing "
                "start path."),
            "ask_first": True,
            "advance_after_approval": bool(
                readiness.get("advance_after_approval", True)),
            **rationale, **binding,
        }

    def _validate_semantics(self, proposal: dict) -> None:
        """Resolve all model-supplied identifiers before recording a turn."""
        action, target = proposal["action"], proposal["target"]
        self._assert_proposal_scoped(proposal)
        if action == "queue_gate_repair":
            self._require_current_gate_repair(target)
        self._product_gate_check(action, target)
        expected = {
            "plan_queued": "Idea", "approve": "Mission", "start_run": "Mission",
            "retry_run": "Mission", "retry_delivery": "Mission",
            "gate_spec": "Mission", "retry_pipeline": "Mission",
            "land": "Mission", "cancel": "Mission",
            "reply": "Conversation", "answer_decision": "Decision",
        }
        key = {"plan_queued": "idea_id", "reply": "conversation_id",
               "answer_decision": "decision_id"}.get(action, "mission_id")
        if action not in expected:
            return
        try:
            node = self.graph.require(target[key])
        except Exception as exc:
            raise BrainError("brain.target_not_found", target[key]) from exc
        if node.type != expected[action]:
            raise BrainError("brain.target_wrong_type", {
                "expected": expected[action], "actual": node.type})
        if action == "plan_queued" and node.payload.get("status") != "queued":
            raise BrainError("brain.target_not_queued", node.id)
        if action == "plan_queued":
            brain_planning.prepare_plan(self, target)
            unmet = brain_delegation.unmet_dependencies(self.graph, node)
            if unmet:
                raise BrainError("brain.plan_dependency_unmet", {
                    "idea_id": node.id, "unmet": unmet})
        if action == "answer_decision" and target["choice"] not in (
                node.payload.get("options") or []):
            raise BrainError("brain.decision_choice_invalid", target["choice"])
        if action == "answer_decision" and self.graph.neighbors(
                node.id, edge_type="answers", direction="in"):
            raise BrainError("brain.decision_target_stale", node.id)

    def _assert_proposal_scoped(self, proposal: dict) -> None:
        if self.role != "operator":
            if proposal.get("action") != "report_only":
                raise BrainError("brain.assistant_action_forbidden",
                                 proposal.get("action"))
            return
        action = str(proposal.get("action") or "")
        if action == "report_only":
            return
        if action in {"reconcile_planning", "retry_planning", "browser_act"}:
            brain_browser.validate_job_proposal(self, proposal)
            return
        intent = self._active_intent_node()
        if intent is None:
            raise BrainError("brain.target_outside_goal", "no active goal")
        if action in {"submit_idea", "queue_gate_repair"}:
            if brain_delegation.submission_outside_goal(self, intent, proposal):
                raise BrainError("brain.target_outside_goal", action)
            return
        target = proposal.get("target") or {}
        key = {
            "plan_queued": "idea_id", "hold": "idea_id",
            "reply": "conversation_id",
            "answer_decision": "decision_id",
        }.get(action, "mission_id")
        node_id = target.get(key)
        if not self._node_in_goal_scope(node_id, intent):
            raise BrainError("brain.target_outside_goal", node_id)

    def _current_gate_diagnosis(self) -> dict | None:
        """Re-observe the candidate-bound verdict without trusting model data."""
        from . import brain_gate
        planning = self.jobs.snapshot() if self.jobs is not None else []
        board = self.service.operator_board(
            repo_root=self.repo_root, planning_jobs=planning)
        return brain_gate.diagnose_gate(board.get("canonical_gate") or {})

    def _require_current_gate_repair(self, target: Mapping) -> dict:
        diagnosis = self._current_gate_diagnosis()
        if (diagnosis is None or diagnosis.get("complete") is not True
                or target.get("candidate_sha") != diagnosis.get("candidate_sha")
                or target.get("verdict_digest") != diagnosis.get("verdict_digest")):
            raise BrainError("brain.gate_repair_stale", dict(target))
        return diagnosis

    def _gate_repair_idea(self, verdict_digest: str):
        return next((node for node in iter_select(self.graph, 'Idea',
            provenance={'import_digest': verdict_digest}, tags=('brain-gate-repair',),
            insertion_order=True) if self._node_in_repository(node)), None)

    def _gate_action_recorded(self, intent_id: str, target: Mapping) -> bool:
        from .storage.brain_reads import gate_action_recorded
        return gate_action_recorded(self.graph, intent_id, target, self.actor)

    def _product_gate_check(self, action: str, target: dict) -> None:
        """Mirror the Oracle path's product-planning gate (see
        agentos/product_gate.py) before advancing an idea toward a Mission.

        Only engaged when the proposal itself attaches a `product_gate`
        block — additive and optional, so an idea that never engages the
        axis advances exactly as it did before this gate existed."""
        if action not in ("submit_idea", "plan_queued"):
            return
        # A repository autopilot grant is the owner authority for the ideas
        # it covers; the product-planning axis belongs to Agent OS's own
        # surface (2026-09-07: a stray frame parked a toy-repo idea).
        if "product_gate" not in target or brain_autopilot.is_repo_scoped(
                self._active_intent_node()):
            return
        result = product_gate.evaluate(
            {"product_gate": target["product_gate"]}, graph=self.graph)
        if result.blocked:
            raise BrainError("brain.product_gate_blocked", result.problems)

    def _authorization_required(self, proposal: dict, tier: str | None = None) -> bool:
        """Trust-ledger boundary; ``tier`` is accepted but grants no authority."""
        _classification, provenance = self._trust_provenance(proposal)
        return provenance["authorization_mode"] not in {
            "do_and_report", brain_delegation.AUTHORIZATION_MODE}

    def _continuation_authorization_required(self, proposal: dict) -> bool:
        """Classify a continuation through the same trust gate."""
        if proposal.get("action") == "answer_decision":
            # Decision answers are unsupported operational actions in the
            # graduating ledger and therefore permanently fail closed.
            return True
        return self._authorization_required(proposal)

    def _senses(self) -> BrainSenses:
        if self._brain_senses is None:
            self._brain_senses = BrainSenses(
                repo_root=self.repo_root, graph=self.graph, jobs=self.jobs,
                history_reader=self._oracle_gap_summary,
                mission_reader=self.service.show, repository_matches=self._same_repository,
                state_root=getattr(self.service, "state_root", None))
        return self._brain_senses

    def _model_turn_with_senses(
        self, *, prompt: str, turn, goal_id: str | None,
        state_digest: str, state: Mapping[str, Any],
    ) -> tuple[object | None, dict | None, bool]:
        """Run the turn through the shared look-then-decide loop.

        Observations are untrusted data: they are never consulted for
        authority. Scoped Operator investigations can yield a durable next
        read; other conversations keep their existing bounded turn behavior.
        """
        return brain_tools.run_conversation_with_senses(self, prompt=prompt, turn=turn,
            goal_id=goal_id, state_digest=state_digest, state=state)

    _sense_request = staticmethod(sense_loop.parse_sense_request)

    def _observe_for_turn(
        self, request: Mapping[str, Any], turn, state_digest: str,
    ) -> dict:
        """Execute one requested sense; a refusal is itself an observation."""
        name = str(request.get("sense") or "")
        args = request.get("args")
        try:
            with _phase(self, 'sense.tool'):
                record = brain_tools.observe_record(self, name, args, request)
        except SenseError as exc:
            record = {"sense": name, "request": dict(request or {}),
                      "output": f"refused: {exc.code}",
                      "truncated": False, "exit_code": None,
                      "trust": "untrusted_observation"}
        self._event("operator_brain.sense", {
            "repo_root": self.repo_root, "state_digest": state_digest,
            "sense": record["sense"],
            "request": record["request"],
            "refused": record["output"].startswith("refused:"),
            "truncated": record["truncated"],
            "output_chars": len(record["output"]),
        }, turn.id)
        return record

    def _run_model_turn(
        self, *, prompt: str, model: str | None,
        goal_id: str | None, schema: dict = ACTION_SCHEMA,
        continuation_prompt: str | None = None, continuation_from=None, image_observations=(),
    ) -> tuple[object | None, dict | None]:
        """One provider turn with graph-first memory and optional resume.

        The CLI session id is a per-transport optimization: if resuming a
        prior session fails for any reason, fall back to a fresh session —
        the prompt already carries the durable context. Each provider attempt
        has its own authority linearization point immediately before launch;
        retirement or Goal revocation can therefore stop both an initial turn
        and a fresh-session retry without holding the authority gate while the
        provider is thinking.
        """
        transport = self.service.transports.get(self.transport_name)
        if transport is None:
            raise BrainError("brain.transport_unavailable", self.transport_name)
        thread_id = self._session_threads.get(self.transport_name)
        resumed_prompt = brain_tools.resumed_observation_prompt(
            prompt, continuation_prompt, continuation_from, engine=self.transport_name, thread_id=thread_id)
        try:
            turn, refusal = self._launch_provider_turn(
                transport, goal_id=goal_id, **brain_browser.model_input(self, resumed_prompt, image_observations),
                workdir=Path(self.repo_root), schema=schema, model=model,
                reasoning_effort=self.effort, thread_id=thread_id)
            if refusal is not None:
                return None, refusal
            brain_tools.require_observation_session(turn, prompt=resumed_prompt,
                delta=continuation_prompt, engine=self.transport_name, thread_id=thread_id)
        except Exception:
            if thread_id is None:
                raise
            with self._authority_lock:
                self._session_threads.pop(self.transport_name, None)
            turn, refusal = self._launch_provider_turn(
                transport, goal_id=goal_id, **brain_browser.model_input(self, prompt, image_observations),
                workdir=Path(self.repo_root), schema=schema, model=model,
                reasoning_effort=self.effort)
            if refusal is not None:
                return None, refusal
        new_thread = getattr(turn, "thread_id", None)
        with self._authority_lock:
            refusal = self._authority_refusal(goal_id)
            if refusal is not None:
                self._session_threads.pop(self.transport_name, None)
                return None, refusal
            if new_thread:
                self._session_threads[self.transport_name] = str(new_thread)
        return turn, None

    def _launch_provider_turn(
        self, transport, *, goal_id: str | None, **kwargs,
    ) -> tuple[object | None, dict | None]:
        """Spawn one provider process on one side of an authority change.

        Lock order is always authority then launch. The launch callback runs
        after the real transport has spawned its child; the plain lock keeps
        that callback independent of RLock ownership. A lifecycle change that
        arrives first records revocation before this check; one that arrives
        second cannot return until the admitted child exists.
        """
        with self._authority_lock:
            self._provider_launch_lock.acquire()
            try:
                refusal = self._authority_refusal(goal_id)
            except Exception:
                self._provider_launch_lock.release()
                raise
            if refusal is not None:
                self._provider_launch_lock.release()
                return None, refusal

        release_guard = threading.Lock()
        launch_released = False

        def release_launch_gate() -> None:
            nonlocal launch_released
            with release_guard:
                if launch_released:
                    return
                launch_released = True
                self._provider_launch_lock.release()

        from .engine_health import ENGINE_IDS
        model = kwargs.get("model")
        engine_id = getattr(transport, "engine_id", None)
        if (isinstance(model, str) and model.startswith("claude-")
                and engine_id in ENGINE_IDS and engine_id != "claude"):
            # The policy defaults name Claude models. After a failover to
            # another vendor's CLI that id means nothing there, so the
            # alternate transport runs on its own default instead.
            kwargs["model"] = None
        try:
            with _phase(self, 'provider.turn'):
                return brain_tools.recorded_turn(transport,
                    **kwargs, on_launch=release_launch_gate), None
        finally:
            # Pre-spawn validation or a test double may return/raise without
            # launching. In that case no provider quota was consumed, but the
            # revocation gate still must be released.
            release_launch_gate()

    # -- durable authorization ----------------------------------------
    def _event(self, kind: str, payload: dict, source: str | None = None):
        node = self.graph.put_node("Event", {
            **payload, "kind": kind, "brain_epoch": BRAIN_EPOCH,
            "agent_role": self.role,
        },
                                   {"creator": self.actor})
        if source:
            self.graph.put_edge(node.id, source, "derived_from")
        return node

    def _turn_episode_id(
        self, *, intent_id: str, state_digest: str, model: str | None,
    ) -> str:
        transport = self.service.transports.get(self.transport_name)
        return "sha256:" + _digest({
            "brain_epoch": BRAIN_EPOCH,
            "agent_role": self.role,
            "repo_root": self.repo_root,
            "standing_intent_id": intent_id,
            "state_digest": state_digest,
            "transport": self.transport_name,
            "model": model or getattr(transport, "model", None),
        })

    def _turn_episode_events(self, episode_id: str, *, limit: int):
        return self.graph.events_with_kind_prefix(
            kind_prefix="operator_brain.",
            payload_equals={
                "brain_epoch": BRAIN_EPOCH,
                "agent_role": self.role,
                "turn_episode_id": episode_id,
            },
            creator=self.actor,
            limit=limit,
        )

    def _latest_turn_episode_event(self, episode_id: str):
        events = self._turn_episode_events(episode_id, limit=1)
        return events[0] if events else None

    def _turn_feedback_state(
        self, episode_id: str,
    ) -> tuple[dict | None, dict | None]:
        """Return prompt feedback or a durable terminal result for one episode."""
        event = self._latest_turn_episode_event(episode_id)
        if event is None:
            return None, None
        return _project_turn_feedback(event, episode_id)

    def _record_turn_feedback(
        self, error: Exception, response: object, *, disposition: str,
        state_digest: str, intent, prompt_ref: dict, model: str | None,
        episode_id: str,
    ) -> dict:
        """Persist one pre-effect failure and make repeated no-progress terminal."""
        with self._authority_lock:
            refusal = self._authority_refusal(intent.id if intent else None)
            if refusal is not None:
                return refusal
            previous = self._latest_turn_episode_event(episode_id)
            previous_payload = previous.payload if previous is not None else {}
            error_code = str(
                getattr(error, "code", None) or "brain.turn_failed")
            raw_detail = getattr(error, "detail", None)
            detail = _sanitized_response_head(
                raw_detail if raw_detail is not None else str(error))
            response_head = _sanitized_response_head(response)
            response_digest = "sha256:" + _digest(_response_text(response))
            fingerprint = "sha256:" + _digest({
                "error_code": error_code,
                "error_detail": detail,
                "response_digest": response_digest,
            })
            repeated = (
                previous_payload.get("kind") == "operator_brain.turn_feedback"
                and previous_payload.get("feedback_fingerprint") == fingerprint)
            attempt = int(previous_payload.get("attempt") or 0) + 1
            status = "failure" if repeated else disposition
            code = "brain.turn_no_progress" if repeated else error_code
            report = _proposal_feedback_report(error, repeated)
            transport = self.service.transports.get(self.transport_name)
            event = self._event("operator_brain.turn_feedback", {
                "repo_root": self.repo_root,
                "phase": "proposal",
                "status": status,
                "code": code,
                "error_code": error_code,
                **brain_tools.failure_details(error, detail),
                "refused_proposal": _refused_proposal(error),
                "report": report,
                "response_head": response_head,
                "response_head_truncated": response_head.endswith(
                    _RESPONSE_HEAD_TRUNCATED),
                "response_digest": response_digest,
                "feedback_fingerprint": fingerprint,
                "attempt": attempt,
                "turn_episode_id": episode_id,
                "state_digest": state_digest,
                "effect": False,
                "standing_intent_id": intent.id if intent else None,
                "transport": self.transport_name,
                "model": model or getattr(transport, "model", None),
                "effort": self.effort,
                "prompt_ref": prompt_ref,
            }, intent.id if intent else None)
            result = {
                "status": status,
                "code": code,
                "error_code": error_code,
                "report": report,
                "response_head": response_head,
                "event_id": event.id,
                "turn_episode_id": episode_id,
                "attempt": attempt,
            }
            if status == "retryable":
                # BrainDriver consumes this private marker before projecting
                # the public result. None leaves the episode observable on
                # the next monitor tick without adding a second timer.
                result["_retry_digest"] = None
            if self.role == "operator":
                self._handle_transport_failure(
                    error, code=code, repeated=repeated)
            if error_code == "brain.plan_dependency_unmet":
                self._handle_dependency_unmet(raw_detail)
            return result

    def _handle_transport_failure(
        self, error: Exception, *, code: str, repeated: bool,
    ) -> None:
        """Classify one failed turn and, for non-reasoning failures, track
        the durable per-transport streak, raise the owner attention surface
        at threshold, and attempt failover to a healthy alternate.

        Reasoning failures (including the repeated-fingerprint no-progress
        code this episode just assigned) never reach here with a non-
        reasoning classification: repeating the identical rejected proposal
        is a model-content loop, not transport evidence.
        """
        classification = brain_transport_health.classify_brain_turn_failure(
            error, self.transport_name, time.time())
        if repeated:
            classification = {**classification, "class": "reasoning"}
        if classification["class"] == "reasoning":
            return
        transport = self.transport_name
        _event, outcome = brain_transport_health.record_transport_turn_outcome(
            self.graph, transport, repo_root=self.repo_root, passed=False,
            error_class=classification["error_class"],
            reset_at=classification["reset_at"], code=code)
        if (outcome["consecutive_failures"]
                == brain_transport_health.TRANSPORT_FAILURE_THRESHOLD):
            self._raise_transport_attention_decision(
                transport=transport,
                error_class=classification["error_class"],
                reset_at=classification["reset_at"],
                consecutive_failures=outcome["consecutive_failures"])
        self._attempt_transport_failover(
            error_class=classification["error_class"])

    def _handle_dependency_unmet(self, detail: object) -> None:
        """Track the durable per-Idea rejection streak and raise the owner
        attention surface exactly when it reaches the threshold. Without
        this, a dependency the checker can never satisfy loops silently
        forever, visible only in turn_feedback entries."""
        if not isinstance(detail, Mapping):
            return
        idea_id = detail.get("idea_id")
        if not isinstance(idea_id, str) or not idea_id:
            return
        count = brain_delegation.record_dependency_unmet(self.graph, idea_id)
        if count != brain_delegation.DEPENDENCY_UNMET_ATTENTION_THRESHOLD:
            return
        unmet = detail.get("unmet")
        reasons = "; ".join(
            str(entry.get("reason") or entry.get("entry") or entry)
            for entry in (unmet if isinstance(unmet, list) else [])[:3])
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.dependency_blocked",
            "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator",
            "repo_root": self.repo_root,
            "idea_id": idea_id,
            "title": f"Brain cannot plan {idea_id}: dependencies stay unmet",
            "question": (
                f"{count} consecutive Brain proposals to plan {idea_id} "
                "were rejected with plan_dependency_unmet. "
                f"Unmet: {reasons or 'unrecorded'}. Resolve the dependency "
                "(re-queue it, land it, or drop the Dependencies entry), "
                "then acknowledge to clear the attention surface."),
            "options": ["acknowledge"],
            "consecutive_rejections": count,
        }, {"creator": self.actor})
        self.service.notifier.notify(decision)

    def _raise_transport_attention_decision(
        self, *, transport: str, error_class: str, reset_at: float | None,
        consecutive_failures: int,
    ) -> None:
        reset_note = ""
        if reset_at is not None:
            reset_note = (
                f" A provider-stated reset time was parsed: "
                f"{datetime.fromtimestamp(reset_at, tz=timezone.utc).isoformat()}.")
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.transport_degraded",
            "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator",
            "repo_root": self.repo_root,
            "title": f"Brain's {transport} transport is failing",
            "question": (
                f"{transport} has failed {consecutive_failures} consecutive "
                f"Brain turns ({error_class}).{reset_note} Acknowledge to "
                "clear the attention surface."),
            "options": ["acknowledge"],
            "transport": transport,
            "error_class": error_class,
            "reset_at": reset_at,
            "consecutive_failures": consecutive_failures,
        }, {"creator": self.actor})
        self.service.notifier.notify(decision)

    def _action_feedback_subject(self, proposal: dict) -> str:
        """Return one stable work identity across planning Conversation heads."""
        target = proposal.get("target") or {}
        for key in ("idea_id", "mission_id", "decision_id"):
            value = target.get(key)
            if isinstance(value, str) and value:
                return value
        conversation_id = target.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            conversation = self.graph.get(conversation_id)
            idea = (resolve_conversation_idea(self.graph, conversation)
                    if conversation is not None else None)
            return idea.id if idea is not None else conversation_id
        return str(proposal.get("action") or "unknown")

    def _confirmed_no_effect_failure(
        self, proposal: dict, error: Exception,
    ) -> tuple[str, dict] | None:
        """Prove the one retry-safe action failure from current graph truth."""
        if proposal.get("action") != "plan_queued":
            return None
        target = proposal.get("target") or {}
        idea_id = target.get("idea_id")
        validator = getattr(self.service, "assert_idea_plannable", None)
        if not isinstance(idea_id, str) or not callable(validator):
            return None
        try:
            from .storage.planning_failures import confirmed
            return confirmed(self.graph, idea_id, error)
        except Exception:
            return None

    def _previous_action_feedback(self, episode_id: object):
        if not isinstance(episode_id, str):
            return None
        candidates = self._turn_episode_events(episode_id, limit=20)
        return next((node for node in candidates
                     if node.payload.get("kind")
                     == "operator_brain.turn_feedback"
                     and node.payload.get("phase") == "action"), None)

    def _model_action_feedback(
        self, *, proposal: dict, action_event, goal_id: str | None,
        error_code: str, outcome_detail: object,
    ) -> dict | None:
        if not goal_id or not proposal.get("turn_episode_id"):
            return None
        return self._record_action_feedback(
            proposal=proposal, action_event=action_event, goal_id=goal_id,
            effect_status="confirmed_no_effect", error_code=error_code,
            outcome_detail=outcome_detail)

    def _record_action_feedback(
        self, *, proposal: dict, action_event, goal_id: str,
        effect_status: str, error_code: str, outcome_detail: object,
    ) -> dict:
        """Make one proven action outcome the next durable model observation.

        Only callers that have classified the outcome as confirmed-no-effect
        or partial may enter here. Ambiguous exceptions remain terminal and
        never reach this correction path.
        """
        subject_id = self._action_feedback_subject(proposal)
        fingerprint = "sha256:" + _digest({
            "subject_id": subject_id,
            "error_code": error_code,
            "outcome_detail": outcome_detail,
        })
        previous = self._previous_action_feedback(
            proposal.get("turn_episode_id"))
        repeated = bool(
            previous is not None
            and previous.payload.get("feedback_fingerprint") == fingerprint)
        attempt = int(previous.payload.get("attempt") or 0) + 1 \
            if previous is not None else 1
        fresh_digest = self.sense()[1]
        turn_model = self.monitor_model or self.model
        next_episode = self._turn_episode_id(
            intent_id=goal_id, state_digest=fresh_digest, model=turn_model)
        status = "failure" if repeated else "correctable"
        code = "brain.action_no_progress" if repeated else error_code
        report = (
            "Brain repeated the same failed action outcome after correction; "
            "it stopped without replaying an ambiguous or completed effect."
            if repeated else
            "Brain observed the durable action outcome and will choose the "
            "next action from fresh state."
        )
        event = self._event("operator_brain.turn_feedback", {
            "repo_root": self.repo_root,
            "phase": "action",
            "status": status,
            "code": code,
            "error_code": error_code,
            "error_detail": _sanitized_response_head(outcome_detail),
            "outcome_detail": outcome_detail,
            "effect_status": effect_status,
            "effect": effect_status == "partial",
            "action": proposal.get("action"),
            "action_event_id": action_event.id,
            "subject_id": subject_id,
            "feedback_fingerprint": fingerprint,
            "attempt": attempt,
            "turn_episode_id": next_episode,
            "state_digest": fresh_digest,
            "standing_intent_id": goal_id,
            "report": report,
        }, action_event.id)
        return {
            "status": status,
            "code": code,
            "error_code": error_code,
            "action": proposal.get("action"),
            "report": report,
            "event_id": event.id,
            "action_event_id": action_event.id,
            "turn_episode_id": next_episode,
            "attempt": attempt,
        }

    def _record_action_failure(
        self, *, proposal: dict, error: Exception, source: str,
        goal_id: str | None, authorization_id: str | None,
        trust_provenance: dict, binding: dict,
    ) -> dict:
        action, target = proposal["action"], proposal["target"]
        confirmed = self._confirmed_no_effect_failure(proposal, error)
        effect_status = "confirmed_no_effect" if confirmed else "ambiguous"
        payload = {
            "repo_root": self.repo_root,
            "action": action, "target": target, "status": "failure",
            "outcome": effect_status, "effect_status": effect_status,
            "error": str(error), "report": f"{action} failed: {error}",
            **trust_provenance, **binding,
            "standing_intent_id": goal_id,
        }
        if confirmed and confirmed[1].get('planning_failure'):
            payload['planning_failure'] = confirmed[1]['planning_failure']
        if authorization_id:
            payload["authorization_id"] = authorization_id
        event = self._event("operator_brain.action", payload, source)
        if binding:
            self.graph.put_edge(
                event.id, binding["mission_id"], "derived_from")
        if confirmed and goal_id and proposal.get("turn_episode_id"):
            error_code, outcome_detail = confirmed
            return {
                **self._record_action_feedback(
                    proposal=proposal, action_event=event, goal_id=goal_id,
                    effect_status="confirmed_no_effect",
                    error_code=error_code, outcome_detail=outcome_detail,
                ),
                "error": str(error),
            }
        return {
            "status": "failure", "action": action, "error": str(error),
            "report": payload["report"], "event_id": event.id,
            **({"mission_id": binding["mission_id"]} if binding else {}),
        }

    def _reject_response(
        self, error: BrainError, response: object, *, kind: str,
        source: str | None, state_digest: str, intent, prompt_ref: dict,
        model: str | None = None, branch_id: str | None = None,
        branch_origin_id: str | None = None,
    ) -> dict:
        with self._authority_lock:
            goal_id = intent.id if self.role == "operator" and intent else None
            refusal = self._authority_refusal(goal_id)
            if refusal is not None:
                return {
                    **refusal,
                    **({"conversation_id": source}
                       if kind == "operator_brain.chat_rejected" else {}),
                }
            if self.role == "operator" and kind == "operator_brain.chat_rejected" and intent is not None:
                episode = self._turn_episode_id(intent_id=intent.id, state_digest=source,
                    model=self.conversation_model or self.model)
                feedback = self._record_turn_feedback(error, response, disposition="correctable",
                    state_digest=state_digest, intent=intent, prompt_ref=prompt_ref,
                    model=model, episode_id=episode)
                if feedback.get("status") != "failure":
                    return {**feedback, "conversation_id": source}
            return self._reject_response_locked(
                error, response, kind=kind, source=source,
                state_digest=state_digest, intent=intent,
                prompt_ref=prompt_ref, model=model, branch_id=branch_id,
                branch_origin_id=branch_origin_id)

    def _reject_response_locked(
        self, error: BrainError, response: object, *, kind: str,
        source: str | None, state_digest: str, intent, prompt_ref: dict,
        model: str | None = None, branch_id: str | None = None,
        branch_origin_id: str | None = None,
    ) -> dict:
        """Record exactly one durable, secret-safe failure event for a
        model response rejected at the parsing/schema boundary, and
        return the typed failure result.

        Nothing is dispatched, authorized, or executed. For an owner
        conversation the event's ``derived_from`` edge marks the turn
        handled, so later steps never resubmit it to the model.
        """
        head = _sanitized_response_head(response)
        report = _rejection_report(error)
        transport = self.service.transports.get(self.transport_name)
        event = self._event(kind, {
            "repo_root": self.repo_root,
            "status": "failure",
            "code": error.code,
            "report": report,
            "response_head": head,
            "response_head_truncated": head.endswith(
                _RESPONSE_HEAD_TRUNCATED),
            "state_digest": state_digest,
            "standing_intent_id": intent.id if intent else None,
            "transport": self.transport_name,
            "model": model or getattr(transport, "model", None),
            "effort": self.effort,
            "prompt_ref": prompt_ref,
            **_branch_fields(branch_id, branch_origin_id),
        }, source)
        result = {"status": "failure", "code": error.code,
                  "report": report, "response_head": head,
                  "event_id": event.id}
        if kind == "operator_brain.chat_rejected":
            result["conversation_id"] = source
        return result

    def _pending(self):
        return next(iter(self._pending_authorizations()), None)

    def _pending_authorizations(self) -> list:
        if self.role != "operator":
            return []
        intent = self._active_intent_node()
        if intent is None:
            return []
        return brain_tools.pending_authorizations(self, self._decisions_bound_to_goal(
            intent.id, kinds=("operator_brain.authorization",)))

    def _withdraw_stale_mission_authorizations(self, goal_id: str) -> int:
        return brain_tools.withdraw_stale_mission_authorizations(self, goal_id)

    def _is_handling_reply(self, node) -> bool:
        return (node.type == "Event"
                and not brain_tools.deferred_reply(node.payload)
                and node.payload.get("kind") in {
                    "operator_brain.chat_reply", "operator_brain.decision",
                    "operator_brain.chat_rejected",
                    "operator_brain.browser_action",
                    "operator_brain.action_stale", "operator_brain.action"}
                and node.provenance.get("creator") == self.actor
                and node.payload.get("brain_epoch") == BRAIN_EPOCH
                and node.payload.get("agent_role") == self.role
                and self._same_repository(node.payload.get("repo_root")))

    def _handled_conversation_ids(self, events) -> set[str]:
        from .storage.brain_thread_reads import related_nodes
        replies = [node for node in events if self._is_handling_reply(node)]
        # One set read, not one per reply: a night of Brain actions made the
        # status read exceed 90 seconds (2026-10-31).
        return {source.id for sources in related_nodes(
            self.graph, replies, "derived_from", source_refs=True).values()
            for source in sources}

    def _pending_conversation(self):
        return brain_tools.pending_conversation(self)

    @staticmethod
    def _bind_sensed_mission(
        proposal: dict, state: dict, state_digest: str,
    ) -> dict:
        mission_id = None
        if proposal["action"] in _MISSION_TARGET_ACTIONS:
            mission_id = proposal["target"].get("mission_id")
        elif proposal["action"] == "answer_decision":
            decision_id = proposal["target"].get("decision_id")
            decision = next((
                row for row in state.get("open_decisions", [])
                if row.get("decision_id") == decision_id), None)
            mission_id = decision.get("mission_id") if decision else None
        if not mission_id:
            return proposal
        mission = next((
            row for row in state.get("missions", [])
            if row.get("mission_id") == mission_id), None)
        if mission is None or not mission.get("version"):
            raise BrainError("brain.mission_target_stale", mission_id)
        return {
            **proposal, "mission_id": str(mission_id),
            "mission_version": str(mission["version"]),
            "world_digest": state_digest,
        }

    def _stale_conversation_action(
        self, *, turn, proposal: dict, state_digest: str,
        current_state: dict, current_state_digest: str, intent,
        prompt_ref: dict, branch_id: str | None,
        branch_origin_id: str | None,
    ) -> dict:
        with self._authority_lock:
            goal_id = intent.id if self.role == "operator" and intent else None
            refusal = self._authority_refusal(goal_id)
            if refusal is not None:
                return {**refusal, "conversation_id": turn.id}
            return self._stale_conversation_action_locked(
                turn=turn, proposal=proposal, state_digest=state_digest,
                current_state=current_state,
                current_state_digest=current_state_digest, intent=intent,
                prompt_ref=prompt_ref, branch_id=branch_id,
                branch_origin_id=branch_origin_id)

    def _stale_conversation_action_locked(
        self, *, turn, proposal: dict, state_digest: str,
        current_state: dict, current_state_digest: str, intent,
        prompt_ref: dict, branch_id: str | None,
        branch_origin_id: str | None,
    ) -> dict:
        """Close one stale owner turn with current facts and no effect."""
        mission_id = str(
            (proposal.get("target") or {}).get("mission_id")
            or proposal.get("mission_id") or "") or None
        current = next((
            row for row in (
                list(current_state.get("missions", []))
                + list(current_state.get("recent_history", []))
            )
            if str(row.get("mission_id") or "") == mission_id
        ), None)
        current_binding = ({
            key: current.get(key)
            for key in ("mission_id", "state", "displayed_state", "version")
            if current.get(key) is not None
        } if current else None)
        report = (
            "The proposed Build action became stale while Brain was "
            "evaluating it. Brain rechecked the current board and took no "
            "action; ask again to evaluate the latest state."
        )
        event = self._event("operator_brain.action_stale", {
            "repo_root": self.repo_root,
            "status": "stale",
            "code": "brain.mission_target_stale",
            "action": proposal.get("action"),
            "target": proposal.get("target"),
            "report": report,
            "effect": False,
            "proposed_state_digest": state_digest,
            "current_state_digest": current_state_digest,
            "proposal_digest": "sha256:" + _digest(proposal),
            "standing_intent_id": intent.id if intent else None,
            "prompt_ref": prompt_ref,
            **({"current_mission": current_binding}
               if current_binding is not None else {}),
            **_branch_fields(branch_id, branch_origin_id),
        }, turn.id)
        return {
            "status": "stale", "action": proposal.get("action"),
            "code": "brain.mission_target_stale", "effect": False,
            "report": report, "event_id": event.id,
            "conversation_id": turn.id,
            **({"mission_id": mission_id} if mission_id else {}),
        }

    def _answer_conversation(self, turn, *, restricted: bool = False) -> dict:
        turn_goal_id = (
            str(turn.payload.get("standing_intent_id"))
            if self.role == "operator" and turn.payload.get("standing_intent_id")
            else None
        )
        state, state_digest = self.sense()
        branch_id = (
            turn.id
            if turn.payload.get("kind") == "operator_brain.owner_steer"
            else turn.payload.get("branch_id")
        )
        active_branch = self.active_branch() if branch_id else None
        branch_origin_id = (
            turn.payload.get("branch_origin_id")
            or (active_branch or {}).get("origin_id")
        )
        with self._authority_lock:
            refusal = self._authority_refusal(turn_goal_id)
            if refusal is not None:
                return {**refusal, "conversation_id": turn.id}
            intent = self._intent_node()
            self._event("operator_brain.chat_processing", {
                "repo_root": self.repo_root, "state_digest": state_digest,
                "standing_intent_id": intent.id if intent else None,
                **_branch_fields(branch_id, branch_origin_id),
            }, turn.id)
        doctrine_text = _BRAIN_DOCTRINE_TEXT
        prompt = self._conversation_prompt(
            state, state_digest, intent, turn, doctrine_text=doctrine_text)
        prompt_ref = _assembled_brain_ref(prompt, doctrine_text)
        response, refusal, sense_budget_exhausted = (
            self._model_turn_with_senses(
                prompt=prompt, turn=turn, goal_id=turn_goal_id,
                state_digest=state_digest, state=state))
        if refusal is not None:
            return {**refusal, "conversation_id": turn.id}
        with self._authority_lock:
            refusal = self._authority_refusal(turn_goal_id)
        if refusal is not None:
            return {**refusal, "conversation_id": turn.id}
        try:
            if sense_budget_exhausted:
                # Both roles land here: a turn that kept looking past its
                # budget is a correctable turn error, never an action.
                raise BrainError("brain.sense_budget_exhausted",
                                 MAX_SENSES_PER_TURN)
            proposal = self._validate(self._parse_turn(response))
            assistant_result = brain_tools.assistant_action(self, turn, proposal)
            if assistant_result is not None:
                return assistant_result
        except BrainError as exc:
            if exc.code not in _RESPONSE_SHAPE_CODES:
                raise
            return self._reject_response(
                exc, response, kind="operator_brain.chat_rejected",
                source=turn.id, state_digest=state_digest, intent=intent,
                prompt_ref=prompt_ref,
                model=self.conversation_model or self.model,
                branch_id=branch_id, branch_origin_id=branch_origin_id)
        try:
            proposal = self._bind_sensed_mission(
                proposal, state, state_digest)
        except BrainError as exc:
            if exc.code != "brain.mission_target_stale":
                raise
            current_state, current_state_digest = self.sense()
            return self._stale_conversation_action(
                turn=turn, proposal=proposal, state_digest=state_digest,
                current_state=current_state,
                current_state_digest=current_state_digest, intent=intent,
                prompt_ref=prompt_ref, branch_id=branch_id,
                branch_origin_id=branch_origin_id)
        if proposal.get("mission_id"):
            mission = next((
                row for row in state.get("missions", [])
                if row.get("mission_id") == proposal["mission_id"]), None)
            proposal = self._require_supersession(self._apply_spec_readiness(proposal, mission), mission)
        proposal_digest = "sha256:" + _digest(proposal)
        if turn.payload.get("kind") == "operator_brain.owner_steer":
            with self._authority_lock:
                refusal = self._authority_refusal(turn_goal_id)
                if refusal is not None:
                    return {**refusal, "conversation_id": turn.id}
                self._activate_branch(
                    turn, proposal_digest=proposal_digest,
                    state_digest=state_digest)
        transport = self.service.transports.get(self.transport_name)
        if restricted and proposal["action"] not in {"report_only", "reconcile_planning"}:
            with self._authority_lock:
                refusal = self._authority_refusal(turn_goal_id)
                if refusal is not None:
                    return {**refusal, "conversation_id": turn.id}
                return brain_tools.defer_conversation(self, turn, intent,
                    state_digest, proposal_digest, prompt_ref,
                    _branch_fields(branch_id, branch_origin_id))
        if proposal["action"] != "report_only":
            self._validate_semantics(proposal)
            return brain_browser.dispatch_conversation(self, proposal,
                state_digest=state_digest, turn=turn,
                turn_goal_id=turn_goal_id, transport=transport,
                proposal_digest=proposal_digest, prompt_ref=prompt_ref,
                branch_id=branch_id, branch_origin_id=branch_origin_id)
        with self._authority_lock:
            refusal = self._authority_refusal(turn_goal_id)
            if refusal is not None:
                return {**refusal, "conversation_id": turn.id}
            reply = self._event("operator_brain.chat_reply", {
                "repo_root": self.repo_root, "action": "report_only",
                "status": "success", "request_disposition": "completed",
                "report": proposal["target"]["message"],
                "state_digest": state_digest,
                "standing_intent_id": intent.id if intent else None,
                "proposal_digest": proposal_digest,
                "prompt_ref": prompt_ref,
                **_branch_fields(branch_id, branch_origin_id),
            }, turn.id)
            return {"status": "reported", "action": "report_only",
                    "report": proposal["target"]["message"],
                    "event_id": reply.id, "conversation_id": turn.id}

    def _dispatch_conversation_proposal(
        self, proposal: dict, *, classification, trust: dict,
        state_digest: str, turn, turn_goal_id: str | None, transport,
        proposal_digest: str, prompt_ref: dict,
        branch_id: str | None, branch_origin_id: str | None,
    ) -> dict:
        """Linearize a conversational proposal with Goal/runtime revocation."""
        with self._authority_lock:
            refusal = self._authority_refusal(turn_goal_id)
            if refusal is not None:
                return {**refusal, "conversation_id": turn.id}
            effective_ask = trust["authorization_mode"] == "ask_first"
            decision_event = self._event("operator_brain.decision", {
                "repo_root": self.repo_root, "state_digest": state_digest,
                "action": proposal["action"], "target": proposal["target"],
                "rationale": proposal["rationale"], "ask_first": effective_ask,
                **_present(proposal, "message"),
                **trust, "transport": self.transport_name,
                "model": self.model or getattr(transport, "model", None),
                "effort": self.effort,
                "standing_intent_id": turn_goal_id,
                "message_mode": (
                    "steer"
                    if turn.payload.get("kind") == "operator_brain.owner_steer"
                    else "follow_up"
                    if turn.payload.get("kind") == "operator_brain.owner_follow_up"
                    else "message"
                ),
                "proposal_digest": proposal_digest,
                "prompt_ref": prompt_ref,
                **_branch_fields(branch_id, branch_origin_id),
            }, turn.id)
            if classification.band == brain_trust.BAND_DENIED:
                return self._denied(proposal, decision_event)
            if effective_ask:
                return self._escalate(proposal, decision_event)
            return self._execute(
                proposal, source=decision_event.id, trust_provenance=trust)

    def _authorization_answer(self, decision):
        answers = [n for _, n in self.graph.neighbors(
            decision.id, edge_type="answers", direction="in") if n.type == "Answer"]
        return max(answers, key=lambda node: node.id, default=None)

    @staticmethod
    def _stored_trust(payload: dict) -> dict | None:
        keys = (
            "trust_contract_version", "action_class", "trust_band",
            "repository_identity", "eligibility", "trust_snapshot",
            "authorization_mode", "ask_first",
        )
        return ({key: payload[key] for key in keys}
                if all(key in payload for key in keys) else None)

    def _twin_authorization(self, goal_id, fingerprint, state_digest):
        """Resume the earlier card for this same proposal, if one still stands."""
        twin = brain_tools.twin_authorization(self, self._decisions_bound_to_goal(
            goal_id, kinds=("operator_brain.authorization",)), fingerprint, state_digest)
        return self._resume_authorization(twin) if twin is not None else None

    def _denied(self, proposal: dict, decision_event, *, mission_id=None) -> dict:
        """Record that the owner must decide, so a refusal is never silent.

        A denied approval used to leave only the decision event: the Build
        waited on its owner card with nothing saying the Brain would not act
        (browser-proof Build 01M654WQJY, 2026-10-30).
        """
        paths = (decision_event.payload.get("eligibility") or {}).get("enforcement_paths") or []
        report = ("Enforcement-core edits are outside Brain authority"
                  + (f" ({', '.join(paths)})" if paths else "")
                  + ". The owner must decide this action.")
        event = self._event("operator_brain.action", {
            "repo_root": self.repo_root, "action": proposal["action"],
            "target": proposal["target"], "status": "denied", "report": report,
            "standing_intent_id": decision_event.payload.get("standing_intent_id"),
            **{key: decision_event.payload[key] for key in (
                "trust_contract_version", "action_class", "trust_band",
                "repository_identity", "eligibility", "trust_snapshot",
                "authorization_mode",
            ) if key in decision_event.payload},
        }, decision_event.id)
        return {"status": "denied", "action": proposal["action"],
                "event_id": event.id, "report": report,
                **({"mission_id": mission_id} if mission_id else {})}

    def _moved_mission_version(self, proposal: dict) -> str | None:
        """The Build's current version when it moved since the turn sensed it.

        A turn can take minutes; a Build approved meanwhile would get a card
        that holds every Brain approval until a later pass withdraws it
        (PX06/PX07 cards, 2026-10-30). An observation failure changes nothing.
        """
        mission_id, observed = proposal.get("mission_id"), proposal.get("mission_version")
        if not isinstance(mission_id, str) or not isinstance(observed, str):
            return None
        try:
            current = self.service.operator_mission_version(mission_id)
        except Exception:
            return None
        return current if current != observed else None

    def _stale_card(self, proposal: dict, decision_event, current: str) -> dict:
        report = ("The Build changed while Brain was deciding, so Brain made no "
                  "card; the next pass sees its current state.")
        event = self._event("operator_brain.action_stale", {
            "repo_root": self.repo_root, "status": "stale",
            "code": "brain.mission_target_stale", "effect": False,
            "action": proposal["action"], "target": proposal["target"],
            "report": report,
            "standing_intent_id": decision_event.payload.get("standing_intent_id"),
            "proposed_mission_version": proposal["mission_version"],
            "current_mission_version": current,
        }, decision_event.id)
        return {"status": "stale", "action": proposal["action"],
                "code": "brain.mission_target_stale", "effect": False,
                "report": report, "event_id": event.id,
                "mission_id": proposal["mission_id"]}

    def _escalate(
        self, proposal: dict, decision_event, *,
        extra_decision_fields: dict | None = None,
    ) -> dict:
        with self._authority_lock:
            return self._escalate_locked(
                proposal, decision_event,
                extra_decision_fields=extra_decision_fields)

    def _escalate_locked(
        self, proposal: dict, decision_event, *,
        extra_decision_fields: dict | None = None,
    ) -> dict:
        refusal = self._authority_refusal(
            decision_event.payload.get("standing_intent_id"))
        if refusal is not None:
            return refusal
        fingerprint = _digest({
            "action": proposal["action"], "target": proposal["target"],
            "mission_id": proposal.get("mission_id"),
            "mission_version": proposal.get("mission_version"),
            "advance_after_approval": proposal.get("advance_after_approval"),
        })
        state_digest = str(decision_event.payload.get("state_digest") or "")
        goal_id = decision_event.payload.get("standing_intent_id")
        moved = self._moved_mission_version(proposal)
        if moved is not None:
            return self._stale_card(proposal, decision_event, moved)
        twin = self._twin_authorization(goal_id, fingerprint, state_digest)
        if twin is not None:
            return twin
        pending = brain_delegation.pending_grant_card(
            self.graph, goal_id=goal_id,
            action_class=decision_event.payload.get("action_class"),
            repository_identity=self._repository_identity(),
            brain_epoch=BRAIN_EPOCH, actor=self.actor)
        if pending is not None:
            return brain_delegation.defer_on_grant_card(
                self, proposal, decision_event, pending)
        voice = proposal.get("message") or proposal["rationale"]
        decision = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator",
            "repo_root": self.repo_root,
            **_authorization_card(proposal, voice),
            "options": ["authorize", "reject"], "action": proposal["action"],
            "target": proposal["target"], "rationale": proposal["rationale"],
            **_present(proposal, "message"),
            "action_digest": fingerprint, "state_digest": state_digest,
            "decision_event_id": decision_event.id,
            "standing_intent_id": decision_event.payload.get(
                "standing_intent_id"),
            **{key: decision_event.payload[key] for key in (
                "trust_contract_version", "action_class", "trust_band",
                "repository_identity", "eligibility", "trust_snapshot",
                "authorization_mode", "ask_first",
            )},
            **_present(proposal, *_CARRIED_PROPOSAL_FIELDS),
            **_present(decision_event.payload, "branch_id",
                       "branch_origin_id", "proposal_digest"),
            **(extra_decision_fields or {}),
        }, {"creator": self.actor})
        self.graph.put_edge(decision.id, decision_event.id, "decides")
        self.service.notifier.notify(decision)
        outcome = self._event("operator_brain.waiting", {
            "repo_root": self.repo_root,
            "decision_id": decision.id, "authorization_id": decision.id,
            "report": "Waiting for human authorization.",
        }, decision_event.id)
        return {"status": "awaiting_human", "decision_id": decision.id,
                "event_id": outcome.id, "report": outcome.payload["report"],
                **({"mission_id": proposal["mission_id"]}
                   if proposal.get("mission_id") else {})}

    def _resume_authorization(self, decision) -> dict:
        with self._authority_lock:
            return self._resume_authorization_locked(decision)

    def _resume_authorization_locked(self, decision) -> dict:
        if (decision.type != "Decision"
                or decision.payload.get("kind")
                != "operator_brain.authorization"
                or decision.provenance.get("creator") != self.actor
                or decision.payload.get("brain_epoch") != BRAIN_EPOCH
                or decision.payload.get("agent_role") != "operator"
                or not self._same_repository(
                    decision.payload.get("repo_root"))):
            return {
                "status": "denied", "effect": False,
                "code": "brain.authorization_untrusted",
                "report": "This authorization is not a trusted Brain decision.",
            }
        refusal = self._authority_refusal(
            decision.payload.get("standing_intent_id"))
        if refusal is not None:
            return refusal
        answer = self._authorization_answer(decision)
        if answer is None or not brain_trust.owner_authorization(answer):
            return {"status": "awaiting_human", "decision_id": decision.id,
                    "report": "Waiting for human authorization."}
        prior_status = self.graph.authorization_status(
            decision.id, authorization_kind="operator_brain.authorization",
            action_kind="operator_brain.action", creator=self.actor)
        prior = prior_status["action"] if prior_status is not None else None
        if prior is not None:
            return {"status": "idle", "report": prior.payload.get("report"),
                    "event_id": prior.id}
        choice = answer.payload.get("choice")
        if choice != "authorize":
            legacy_proposal = {
                "action": decision.payload.get("action"),
                "target": decision.payload.get("target") or {},
                "rationale": decision.payload.get("rationale") or "Legacy proposal",
                "ask_first": True,
            }
            trust = self._stored_trust(decision.payload)
            if trust is None:
                _classification, trust = brain_tools.trust_from_source(self, legacy_proposal, decision.id)
            event = self._event("operator_brain.action", {
                "repo_root": self.repo_root,
                "authorization_id": decision.id,
                "action": decision.payload.get("action"),
                "target": decision.payload.get("target"), "status": "rejected",
                **trust,
                "report": "Human rejected the proposed action; nothing was changed.",
            }, decision.id)
            return {"status": "rejected", "event_id": event.id,
                    "report": event.payload["report"]}
        proposal = {key: decision.payload[key] for key in
                    ("action", "target", "rationale")}
        proposal["ask_first"] = True
        proposal.update(_present(decision.payload, *_CARRIED_PROPOSAL_FIELDS))
        trust = self._stored_trust(decision.payload)
        if trust is None:
            _classification, trust = brain_tools.trust_from_source(self, proposal, decision.id)
        return self._execute(
            proposal, source=decision.id, authorization_id=decision.id,
            trust_provenance=trust)

    def _open_ratification_decision(self, action_event) -> None:
        brain_delegation.open_action_ratification(self, action_event)

    # -- actions --------------------------------------------------------
    def _queue_gate_repair(self, target: dict) -> dict:
        """Revalidate and idempotently queue one Work item for one verdict."""
        from . import brain_gate
        diagnosis = self._require_current_gate_repair(target)
        verdict_digest = str(target["verdict_digest"])
        with self.graph.transaction():
            existing = self._gate_repair_idea(verdict_digest)
            if existing is not None:
                return {"id": existing.id, "payload": dict(existing.payload),
                        "duplicate": True}
            return self.service.queue_idea(
                brain_gate.repair_idea_text(diagnosis), self.repo_root,
                self.actor, tags=["brain-gate-repair"],
                import_digest=verdict_digest)

    def _execute(self, proposal: dict, *, source: str,
                 authorization_id: str | None = None,
                 trust_provenance: dict | None = None) -> dict:
        with self._authority_lock:
            return self._execute_locked(
                proposal, source=source, authorization_id=authorization_id,
                trust_provenance=trust_provenance)

    def _execute_locked(self, proposal: dict, *, source: str,
                        authorization_id: str | None = None,
                        trust_provenance: dict | None = None) -> dict:
        action, target = proposal["action"], proposal["target"]
        if self.role != "operator" and action != "report_only":
            raise BrainError("brain.assistant_action_forbidden", action)
        goal_id = self._source_goal_id(source)
        goal_binding = {"standing_intent_id": goal_id}
        refusal = self._authority_refusal(goal_id)
        if refusal is not None:
            return {**refusal, "action": action}
        if trust_provenance is None:
            _classification, trust_provenance = brain_tools.trust_from_source(self, proposal, source)
        trust_provenance, goal_delegation = brain_trust.effect_provenance(self, trust_provenance)
        binding = {
            key: proposal[key] for key in
            # spec_shape_rationale rides the mission binding onto every
            # recorded event: an approval over the advisory low-success
            # shape band must show why one mission was kept whole.
            ("mission_id", "mission_version", "world_digest",
             "spec_shape_rationale")
            if proposal.get(key)
        }
        if action in {"submit_idea", "queue_gate_repair"}:
            try:
                # Authorization is not a lease on scope. Re-check immediately
                # before a scope-expanding effect so a pending decision cannot
                # widen a now-bounded assignment.
                self._assert_proposal_scoped(proposal)
            except BrainError as exc:
                return self._record_action_failure(
                    proposal=proposal, error=exc, source=source,
                    goal_id=goal_id, authorization_id=authorization_id,
                    trust_provenance=trust_provenance, binding=binding)
        if (isinstance(goal_delegation, Mapping)
                and goal_delegation.get("goal_id") != goal_id):
            return self._record_action_failure(
                proposal=proposal,
                error=BrainError("brain.delegation.goal_changed"),
                source=source, goal_id=goal_id,
                authorization_id=authorization_id,
                trust_provenance=trust_provenance, binding=binding)
        stale_plan = brain_autopilot.effect_refusal(
            self, action, target, goal_delegation)
        if stale_plan is not None:
            return self._record_action_failure(
                proposal=proposal, error=stale_plan, source=source, goal_id=goal_id,
                authorization_id=authorization_id,
                trust_provenance=trust_provenance, binding=binding)
        from . import brain_landing
        if brain_landing.available(self, action):
            return brain_landing.execute(self, proposal, source=source, authorization_id=authorization_id,
                trust=trust_provenance, binding=binding, goal_id=goal_id)
        if action in {"approve", "gate_spec"} and (
                proposal.get("advance_after_approval")
                or isinstance(goal_delegation, Mapping)):
            latest = self.service.show(target["mission_id"])
            readiness = latest.get("spec_readiness")
            if not isinstance(readiness, dict) or readiness.get("ready") is not True:
                report = (
                    "Specification readiness changed before execution; no "
                    "approval or start action was performed.")
                payload = {
                    "repo_root": self.repo_root,
                    "action": action, "target": target,
                    "status": "non_effect", "outcome": "readiness_stale",
                    "report": report, "result": readiness,
                    **trust_provenance, **binding, **goal_binding,
                }
                if authorization_id:
                    payload["authorization_id"] = authorization_id
                event = self._event("operator_brain.action", payload, source)
                if binding:
                    self.graph.put_edge(
                        event.id, binding["mission_id"], "derived_from")
                feedback = self._model_action_feedback(
                        proposal=proposal, action_event=event, goal_id=goal_id,
                        error_code="brain.spec_readiness_stale",
                        outcome_detail=readiness)
                if feedback is not None:
                    return {**feedback,
                            "mission_id": binding["mission_id"],
                            "result": readiness}
                return {"status": "stale", "action": action,
                        "report": report, "event_id": event.id,
                        **({"mission_id": binding["mission_id"]}
                           if binding else {})}
        if brain_planning.requires_mission_claim(proposal, binding):
            refusal = self._authority_refusal(goal_id)
            if refusal is not None:
                return {**refusal, "action": action,
                        "mission_id": binding["mission_id"]}
            claim_args = {
                "mission_id": binding["mission_id"],
                "mission_version": binding["mission_version"],
                "world_digest": binding["world_digest"], "action": action,
                "actor": self.actor,
            }
            if isinstance(goal_delegation, Mapping):
                claim_args["goal_delegation"] = dict(goal_delegation)
            claim = self.service.claim_operator_brain_action(
                **claim_args)
            if claim.get("effect") is not True:
                status = str(claim.get("status") or "stale")
                report = (
                    "Mission action had no effect because this observed mission "
                    f"version is {status}.")
                payload = {
                    "repo_root": self.repo_root,
                    "action": action, "target": target, "status": "non_effect",
                    "outcome": status, "report": report, "result": claim,
                    **trust_provenance, **binding, **goal_binding,
                }
                if authorization_id:
                    payload["authorization_id"] = authorization_id
                event = self._event("operator_brain.action", payload, source)
                self.graph.put_edge(
                    event.id, binding["mission_id"], "derived_from")
                feedback = self._model_action_feedback(
                    proposal=proposal, action_event=event, goal_id=goal_id,
                    error_code=f"brain.mission_action_{status}",
                    outcome_detail=claim)
                if feedback is not None:
                    return {**feedback, "result": claim,
                            "mission_id": binding["mission_id"]}
                return {"status": status, "action": action, "result": claim,
                        "report": report, "event_id": event.id,
                        "mission_id": binding["mission_id"]}
        try:
            refusal = self._authority_refusal(goal_id)
            if refusal is not None:
                return {**refusal, "action": action,
                        **({"mission_id": binding["mission_id"]}
                           if binding else {})}
            if action == "submit_idea":
                result = brain_delegation.submit_idea(self, target, goal_delegation)
            elif action == "queue_gate_repair":
                result = self._queue_gate_repair(target)
            elif action == "plan_queued":
                result = brain_planning.plan(self, target)
            elif action == "retry_planning":
                result = brain_planning.retry(self, target, goal_delegation)
            elif action in {"approve", "gate_spec"}:
                mission = self.service.show(target["mission_id"])
                repository = mission["mission"]["repository"]
                approve_args = {
                    "mission_id": target["mission_id"],
                    "digest": mission["mission_digest"],
                    "base_commit": str(repository["base_commit"]),
                    "approver": self.actor,
                }
                if isinstance(goal_delegation, Mapping):
                    approve_args["goal_delegation"] = dict(goal_delegation)
                approval = self.service.approve(
                    **approve_args)
                if (proposal.get("advance_after_approval")
                        and approval.get("state") == "APPROVED"):
                    result = self._start_approved(target["mission_id"], approval)
                else:
                    result = approval
            elif action == "start_run":
                result = self.service.start_run(mission_id=target["mission_id"])
            elif action in _SERVICE_MISSION_CALLS:
                result = getattr(self.service, action)(target["mission_id"], **_mission_call_args(action, target))
            elif action == "reconcile_planning":
                result = brain_tools.reconcile_planning(self, target)
            elif action == "reply":
                result = brain_autopilot.reply_effect(
                    self, target, trust_provenance)
            else:
                result = brain_autopilot.plain_effect(self, action, target, trust_provenance)
            report = brain_landing.action_report(action, target, proposal, result)
            unratified = bool(
                trust_provenance.get("trust_band")
                == brain_trust.BAND_GRADUATING
                and trust_provenance.get("authorization_mode") == "do_and_report"
                and (trust_provenance.get("eligibility") or {}).get(
                    "eligible") is True)
            payload = {"repo_root": self.repo_root,
                       "action": action, "target": target, "status": "success",
                       "report": report, "result": result,
                       **({"outcome": "continuation_failed"}
                          if (isinstance(result, dict)
                              and isinstance(result.get("start"), dict)
                              and result["start"].get("status") == "failure")
                          else {}),
                       **({"ratification_status": "UNRATIFIED"}
                          if unratified else {}),
                       **trust_provenance, **binding, **goal_binding}
            if authorization_id:
                payload["authorization_id"] = authorization_id
            event = self._event("operator_brain.action", payload, source)
            if binding:
                self.graph.put_edge(
                    event.id, binding["mission_id"], "derived_from")
            brain_delegation.record_created_targets(self, action, result, source, event)
            self._open_ratification_decision(event)
            return {"status": "reported" if action == "report_only" else "acted",
                    "action": action, "result": result, "report": report,
                    "event_id": event.id,
                    **({"mission_id": binding["mission_id"]} if binding else {})}
        except Exception as exc:
            return self._record_action_failure(
                proposal=proposal, error=exc, source=source, goal_id=goal_id,
                authorization_id=authorization_id,
                trust_provenance=trust_provenance, binding=binding)

    def _source_goal_id(self, source_id: str) -> str | None:
        source = self.graph.get(source_id)
        if source is None:
            return None
        goal_id = source.payload.get("standing_intent_id")
        if isinstance(goal_id, str):
            return goal_id
        decision_event_id = source.payload.get("decision_event_id")
        decision_event = self.graph.get(decision_event_id) \
            if isinstance(decision_event_id, str) else None
        goal_id = decision_event.payload.get("standing_intent_id") \
            if decision_event is not None else None
        return goal_id if isinstance(goal_id, str) else None

    def _batch_result(self, results: list[dict], *, repair=None) -> dict:
        from .brain_progress import record_repair_judgment
        record_repair_judgment(self, repair, results)
        if not results:
            return {"status": "idle", "report": "No board action was needed.",
                    "results": []}
        if len(results) == 1:
            return {**results[0], "results": results}
        statuses = {str(result.get("status") or "") for result in results}
        if "awaiting_human" in statuses:
            status = "awaiting_human"
        elif "denied" in statuses:
            status = "denied"
        elif "failure" in statuses:
            status = "failure"
        elif statuses <= {"reported"}:
            status = "reported"
        elif statuses <= {"duplicate", "stale", "idle", "rejected"}:
            status = "idle"
        else:
            status = "acted"
        return {
            "status": status, "results": results,
            "report": f"Processed {len(results)} independent board actions.",
        }

    def _dispatch_recovery_diagnoses(
        self, state: dict, diagnoses: list[dict], state_digest: str, intent,
    ) -> list[dict]:
        """Dispatch only mechanical retries; semantic recovery stays model-led.

        ``diagnoses`` must be the just-materialized recovery diagnoses (each
        carrying the durable Event id bound to this exact command); ``state``
        supplies the sensed mission rows ``_bind_sensed_mission`` needs.
        Each proposal sets ``ask_first`` so it goes through the existing
        authorization Decision at every autonomy tier unless the owner's
        exact-scope goal grant covers this budgeted retry, and the
        Decision is tagged with the diagnosis identity -- including the
        materialized Event -- so ``brain_recovery.attempts_consumed`` and
        trust evaluation bind to that exact diagnosis rather than searching
        for the latest one recorded for this mission.
        """
        from .brain_recovery import automatic_proposal
        transport = self.service.transports.get(self.transport_name)
        results = []
        for entry in diagnoses:
            proposed = automatic_proposal(entry)
            mission_id = entry.get("mission_id")
            if not proposed or not mission_id:
                continue
            proposal = {**proposed, "ask_first": True}
            try:
                self._validate_semantics(proposal)
                if proposal["action"] in _MISSION_TARGET_ACTIONS:
                    proposal = self._bind_sensed_mission(
                        proposal, state, state_digest)
            except BrainError:
                # Evidence moved between sense() and dispatch (mission
                # vanished, target resolved differently); skip this tick
                # rather than act on a stale target. A fresh sense() next
                # tick re-diagnoses from current facts.
                continue
            results.append(self._dispatch_board_proposal(
                proposal, state_digest=state_digest, intent=intent,
                transport=transport,
                extra_decision_fields={
                    "recovery_mission_id": mission_id,
                    "recovery_disposition": entry.get("disposition"),
                    "recovery_failure_class": entry.get("failure_class"),
                    "recovery_diagnosis_digest": entry.get("digest"),
                    "recovery_diagnosis": {
                        key: value for key, value in entry.items()
                        if key != "event_id"},
                    "recovery_diagnosis_id": entry.get("event_id"),
                }))
        return results

    def _dispatch_gate_diagnosis(
        self, diagnosis: dict | None, state_digest: str, intent,
    ) -> list[dict]:
        """Create at most one authorization for one complete gate verdict.

        ``diagnosis`` must be the just-materialized gate diagnosis (or
        ``None``), carrying the durable Event id bound to this exact command.
        """
        proposed = diagnosis.get("proposed_action") if isinstance(
            diagnosis, Mapping) else None
        if not isinstance(proposed, Mapping):
            return []
        target = proposed.get("target") or {}
        verdict_digest = target.get("verdict_digest")
        if not isinstance(verdict_digest, str):
            return []
        if self._gate_repair_idea(verdict_digest) is not None:
            return []
        if self._gate_action_recorded(intent.id, target):
            return []
        proposal = {**dict(proposed), "ask_first": True}
        try:
            self._validate(proposal)
            self._validate_semantics(proposal)
        except BrainError:
            return []
        transport = self.service.transports.get(self.transport_name)
        return [self._dispatch_board_proposal(
            proposal, state_digest=state_digest, intent=intent,
            transport=transport,
            extra_decision_fields={"gate_diagnosis": dict(diagnosis)})]

    def _dispatch_board_proposal(
        self, proposal: dict, *, state_digest: str, intent, transport,
        extra_decision_fields: dict | None = None,
        prompt_ref: dict | None = None,
    ) -> dict:
        with self._authority_lock:
            return self._dispatch_board_proposal_locked(
                proposal, state_digest=state_digest, intent=intent,
                transport=transport,
                extra_decision_fields=extra_decision_fields,
                prompt_ref=prompt_ref)

    def _dispatch_board_proposal_locked(
        self, proposal: dict, *, state_digest: str, intent, transport,
        extra_decision_fields: dict | None = None,
        prompt_ref: dict | None = None,
    ) -> dict:
        if self.role != "operator":
            raise BrainError("brain.assistant_action_forbidden",
                             proposal.get("action"))
        refusal = self._authority_refusal(intent.id if intent else None)
        if refusal is not None:
            return {**refusal, "action": proposal.get("action")}
        duplicate = brain_browser.early_board_result(self, proposal, intent=intent,
            state_digest=state_digest, prompt_ref=prompt_ref)
        if duplicate is not None:
            return duplicate
        classification, trust = self._trust_provenance(
            proposal, extra=extra_decision_fields, observed_world_digest=state_digest)
        effective_ask = trust["authorization_mode"] == "ask_first"
        binding = {
            key: proposal[key] for key in
            ("mission_id", "mission_version", "world_digest")
            if proposal.get(key)
        }
        refusal = self._authority_refusal(intent.id if intent else None)
        if refusal is not None:
            return {**refusal, "action": proposal.get("action")}
        decision_event = self._event("operator_brain.decision", {
            "repo_root": self.repo_root,
            "state_digest": state_digest, "action": proposal["action"],
            "target": proposal["target"], "rationale": proposal["rationale"],
            **_present(proposal, "message"),
            **trust,
            "transport": self.transport_name,
            "model": self.model or getattr(transport, "model", None),
            "effort": self.effort, "standing_intent_id": intent.id,
            **({"turn_episode_id": proposal["turn_episode_id"]}
               if proposal.get("turn_episode_id") else {}),
            **({"prompt_ref": prompt_ref} if prompt_ref else {}),
            **binding,
        }, intent.id)
        if classification.band == brain_trust.BAND_DENIED:
            return self._denied(proposal, decision_event,
                                mission_id=binding.get("mission_id") if binding else None)
        if effective_ask:
            return self._escalate(
                proposal, decision_event,
                extra_decision_fields=extra_decision_fields)
        return self._execute(
            proposal, source=decision_event.id, trust_provenance=trust)

    @budgeted('job')
    def step(self) -> dict:
        with _phase(self, 'step.preparation'):
            budget_stop = brain_delegation.derived_budget_stop(self)
            if budget_stop is not None:
                return budget_stop
            if self.role == "operator":
                with self._authority_lock:
                    intent = self._intent_node()
                    if intent is None:
                        return {"status": "idle", "report": "No standing intent."}
                    lifecycle = self._goal_lifecycle(intent.id)["status"]
                    if lifecycle != "active":
                        return {
                            "status": "idle",
                            "report": (
                                f"Standing goal is {lifecycle}; Operator is inert."),
                            "goal_status": lifecycle,
                        }
                    if not self._generation_active():
                        return self._authority_refusal(intent.id) or {
                            "status": "retired", "effect": False,
                        }
                    brain_trust.reconcile_auto_ratifications(self.graph)
                    self._resolve_active_transport()
            acted = brain_delegation.withdraw_superseded_cards(self)
            if acted:
                return self._batch_result(acted)
            pending = self._pending_authorizations()
            settled = brain_tools.settle_answered_authorizations(self, pending)
            if settled is not None:
                return settled
            conversation = self._pending_conversation()
            if conversation is not None:
                # Chat stays alive even while an authorization is pending;
                # only operational proposals are held (restricted mode).
                return self._answer_conversation(
                    conversation, restricted=bool(pending))
            if self.role == "assistant":
                return {"status": "idle",
                        "report": "No interactive question is waiting."}
            intent = self._active_intent_node()
            replayed = brain_delegation.replay_deferred_proposals(self, intent)
            if replayed:
                return self._batch_result(replayed)
        state, state_digest = self.sense()
        # Command phase: materialize every applicable gate/recovery
        # diagnosis Event for this tick before any of it is dispatched,
        # authorized, or takes effect. Re-checked under the authority lock
        # (rather than trusting the check at the top of step()) because
        # sense() -- unlike the lock -- is not held across; generation
        # retirement or a goal move between the top of step() and here must
        # still block every write, not just dispatch.
        with self._authority_lock:
            refusal = self._authority_refusal(intent.id if intent else None)
            if refusal is not None:
                return refusal
            recovery_diagnoses = self._materialize_recovery_diagnoses(
                state.get("recovery_diagnoses", []))
            gate_diagnosis = self._materialize_gate_diagnosis(
                state.get("gate_diagnosis"), intent)
        recovery_results = self._dispatch_recovery_diagnoses(
            state, recovery_diagnoses, state_digest, intent)
        if recovery_results and not brain_tools.other_work_after_denial(state, recovery_results, recovery_diagnoses):
            return self._batch_result(recovery_results)
        gate_results = self._dispatch_gate_diagnosis(
            gate_diagnosis, state_digest, intent)
        if gate_results:
            return self._batch_result(gate_results)
        if pending and _pending_covers_attention(state, pending):
            return self._batch_result([
                self._resume_authorization(decision) for decision in pending])
        transport = self.service.transports.get(self.transport_name)
        if transport is None:
            raise BrainError("brain.transport_unavailable", self.transport_name)
        turn_model = self.monitor_model or self.model
        episode_id = self._turn_episode_id(
            intent_id=intent.id, state_digest=state_digest,
            model=turn_model)
        turn_feedback, terminal_feedback = self._turn_feedback_state(episode_id)
        if terminal_feedback is not None:
            return terminal_feedback
        doctrine_text = _BRAIN_DOCTRINE_TEXT
        prompt = self._prompt(
            state, state_digest, intent, doctrine_text=doctrine_text,
            turn_feedback=turn_feedback)
        prompt_ref = _assembled_brain_ref(prompt, doctrine_text)
        try:
            with _phase(self, 'step.investigation'):
                turn, refusal = brain_tools.run_background(self,
                    prompt=prompt, model=turn_model, intent=intent,
                    state_digest=state_digest, schema=BATCH_SCHEMA, state=state)
        except Exception as exc:
            return self._record_turn_feedback(
                exc, None, disposition="retryable",
                state_digest=state_digest, intent=intent,
                prompt_ref=prompt_ref, model=turn_model,
                episode_id=episode_id)
        if refusal is not None:
            return refusal
        with self._authority_lock:
            refusal = self._authority_refusal(intent.id if intent else None)
        if refusal is not None:
            return refusal
        try:
            batch = self._validate_batch(
                self._parse_turn(turn), state, state_digest)
        except BrainError as exc:
            return self._record_turn_feedback(
                exc, turn, disposition="correctable",
                state_digest=state_digest, intent=intent,
                prompt_ref=prompt_ref, model=turn_model,
                episode_id=episode_id)
        if self.role == "operator":
            # A validated turn on this transport is a durable health signal:
            # it resets the non-reasoning-failure streak, clearing any
            # degraded overlay and letting a later failure re-accumulate
            # from zero rather than compounding a stale count.
            brain_transport_health.record_transport_turn_outcome(
                self.graph, self.transport_name, repo_root=self.repo_root,
                passed=True)
        proposals = [*batch["mission_actions"], *batch["actions"]]
        if not proposals and turn_feedback is not None:
            self._event("operator_brain.turn_resolved", {
                "repo_root": self.repo_root,
                "status": "idle",
                "report": "Brain corrected the rejected turn; no action was needed.",
                "turn_episode_id": episode_id,
                "state_digest": state_digest,
                "standing_intent_id": intent.id,
                "effect": False,
            }, turn_feedback.get("feedback_event_id"))
        results = []
        for proposal in proposals:
            proposal = {**proposal, "turn_episode_id": episode_id}
            try:
                results.append(self._dispatch_board_proposal(
                    proposal, state_digest=state_digest,
                    intent=intent, transport=transport,
                    prompt_ref=prompt_ref))
            except Exception as exc:
                try:
                    _classification, trust = self._trust_provenance(proposal, observed_world_digest=state_digest)
                except Exception:
                    required = policy_mod.get_int(
                        "brain.trust.required_ratifications")
                    trust = {
                        "trust_contract_version": brain_trust.CONTRACT_VERSION,
                        "action_class": brain_trust.CLASS_UNKNOWN,
                        "trust_band": brain_trust.BAND_UNKNOWN,
                        "repository_identity": self.repo_root,
                        "eligibility": {"eligible": False,
                                        "reason": "trust_evidence_unavailable"},
                        "trust_snapshot": {
                            "required_ratifications": required,
                            "consecutive_ratifications": 0,
                            "ratification_progress": f"0/{required} ratifications",
                            "graduated": False, "ratification_ids": [],
                            "last_reversal_id": None,
                        },
                        "authorization_mode": "ask_first", "ask_first": True,
                    }
                payload = {
                    "repo_root": self.repo_root,
                    "action": proposal.get("action"),
                    "target": proposal.get("target"), "status": "failure",
                    "error": str(exc),
                    "report": f"{proposal.get('action')} failed: {exc}",
                    "prompt_ref": prompt_ref, **trust,
                    "turn_episode_id": episode_id,
                    **({key: proposal[key] for key in
                        ("mission_id", "mission_version", "world_digest")
                        if proposal.get(key)}),
                }
                with self._authority_lock:
                    refusal = self._authority_refusal(intent.id)
                    if refusal is not None:
                        results.append({**refusal,
                                        "action": proposal.get("action")})
                        continue
                    event = self._event(
                        "operator_brain.action", payload, intent.id)
                    if proposal.get("mission_id"):
                        self.graph.put_edge(
                            event.id, proposal["mission_id"], "derived_from")
                    results.append({
                        "status": "failure", "action": proposal.get("action"),
                        "error": str(exc), "report": payload["report"],
                        "event_id": event.id,
                        **({"mission_id": proposal["mission_id"]}
                           if proposal.get("mission_id") else {}),
                    })
        return self._batch_result(results, repair=state.get("repair_observation"))

    @budgeted('job')
    def run_progress_turn(
        self, *, observed_progress: str | None = None,
    ) -> dict:
        """Run one turn and durably decide whether semantic work continues.

        A turn count is not a completion condition.  The resident driver
        yields after every model turn and schedules another only when Agent OS
        authority changed or the model received safe corrective feedback.
        """
        if getattr(self, "role", "operator") == "assistant":
            return {**self.step(), "turns": 1}
        with _phase(self, 'turn.derived_budget'):
            budget_stop = brain_delegation.derived_budget_stop(self)
        if budget_stop is not None:
            return {**budget_stop, "turns": 1}
        with _phase(self, 'turn.acceptance_enqueue'):
            goal_acceptance.enqueue(self)
        if observed_progress is None:
            before_state, _ = self.sense()
            observed_progress = self.progress_digest(before_state)

        with _phase(self, 'turn.step'):
            result = self.step()
        authorization_settled = result.pop('_authorization_settled', False)
        stale_authorization_closed = False
        if result.get("status") == "awaiting_human":
            intent = self._active_intent_node()
            stale_authorization_closed = bool(
                intent is not None
                and self._withdraw_stale_mission_authorizations(intent.id))

        with _phase(self, 'turn.post_sense'):
            after_state, _ = self.sense()
        with _phase(self, 'turn.post_progress'):
            after_progress = self.progress_digest(after_state)
        correctable = _has_correctable_result(result)
        retryable = result.get("status") == "retryable"
        changed = after_progress != observed_progress
        pending, reason = brain_tools.continuation_plan(result,
            changed=changed, correctable=correctable, retryable=retryable,
            authorization_settled=authorization_settled,
            stale_authorization_closed=stale_authorization_closed,
            pending_instruction=(result.get("status") != "retired"
                and self._pending_conversation() is not None))
        with _phase(self, 'turn.continuation'):
            self._record_continuation(
                before=observed_progress, after=after_progress,
                pending=pending, reason=reason, result=result)
        return {
            **result,
            "turns": 1,
            "progress": {
                "before": observed_progress,
                "after": after_progress,
                "changed": changed,
                "continuation": "pending" if pending else "settled",
                "reason": reason,
            },
            # Retryable provider turns wait for the configured driver cadence.
            # Other semantic progress can continue immediately after yielding.
            **({"_continue": True} if pending and not retryable else {}),
        }


def _authorization_receipt(decision, answer, action_event) -> dict | None:
    if answer is None:
        return None
    choice = str(answer.payload.get("choice") or "")
    event_status = str(
        action_event.payload.get("status") if action_event else "")
    if choice == "withdrawn":
        status = "withdrawn"
    elif choice != "authorize":
        status = "declined"
    else:
        status = {
            "success": "succeeded",
            "failure": "failed",
            "non_effect": "stale",
            "rejected": "declined",
        }.get(event_status, "accepted")
        if (action_event is not None
                and action_event.payload.get("outcome")
                == "continuation_failed"):
            status = "partial"
    actor = str(
        answer.provenance.get("creator")
        or answer.payload.get("approver")
        or "unknown")
    receipt = {
        "status": status,
        "decision_id": decision.id,
        "answer_id": answer.id,
        "choice": choice,
        "actor": actor,
        "actor_source": "answer.provenance.creator",
        "recorded_at": answer.created_at,
        "action": decision.payload.get("action"),
        **_present(decision.payload, "action_digest", "proposal_digest"),
        **({key: decision.payload.get(key) for key in (
            "mission_id", "mission_version", "world_digest")
           if decision.payload.get(key) is not None}),
    }
    if action_event is not None:
        result = action_event.payload.get("result")
        resulting_state = None
        if isinstance(result, dict):
            resulting_state = result.get("state")
            if resulting_state is None and isinstance(result.get("start"), dict):
                resulting_state = result["start"].get("state")
        receipt.update({
            "result_event_id": action_event.id,
            "completed_at": action_event.created_at,
            "effect": event_status == "success",
            **_present(action_event.payload, "outcome"),
            **({"resulting_state": resulting_state}
               if resulting_state is not None else {}),
        })
    return receipt


def _intent_memories(graph):
    from .storage.brain_thread_reads import related_nodes
    memories = list(iter_select(graph, 'Memory', tags=('standing-intent',)))
    return memories, related_nodes(graph, memories, 'supersedes')


def _intent_entries(graph, in_scope, included) -> list[dict]:
    """Standing-intent Memory nodes as owner thread entries."""
    entries: list[dict] = []
    from .storage.read_batch import remember
    memories, superseded = remember(graph, ("standing_intent_memories",), lambda: _intent_memories(graph))
    stale = set()
    for node in memories:
        for old in superseded[node.id]:
            stale.add(old.id)
    for node in memories:
        payload = node.payload
        if "standing-intent" not in (payload.get("tags") or []):
            continue
        if not in_scope((payload.get("scope") or {}).get("repo_root")):
            continue
        if not included(payload, memory=True):
            continue
        entries.append(_structured_thread_entry({
            "id": node.id, "role": "owner", "kind": "intent",
            "agent_role": "operator",
            "brain_epoch": (
                BRAIN_EPOCH
                if f"brain-epoch-{BRAIN_EPOCH}" in (payload.get("tags") or [])
                else None),
            "text": str(payload.get("statement", "")),
            "created_at": node.created_at,
            "superseded": node.id in stale,
        }, payload))
    return entries


def _owner_event_entry(node, payload, short_kind, *, started_conversations,
                       finished_conversations, activation_by_branch,
                       active_branch_id) -> dict | None:
    """One owner-authored event (chat, follow-up, steer) as a thread entry."""
    if short_kind == "owner_chat":
        return _structured_thread_entry({
            "id": node.id, "role": "owner", "kind": "chat",
            "agent_role": payload.get("agent_role"),
            "brain_epoch": payload.get("brain_epoch"),
            "text": str(payload.get("message", "")),
            "created_at": node.created_at,
            "processing": (
                node.id in started_conversations
                and node.id not in finished_conversations),
            **_present(payload, "branch_id"),
        }, payload)
    if short_kind == "owner_follow_up":
        return _structured_thread_entry({
            "id": node.id, "role": "owner", "kind": "follow_up",
            "agent_role": payload.get("agent_role"),
            "brain_epoch": payload.get("brain_epoch"),
            "text": str(payload.get("message", "")),
            "created_at": node.created_at,
            "queued": node.id not in started_conversations,
            "queue_state": payload.get("queue_state"),
            **_present(payload, "branch_id"),
        }, payload)
    if short_kind == "owner_steer":
        activation = activation_by_branch.get(node.id)
        return _structured_thread_entry({
            "id": node.id, "role": "owner", "kind": "steer",
            "agent_role": payload.get("agent_role"),
            "brain_epoch": payload.get("brain_epoch"),
            "text": str(payload.get("message", "")),
            "created_at": node.created_at,
            "queued": node.id not in started_conversations,
            "queue_state": payload.get("queue_state"),
            "branch_id": node.id,
            "branch_origin_id": payload.get("branch_origin_id"),
            "active_branch": node.id == active_branch_id,
            **({"proposal_digest": activation.payload.get("proposal_digest"),
                "state_digest": activation.payload.get("state_digest")}
               if activation else {}),
        }, payload)
    return None


def _brain_event_entry(graph, node, payload, short_kind, *, related=None) -> dict:
    """One Brain-authored event (decision, action, ...) as a thread entry."""
    entry = {"id": node.id, "role": "brain",
             "agent_role": payload.get("agent_role"),
             "brain_epoch": payload.get("brain_epoch"),
             "kind": short_kind, "created_at": node.created_at}
    sources = [
        source for source in (related if related is not None else [
            source for _, source in graph.neighbors(node.id, edge_type="derived_from", direction="out")])
        if str(source.payload.get("kind") or "").startswith(
            "operator_brain.owner_")
    ]
    if sources:
        entry["in_reply_to"] = max(sources, key=lambda source: source.id).id
    if payload.get("branch_id"):
        entry["branch_id"] = payload.get("branch_id")
    if payload.get("branch_origin_id"):
        entry["branch_origin_id"] = payload.get("branch_origin_id")
    if payload.get("proposal_digest"):
        entry["proposal_digest"] = payload.get("proposal_digest")
    if entry["kind"] == "decision":
        entry["text"] = str(payload.get("rationale", ""))
        entry["action"] = payload.get("action")
        entry["target"] = payload.get("target")
        entry["ask_first"] = bool(payload.get("ask_first"))
        entry["model"] = payload.get("model")
    else:
        entry["text"] = brain_tools.activity_report(payload)
        entry["action"] = payload.get("action")
        entry["status"] = payload.get("status")
        if payload.get("authorization_id"):
            entry["authorization_id"] = payload.get("authorization_id")
        if payload.get("code"):
            entry["code"] = payload.get("code")
        if payload.get("response_head") is not None:
            entry["response_head"] = payload.get("response_head")
            entry["response_head_truncated"] = bool(
                payload.get("response_head_truncated"))
    return _structured_thread_entry(entry, payload)


def _authorization_decisions(graph):
    """Every authorization Decision and its answers; callers filter by scope."""
    from .storage.brain_thread_reads import related_nodes
    nodes = list(iter_select(graph, 'Decision', payload={'kind': 'operator_brain.authorization'}))
    return nodes, related_nodes(graph, nodes, 'answers', direction='in')


def _authorization_entries(graph, events, in_scope, included) -> list[dict]:
    """Authorization Decisions with their answers and action receipts."""
    action_by_authorization = {}
    for event in events:
        if event.payload.get("kind") != "operator_brain.action":
            continue
        authorization_id = event.payload.get("authorization_id")
        if authorization_id and (
                authorization_id not in action_by_authorization
                or event.id > action_by_authorization[authorization_id].id):
            action_by_authorization[authorization_id] = event
    entries: list[dict] = []
    # Both backends filter before scanning; unrelated Decision bodies stay out.
    from .storage.read_batch import remember
    nodes, answer_nodes = remember(graph, ("authorization_decisions",), lambda: _authorization_decisions(graph))
    nodes = [node for node in nodes if in_scope(node.payload.get('repo_root'), allow_legacy=True)
             and included(node.payload)]
    for node in nodes:
        answers = sorted(
            [n for n in answer_nodes[node.id] if n.type == "Answer"],
            key=lambda answer: answer.id,
        )
        answer = answers[-1] if answers else None
        receipt = _authorization_receipt(
            node, answer, action_by_authorization.get(node.id))
        entries.append(_structured_thread_entry({
            "id": node.id, "role": "brain", "kind": "authorization",
            "agent_role": node.payload.get("agent_role"),
            "brain_epoch": node.payload.get("brain_epoch"),
            "text": str(node.payload.get("question", "")),
            "created_at": node.created_at,
            "action": node.payload.get("action"),
            "answered": bool(answers),
            "choice": (answer.payload.get("choice") if answer else None),
            **({"receipt": receipt} if receipt is not None else {}),
            **_present(node.payload, "branch_id", "branch_origin_id",
                       "proposal_digest", "standing_intent_id"),
        }, node.payload))
    return entries


def thread_view(
    graph, repo_root: str, *, limit: int | None = 200,
    same_repository: Callable[[object, object], bool] | None = None,
    brain_epoch: int | None = None, agent_role: str | None = None,
    previous_only: bool = False,
) -> list[dict]:
    """Project one role-bound Brain thread or the read-only historical tail.

    Purely a read-side projection. Node ids are ULIDs, so id order is creation
    order.
    """
    repo_root = str(Path(repo_root).resolve())

    from .storage.brain_thread_reads import repository_filter
    in_scope = repository_filter(repo_root, same_repository)

    def included(payload: dict, *, memory: bool = False) -> bool:
        epoch = payload.get("brain_epoch")
        if memory:
            tags = payload.get("tags") or []
            epoch = BRAIN_EPOCH if f"brain-epoch-{BRAIN_EPOCH}" in tags else None
        if previous_only:
            return epoch != BRAIN_EPOCH
        if brain_epoch is not None and epoch != brain_epoch:
            return False
        role = "operator" if memory else payload.get("agent_role")
        return agent_role is None or role == agent_role

    entries: list[dict] = _intent_entries(graph, in_scope, included)
    current_role_view = (
        not previous_only and brain_epoch is not None
        and agent_role is not None)
    event_scan = graph.iter_events_with_kind_prefix(
        kind_prefix="operator_brain.",
        payload_equals=(
            {"brain_epoch": brain_epoch, "agent_role": agent_role}
            if current_role_view else None))
    events = list(islice(event_scan, max(400, limit * 10))) if current_role_view and limit is not None else list(event_scan)
    from .storage.brain_thread_reads import thread_sources
    related = thread_sources(graph, events, in_scope, included)
    activations = [
        event for event in events
        if event.payload.get("kind") == "operator_brain.branch_activated"
        and in_scope(event.payload.get("repo_root"))
        and included(event.payload)
    ]
    activation_by_branch = {
        str(event.payload.get("branch_id")): event
        for event in activations if event.payload.get("branch_id")
    }
    active_branch_id = (
        str(max(activations, key=lambda event: event.id).payload.get("branch_id"))
        if activations else None
    )
    started_conversations = set()
    finished_conversations = set()
    for event in events:
        if not included(event.payload):
            continue
        kind = event.payload.get("kind")
        if kind not in {
                "operator_brain.chat_processing", "operator_brain.chat_reply",
                "operator_brain.chat_rejected", "operator_brain.decision",
                "operator_brain.action",
                "operator_brain.action_stale"}:
            continue
        for source in related[event.id]:
            if kind == "operator_brain.chat_processing":
                started_conversations.add(source.id)
            else:
                finished_conversations.add(source.id)
    for node in events:
        kind = str(node.payload.get("kind", ""))
        if not kind.startswith("operator_brain."):
            continue
        payload = node.payload
        if not in_scope(payload.get("repo_root"), allow_legacy=True):
            continue
        if not included(payload):
            continue
        short_kind = kind.removeprefix("operator_brain.")
        if short_kind in {"chat_processing", "branch_activated", "investigation_observation"}:
            continue
        owner_entry = _owner_event_entry(
            node, payload, short_kind,
            started_conversations=started_conversations,
            finished_conversations=finished_conversations,
            activation_by_branch=activation_by_branch,
            active_branch_id=active_branch_id)
        if owner_entry is not None:
            entries.append(owner_entry)
            continue
        entries.append(_brain_event_entry(graph, node, payload, short_kind, related=related[node.id]))
    entries.extend(_authorization_entries(graph, events, in_scope, included))
    entries.sort(key=lambda e: e["id"])
    by_id = {entry["id"]: entry for entry in entries}
    for entry in entries:
        origin_id = entry.get("branch_origin_id")
        origin = by_id.get(origin_id)
        if origin:
            entry["branch_origin_summary"] = str(
                origin.get("summary") or origin.get("text") or "Earlier turn")
    return entries if limit is None else entries[-limit:]


__all__ = [
    "ACTION_SCHEMA", "ASSISTANT_SCHEMA", "BATCH_SCHEMA", "BRAIN_EPOCH",
    "CONVERSATION_SCHEMA",
    "BrainError", "OperatorBrain",
    "RESPONSE_HEAD_MAX_CHARS", "thread_view",
]
