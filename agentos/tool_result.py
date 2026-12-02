"""Dual-channel tool-result contract: compact model-facing projection bound to
a rich operator/evidence payload.

Agent-facing tool transports (today: the MCP planning tools) receive a bounded
compact projection; operators and reviewers keep the full rich payload through
the unchanged HTTP endpoints. The compact result references the rich payload
by content digest, and ``verify_binding`` recomputes that digest the same way
``agentos/evidence.py`` does so tampering between projection and retrieval is
detected instead of silently accepted.

Contract rules:
- Nothing is cut silently: every capped list carries an explicit
  ``omitted_count`` and every capped text field carries a truncation marker.
- Free-text fields pass through ``flight_recorder.redact`` (the same secret
  shapes the flight recorder strips) before they reach the compact result.
- No second truth store: the compact projection is computed from the
  already-computed rich payload and holds no facts of its own.

Only the standard library is used.
"""

from __future__ import annotations

import math
from typing import Mapping

from .flight_recorder import redact
from .ids import content_digest

COMPACT_FORMAT = "agentos-tool-result"
COMPACT_FORMAT_VERSION = 1

MAX_RUNS = 8
MAX_OBSERVATIONS_PER_RUN = 5
MAX_BLOCKERS_PER_RUN = 5
MAX_TEXT_CHARS = 400

OBSERVATION_RECEIPT_SCHEMA_VERSION = "agentos-observation-receipt.v1"
OBSERVATION_SELECTION_STATES = frozenset({
    "current", "stale", "conflicting", "unavailable", "invalid",
})
OBSERVATION_TRANSPORT_STATUSES = frozenset({
    "succeeded", "failed", "unavailable",
})
OBSERVATION_SEMANTIC_STATUSES = frozenset({
    "authenticated", "not_authenticated", "authentication_unobservable",
})
_DIGEST_FIELDS = (
    "source_digest", "operation_digest", "candidate_digest",
    "containment_digest", "capability_digest",
)
_RECEIPT_FIELDS = (
    "schema_version", "source_digest", "source_available",
    "operation_digest", "candidate", "candidate_digest", "actor",
    "placement", "repository", "containment_digest", "capability_digest",
    "started_at", "ended_at", "exit_status", "transport_status",
    "semantic_status", "completeness", "freshness_rule",
    "evidence_reference",
)


def truncate_list(items, limit: int) -> dict:
    """Cap a list, always reporting what was omitted — never a silent cut."""
    items = list(items or [])
    if limit < 0:
        raise ValueError("limit must be >= 0")
    omitted = max(0, len(items) - limit)
    return {
        "items": items[:limit],
        "total": len(items),
        "omitted_count": omitted,
        "truncated": omitted > 0,
    }


def truncate_text(text, limit: int = MAX_TEXT_CHARS) -> str:
    """Cap free text with an explicit marker naming the omitted characters."""
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return text[:limit] + f"...[truncated: {omitted} characters omitted]"


def _safe_text(value) -> str:
    """Secret-sanitize, then bound, one free-text field."""
    if value is None:
        return ""
    return truncate_text(redact(str(value)))


def pack_digest_of(rich: Mapping) -> str:
    """Recompute the pack digest exactly as agentos.evidence.evidence_pack does:
    a content digest of the whole pack excluding the per-call generated_at.
    The stored pack_digest field itself is excluded too — evidence.py computes
    the digest before that key exists, so it never covers its own value."""
    return content_digest(
        {key: value for key, value in rich.items()
         if key not in ("generated_at", "pack_digest")})


def verify_binding(compact: Mapping, rich: Mapping) -> dict:
    """Check that the rich payload still matches what the compact result
    references. A tampered rich payload reports a mismatch, never silent
    acceptance."""
    referenced = compact.get("pack_digest")
    recomputed = pack_digest_of(rich)
    return {
        "matches": referenced == recomputed,
        "referenced_digest": referenced,
        "recomputed_digest": recomputed,
    }


# -- versioned observation receipts ---------------------------------------


def _is_digest(value) -> bool:
    if not isinstance(value, str) or not value.startswith("sha256:"):
        return False
    suffix = value[7:]
    return len(suffix) == 64 and all(c in "0123456789abcdef" for c in suffix)


def observation_receipt_digest(receipt: Mapping) -> str:
    """Digest the versioned receipt body, excluding compatibility projections.

    This follows ``verify_binding``'s convention: the stored digest never
    covers itself, while every contract field is selected explicitly so a
    bounded public projection may accompany a receipt without changing its
    identity.
    """
    return content_digest({key: receipt.get(key) for key in _RECEIPT_FIELDS})


def sanitized_evidence_reference(
    evidence, *, label: str = "observation evidence",
    limit: int = MAX_TEXT_CHARS,
) -> dict:
    """Reference evidence by digest without returning captured provider text."""
    safe_evidence = redact("" if evidence is None else str(evidence))
    safe_label = truncate_text(redact(str(label)), limit)
    omitted = max(0, len(safe_evidence) - limit)
    return {
        "kind": "sanitized_content_digest",
        "digest": content_digest(safe_evidence),
        "label": safe_label,
        "truncated": omitted > 0,
        "omitted_count": omitted,
        "truncation_marker": (
            f"...[truncated: {omitted} characters omitted]" if omitted else None
        ),
    }


def create_observation_receipt(
    *, source_digest: str, operation_digest: str, candidate: str,
    candidate_digest: str, actor: str, placement: str,
    repository_identity: str, base: str, observed_head: str,
    containment_digest: str, capability_digest: str,
    started_at: float, ended_at: float, exit_status: int | None,
    transport_status: str, semantic_status: str, complete: bool,
    truncated: bool, omitted_count: int, max_age_seconds: float,
    max_clock_skew_seconds: float, evidence_reference: Mapping,
    source_available: bool = True,
    require_repository_head_match: bool = True,
) -> dict:
    """Create one digest-bound observation receipt and validate its schema."""
    receipt = {
        "schema_version": OBSERVATION_RECEIPT_SCHEMA_VERSION,
        "source_digest": source_digest,
        "source_available": source_available,
        "operation_digest": operation_digest,
        "candidate": candidate,
        "candidate_digest": candidate_digest,
        "actor": actor,
        "placement": placement,
        "repository": {
            "identity": repository_identity,
            "base": base,
            "observed_head": observed_head,
        },
        "containment_digest": containment_digest,
        "capability_digest": capability_digest,
        "started_at": started_at,
        "ended_at": ended_at,
        "exit_status": exit_status,
        "transport_status": transport_status,
        "semantic_status": semantic_status,
        "completeness": {
            "complete": complete,
            "truncated": truncated,
            "omitted_count": omitted_count,
        },
        "freshness_rule": {
            "max_age_seconds": max_age_seconds,
            "max_clock_skew_seconds": max_clock_skew_seconds,
            "require_repository_head_match": require_repository_head_match,
        },
        "evidence_reference": dict(evidence_reference),
    }
    receipt["receipt_digest"] = observation_receipt_digest(receipt)
    validation = validate_observation_receipt(receipt)
    if not validation["valid"]:
        raise ValueError("invalid observation receipt: " + ", ".join(
            validation["errors"]))
    return receipt


def validate_observation_receipt(receipt: Mapping) -> dict:
    """Validate schema and digest binding without interpreting freshness."""
    errors = []
    if not isinstance(receipt, Mapping):
        return {"valid": False, "errors": ("receipt",)}
    if receipt.get("schema_version") != OBSERVATION_RECEIPT_SCHEMA_VERSION:
        errors.append("schema_version")
    for field in _DIGEST_FIELDS:
        if not _is_digest(receipt.get(field)):
            errors.append(field)
    for field in ("candidate", "actor", "placement"):
        value = receipt.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(field)
        elif redact(value) != value or truncate_text(value) != value:
            errors.append(field)
    if type(receipt.get("source_available")) is not bool:
        errors.append("source_available")

    repository = receipt.get("repository")
    if not isinstance(repository, Mapping):
        errors.append("repository")
    else:
        for field in ("identity", "base", "observed_head"):
            value = repository.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"repository.{field}")

    times = []
    for field in ("started_at", "ended_at"):
        value = receipt.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(field)
            continue
        number = float(value)
        if not math.isfinite(number) or number < 0:
            errors.append(field)
        times.append(number)
    if len(times) == 2 and times[1] < times[0]:
        errors.append("timing_order")

    exit_status = receipt.get("exit_status")
    if exit_status is not None and (
        isinstance(exit_status, bool) or not isinstance(exit_status, int)
    ):
        errors.append("exit_status")
    if receipt.get("transport_status") not in OBSERVATION_TRANSPORT_STATUSES:
        errors.append("transport_status")
    if receipt.get("semantic_status") not in OBSERVATION_SEMANTIC_STATUSES:
        errors.append("semantic_status")

    completeness = receipt.get("completeness")
    if not isinstance(completeness, Mapping):
        errors.append("completeness")
    else:
        if type(completeness.get("complete")) is not bool:
            errors.append("completeness.complete")
        if type(completeness.get("truncated")) is not bool:
            errors.append("completeness.truncated")
        omitted = completeness.get("omitted_count")
        if isinstance(omitted, bool) or not isinstance(omitted, int) or omitted < 0:
            errors.append("completeness.omitted_count")
        elif bool(completeness.get("truncated")) != (omitted > 0):
            errors.append("completeness.truncation")

    freshness = receipt.get("freshness_rule")
    if not isinstance(freshness, Mapping):
        errors.append("freshness_rule")
    else:
        for field in ("max_age_seconds", "max_clock_skew_seconds"):
            value = freshness.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"freshness_rule.{field}")
            elif not math.isfinite(float(value)) or float(value) < 0:
                errors.append(f"freshness_rule.{field}")
        if type(freshness.get("require_repository_head_match")) is not bool:
            errors.append("freshness_rule.require_repository_head_match")

    evidence = receipt.get("evidence_reference")
    if not isinstance(evidence, Mapping):
        errors.append("evidence_reference")
    else:
        if evidence.get("kind") != "sanitized_content_digest":
            errors.append("evidence_reference.kind")
        if not _is_digest(evidence.get("digest")):
            errors.append("evidence_reference.digest")
        label = evidence.get("label")
        if (not isinstance(label, str) or redact(label) != label
                or truncate_text(label) != label):
            errors.append("evidence_reference.label")
        omitted = evidence.get("omitted_count")
        if isinstance(omitted, bool) or not isinstance(omitted, int) or omitted < 0:
            errors.append("evidence_reference.omitted_count")
        truncated = evidence.get("truncated")
        if type(truncated) is not bool or (
            isinstance(omitted, int) and not isinstance(omitted, bool)
            and truncated != (omitted > 0)
        ):
            errors.append("evidence_reference.truncated")
        marker = evidence.get("truncation_marker")
        expected = (
            f"...[truncated: {omitted} characters omitted]"
            if isinstance(omitted, int) and omitted > 0 else None
        )
        if marker != expected:
            errors.append("evidence_reference.truncation_marker")

    referenced = receipt.get("receipt_digest")
    recomputed = observation_receipt_digest(receipt)
    if not _is_digest(referenced) or referenced != recomputed:
        errors.append("receipt_digest")
    return {
        "valid": not errors,
        "errors": tuple(errors),
        "referenced_digest": referenced,
        "recomputed_digest": recomputed,
    }


def verify_observation_binding(receipt: Mapping) -> dict:
    """Expose the receipt digest check in the same shape as verify_binding."""
    result = validate_observation_receipt(receipt)
    return {
        "matches": "receipt_digest" not in result["errors"],
        "referenced_digest": result.get("referenced_digest"),
        "recomputed_digest": result.get("recomputed_digest"),
    }


def _selected_candidate(candidate) -> tuple[str | None, str | None, str | None]:
    if isinstance(candidate, str):
        return candidate, None, None
    if not isinstance(candidate, Mapping):
        return None, None, None
    repository = candidate.get("repository") or {}
    return (
        candidate.get("candidate"), candidate.get("candidate_digest"),
        repository.get("observed_head") if isinstance(repository, Mapping)
        else None,
    )


def select_observation_receipts(
    observations, *, candidate, now: float,
) -> str:
    """Classify receipts for one candidate without timestamp tie-breaking."""
    rows = list(observations or [])
    if not rows:
        return "unavailable"
    selected_name, selected_digest, selected_head = _selected_candidate(candidate)
    if not selected_name or not math.isfinite(float(now)):
        return "invalid"

    current = []
    saw_stale = False
    saw_unavailable = False
    for row in rows:
        validation = validate_observation_receipt(row)
        if not validation["valid"]:
            return "invalid"
        if row["candidate"] != selected_name or (
            selected_digest is not None
            and row["candidate_digest"] != selected_digest
        ):
            return "invalid"
        if not row["source_available"] or row["transport_status"] == "unavailable":
            saw_unavailable = True
            continue
        completeness = row["completeness"]
        if (not completeness["complete"] or completeness["truncated"]
                or completeness["omitted_count"]):
            return "invalid"
        rule = row["freshness_rule"]
        age = float(now) - float(row["ended_at"])
        if (age > float(rule["max_age_seconds"])
                or age < -float(rule["max_clock_skew_seconds"])):
            saw_stale = True
            continue
        if (rule["require_repository_head_match"] and selected_head is not None
                and row["repository"]["observed_head"] != selected_head):
            saw_stale = True
            continue
        if row["transport_status"] != "succeeded":
            saw_unavailable = True
            continue
        current.append(row)

    if current:
        claims = {row["semantic_status"] for row in current}
        return "current" if len(claims) == 1 else "conflicting"
    if saw_stale:
        return "stale"
    if saw_unavailable:
        return "unavailable"
    return "invalid"


# Concise aliases for callers that treat the schema as the default receipt.
select_observations = select_observation_receipts
validate_observation = validate_observation_receipt


# -- evidence-pack compact projection --------------------------------------


def _observation_summary(observation: Mapping) -> dict:
    return {
        "argv": [str(part) for part in observation.get("argv") or []],
        "exit_code": observation.get("exit_code"),
    }


def _run_summary(run: Mapping) -> dict:
    payload = run.get("payload") or {}
    usage = run.get("usage") or {}
    observations = []
    for node in run.get("evidence") or []:
        evidence_payload = node.get("payload") or {}
        for observation in evidence_payload.get("observations") or []:
            if isinstance(observation, Mapping):
                observations.append(_observation_summary(observation))
    verdicts = []
    blockers = []
    for review in run.get("reviews") or []:
        review_payload = review.get("payload") or {}
        verdicts.append({
            "approve": bool(review_payload.get("approve")),
            "reviewer_engine": review_payload.get("reviewer_engine"),
            "shadow": review_payload.get("shadow") is True,
        })
        for blocker in review_payload.get("blockers") or []:
            blockers.append(_safe_text(blocker))
    return {
        "run_id": run.get("id"),
        "engine": payload.get("engine"),
        "usage": {
            "tokens": usage.get("tokens"),
            "cost_usd": usage.get("cost_usd"),
        },
        "observations": truncate_list(observations, MAX_OBSERVATIONS_PER_RUN),
        "verdicts": verdicts,
        "blockers": truncate_list(blockers, MAX_BLOCKERS_PER_RUN),
    }


def compact_evidence_pack(pack: Mapping) -> dict:
    """Build the bounded model-facing projection from the already-computed
    rich evidence pack. Pure reshape: every field is derived from ``pack``;
    nothing is recomputed against the graph and nothing is persisted."""
    mission = pack.get("mission") or {}
    mission_payload = mission.get("payload") or {}
    usage = pack.get("usage") or {}
    mission_id = mission.get("id")
    compact = {
        "format": COMPACT_FORMAT,
        "format_version": COMPACT_FORMAT_VERSION,
        "kind": "evidence_pack",
        "mission_id": mission_id,
        "canonical_state": mission.get("canonical_state") or mission.get("state"),
        "displayed_state": mission.get("displayed_state"),
        "pack_digest": pack.get("pack_digest"),
        "engine_mix": mission.get("engine_mix"),
        "goal": _safe_text(mission_payload.get("goal")) or None,
        "why": _safe_text(mission_payload.get("why")) or None,
        "usage": {
            "observed_tokens": usage.get("observed_tokens"),
            "observed_cost_usd": usage.get("observed_cost_usd"),
            "record_count": usage.get("record_count"),
        },
        "runs": truncate_list(
            [_run_summary(run) for run in pack.get("runs") or []], MAX_RUNS),
        # Where the identical rich pack lives; the HTTP endpoint is unchanged.
        "rich_endpoint": (
            f"/missions/{mission_id}/evidence-pack" if mission_id else None),
    }
    return compact
