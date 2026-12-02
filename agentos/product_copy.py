"""Deterministic copy projections shared by consumer-facing surfaces."""

from __future__ import annotations

import re
from types import MappingProxyType


FORBIDDEN_INTERNAL_WORDS = frozenset({
    "overseer", "envelope", "gate lane", "ratchet", "bundle", "graph node",
})


def _word(term, backend_concept, source_file, codes=(), aliases=(), *, related=()):
    """Freeze a word and its codes, retaining each code's actual source.

    A concept can cross module boundaries. The primary source describes the
    concept; related sources own additional codes, not additional meanings.
    Tuples and mapping proxies leave no mutable children or backing dicts.
    """
    return MappingProxyType({
        "term": term, "backend_concept": backend_concept,
        "source_file": source_file, "aliases": tuple(aliases),
        "machine_codes": MappingProxyType({
            source: tuple(values) for source, values in
            ((source_file, codes), *related) if values
        }),
    })


# Frozen PX02 vocabulary. Codes are grouped by their owning source file so
# tests can check the real contracts without importing them into this module.
# This registry does not change any surface's existing copy or behavior.
VOCABULARY = MappingProxyType({word["term"]: word for word in (
    _word("Work", "Idea record and its revision digest", "agentos/work_product.py",
          ("Idea", "revision_digest"), ("idea",), related=(
              ("agentos/work_cli.py", ("idea-",)),)),
    _word("Build", "Mission record", "agentos/build_product.py",
          aliases=("mission", "Build (mission)"), related=(
              ("agentos/graph.py", ("Mission",)),
              ("agentos/work_cli.py", ("mission_id", "build_id")))),
    _word("Plan (draft)", "Mission planning before approval", "agentos/mission_contract.py",
          ("DRAFT", "PLANNING"), related=(
              ("agentos/product_core.py", ("building",)),)),
    _word("Plan ready for approval", "Plan with an open approval Decision",
          "agentos/mission_contract.py", ("SPEC_READY",), related=(
              ("agentos/product_core.py", ("needs_you",)),)),
    _word("Approved", "Approval bound to the Mission digest and base commit",
          "agentos/mission_contract.py", ("APPROVED",)),
    _word("Building", "Build in progress", "agentos/product_core.py", ("building",),
          related=(("agentos/mission_contract.py",
                    ("RUNNING", "VERIFYING", "REVIEWING", "WAITING")),)),
    _word("Ready to review", "Draft pull request open without a merge",
          "agentos/outcome.py", ("draft_ready",), related=(
              ("agentos/mission_contract.py", ("DRAFT_READY",)),
              ("agentos/product_core.py", ("ready_to_review",)))),
    _word("Finished", "Merged change or recorded already-satisfied outcome",
          "agentos/outcome.py", ("merged", "already_satisfied"), related=(
              ("agentos/mission_contract.py", ("MERGED", "ALREADY_SATISFIED")),
              ("agentos/product_core.py", ("finished",)))),
    _word("Couldn’t finish", "Failed Build or Build requiring recovery",
          "agentos/mission_contract.py", ("FAILED", "RECOVERY_REQUIRED"),
          aliases=("Couldn't finish",), related=(
              ("agentos/product_core.py", ("couldnt_finish",)),)),
    _word("Stopped", "Cancelled or superseded Build", "agentos/outcome.py",
          ("stopped", "superseded"), related=(
              ("agentos/mission_contract.py", ("CANCELLED",)),
              ("agentos/product_core.py", ("stopped",)))),
    _word("Blocked (recomposition)", "Program change blocked during recomposition",
          "agentos/program_admission.py", related=(
              ("agentos/mission_contract.py", ("RECOMPOSE_BLOCKED",)),
              ("agentos/program_reducer.py", ("blocked",)))),
    _word("Role", "Packaged role preset", "agentos/role_presets.json",
          ("implementer", "docs-upkeep", "infosec", "compliance", "reviewer")),
    _word("Files it may change", "Mission write scope", "agentos/mission.py",
          ("writable_paths",), ("writable paths",), related=(
              ("agentos/build_product.py", ("scope_denied",)),
              ("agentos/invariants.py", ("writable_paths.violation",)))),
    _word("Approval fingerprint", "Mission and action digests bound by approval",
          "agentos/approval_binding.py",
          ("approval.digest_mismatch", "approval.expired", "approval.policy_moved",
           "approval.authority_revoked", "approval.governance_changed",
           "approval.binding_missing"), ("digest",), related=(
              ("agentos/work_product.py", ("revision_digest",)),)),
    _word("Decision", "Question answered by an Answer record", "agentos/graph.py",
          ("Decision", "Answer"), related=(
              ("agentos/approval_binding.py", ("decision.already_answered",)),
              ("agentos/product_copy.py", ("P1", "P2", "P3", "P4")))),
    _word("Receipt", "Recorded outcome and completion claims", "agentos/outcome.py",
          ("candidate", "pull_request", "merged", "deployed", "verified",
           "independently_reviewed", "owner_accepted", "confirmed", "failed",
           "not_recorded", "not_applicable"), related=(
              ("agentos/graph.py", ("Receipt",)),)),
    _word("Review", "Binding independent review", "agentos/review_evidence.py",
          ("checked", "uncertain", "unchecked"), ("independently-reviewed",),
          related=(("agentos/graph.py", ("Review",)),)),
    _word("Proof", "Evidence pack", "agentos/evidence.py",
          ("agentos-evidence-pack", "pack_digest"), related=(
              ("agentos/graph.py", ("Evidence",)),)),
    _word("Accept result", "Owner acceptance of an exact result without delivery",
          "agentos/result_acceptance.py", ("outcome.accepted", "owner_accepted")),
    _word("Retry Build", "Repeat the approved run", "agentos/build_product.py",
          ("retry_run",)),
    _word("Resume verification", "Repeat verification and review on a saved candidate",
          "agentos/build_product.py", ("retry_pipeline",),
          ("agentos work recover",)),
    _word("Retry delivery", "Repeat delivery of a saved candidate",
          "agentos/build_product.py", ("retry_delivery",)),
    _word("Restore a checkpoint", "Restore and explicitly activate saved state",
          "agentos/storage/recovery_restore.py", ("recover", "restore", "activate"),
          ("agentos recover restore",)),
    _word("Replace owner credentials", "Offline owner credential replacement",
          "agentos/governance_cli.py", ("auth", "recover"), ("agentos auth recover",)),
    _word("Blocked reason", "Recorded cause of blocked work", "agentos/build_product.py",
          ("external_effect_uncertain", "approval_stale", "scope_denied",
           "authentication_expired", "quota_exhausted", "service_offline",
           "verification_failed", "unknown")),
    _word("Who pays", "Payment route per phase slot", "agentos/payment_routes.py",
          ("provider_allowance", "api_charges", "unknown", "agentos_charges",
           "self_hosted", "infrastructure", "host_costs", "payment-routes.v1")),
    _word("Request replay", "Idempotency reservation for an API request",
          "agentos/idempotency.py", related=(("agentos/server.py",
              ("Idempotency-Key", "invalid_idempotency_key",
               "idempotency_key_conflict", "idempotency_incomplete")),)),
    _word("Page of results", "Cursor pagination", "agentos/work_product.py",
          ("pagination", "next_cursor", "work.cursor_invalid")),
)})


# Raw-state copy is a separate contract from the six-state product ladder.
# No rendered surface adopts it in this vocabulary-only change.
MISSION_STATE_COPY = MappingProxyType({
    "DRAFT": ("Plan (draft)", "The plan has not been written yet."),
    "PLANNING": ("Planning", "The planner is writing the plan."),
    "SPEC_READY": ("Plan ready for approval", "The plan is written and awaits approval."),
    "APPROVED": ("Approved", "The exact plan and base commit have been approved."),
    "RUNNING": ("Building", "The engine is working on the approved plan."),
    "VERIFYING": ("Verifying", "The required checks are running on the candidate."),
    "REVIEWING": ("Reviewing", "An independent reviewer is reading the candidate."),
    "WAITING": ("Waiting", "The Build is waiting for a recorded next step."),
    "DRAFT_READY": ("Ready to review", "The draft pull request is open and has not merged."),
    "MERGED": ("Finished", "The change has merged into the base branch."),
    "ALREADY_SATISFIED": ("Finished", "The outcome was already satisfied; no new change was made."),
    "FAILED": ("Couldn’t finish", "The Build failed before completing its requested outcome."),
    "RECOVERY_REQUIRED": ("Couldn’t finish", "The Build needs recovery before it can continue."),
    "CANCELLED": ("Stopped", "The Build was cancelled."),
    "RECOMPOSE_BLOCKED": ("Blocked (recomposition)", "The change could not be combined with the current base."),
})


def glossary_findings(text: str) -> list[str]:
    """Check the hand-written Product words section without I/O or imports.

    Entries use ``- **Term**: definition. Aliases: ... Machine codes: ...``.
    Aliases and codes are backtick-delimited; wrapped definitions are allowed.
    Legacy glossary sections remain outside this owner-copy contract.
    """
    section = re.search(r"^## Product words\s*\n(.*?)(?=^## |\Z)", text,
                        flags=re.MULTILINE | re.DOTALL)
    if section is None:
        return ["missing Product words section"]
    entries = re.findall(r"^- \*\*(.+?)\*\*:\s*(.*?)(?=^- \*\*|\Z)",
                         section[1], flags=re.MULTILINE | re.DOTALL)
    findings = []
    seen = set()
    for term, definition in entries:
        if term in seen:
            findings.append(f"duplicate product term: {term}")
        seen.add(term)
        for forbidden in sorted(FORBIDDEN_INTERNAL_WORDS):
            if re.search(r"\b" + re.escape(forbidden) + r"\b",
                         " ".join(f"{term} {definition}".split()), re.IGNORECASE):
                findings.append(f"forbidden internal word for {term}: {forbidden}")
        if term not in VOCABULARY:
            findings.append(f"unregistered product term: {term}")
            continue
        fields = re.search(r"Aliases:\s*(.*?)\s*Machine codes:\s*(.*)",
                           definition, flags=re.DOTALL)
        if fields is None:
            findings.append(f"missing aliases or machine codes field: {term}")
            continue
        entry = VOCABULARY[term]
        expected_codes = {code for codes in entry["machine_codes"].values() for code in codes}
        for field, expected, actual in (
            ("alias", set(entry["aliases"]), set(re.findall(r"`([^`]+)`", fields[1]))),
            ("machine code", expected_codes, set(re.findall(r"`([^`]+)`", fields[2]))),
        ):
            findings.extend(f"missing {field} for {term}: {value}" for value in sorted(expected - actual))
            findings.extend(f"unregistered {field} for {term}: {value}" for value in sorted(actual - expected))
    findings.extend(f"missing product term: {term}" for term in VOCABULARY if term not in seen)
    return findings


_ULID = re.compile(r"\b[0-9A-HJKMNP-TV-Z]{26}\b", re.IGNORECASE)
_QUOTED_RECORD = re.compile(
    r"^(?:mission|build|decision)\s+[\"“](.+?)[\"”](?:\s|$)",
    re.IGNORECASE,
)
_OPERATIONAL_PARENTHETICAL = re.compile(
    r"\s*\((?=[^)]*(?:kernel\s+idea|backlog\s+idea|supersed|"
    r"mission\s+[0-9A-HJKMNP-TV-Z]{26}|[0-9A-HJKMNP-TV-Z]{26}))[^)]*\)\s*$",
    re.IGNORECASE,
)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“])")


# Program copy is intentionally additive.  These labels translate reducer
# facts for owner surfaces without changing the existing Work, Build, or
# Library title projection above.
PROGRAM_CHILD_STATE_COPY = {
    "pending": ("Waiting", "Waiting for another part of the Program."),
    "ready": ("Ready", "Ready to begin."),
    "running": ("In progress", "Work is currently in progress."),
    "blocked": ("Blocked", "A known issue needs to be cleared."),
    "invalidated": ("Invalidated", "Earlier work no longer matches the Program."),
    "integrated": ("Combined", "The result is part of the combined candidate."),
    "verified": ("Verified", "The result has passed its recorded checks."),
    "settled": ("Settled", "The result and its follow-through are complete."),
}

PROGRAM_EVIDENCE_STATE_COPY = {
    "unknown": ("Unknown", "The required fact has not been recorded."),
    "unverified": ("Not yet verified", "No verified outcome is recorded yet."),
    "partially_verified": (
        "Partially verified", "Some proof is recorded, but the full bar is not met."),
    "verified": ("Verified", "The recorded proof meets the Program bar."),
    "stale": ("Stale", "The proof predates a change to the Program."),
    "invalidated": ("Invalidated", "A Program change invalidated earlier work."),
}

PROGRAM_FAILURE_COPY = {
    "missing_precondition_fact": "A required starting fact is unknown.",
    "stale_precondition_fact": "A required starting fact is stale.",
    "run_failed": "This part could not finish.",
    "missing_postcondition_fact": "A required outcome fact is unknown.",
    "stale_postcondition_fact": "A required outcome fact is stale.",
    "missing_final_proof": "The final proof has not been recorded.",
    "failed_final_proof": "The final proof did not pass.",
    "stale_final_proof": "The final proof predates a Program change.",
}

# One action contract per owner-facing Program action. ``consequence`` is
# ``None`` only for the read-only inspect action; every destructive or
# authority-changing action carries consequence copy and requires
# confirmation.
PROGRAM_ACTION_COPY = {
    "approve_revision": {
        "title": "Approve the revision",
        "detail": (
            "Earlier work here no longer matches the Program and needs "
            "your approval before it counts toward the outcome again."),
        "consequence": (
            "Approving marks this result current again. Nothing already "
            "recorded is deleted or replaced."),
        "requires_confirmation": True,
        "authority_changing": True,
        "destructive": False,
    },
    "inspect_child": {
        "title": "Inspect this part",
        "detail": "A known issue is blocking this part of the Program.",
        "consequence": None,
        "requires_confirmation": False,
        "authority_changing": False,
        "destructive": False,
    },
    "answer_decision": {
        "title": "Answer the open question",
        "detail": (
            "This part changed while it was still in progress. Your "
            "answer decides whether it keeps going or stops."),
        "consequence": (
            "Answering either lets the in-progress work finish or stops "
            "it before it produces a result that no longer matches the "
            "Program."),
        "requires_confirmation": True,
        "authority_changing": True,
        "destructive": False,
    },
    "stop_future_launches": {
        "title": "Stop future launches",
        "detail": "Parts of the Program that have not started will not begin.",
        "consequence": (
            "Parts that already finished keep their recorded evidence. "
            "Parts that have not started will not launch."),
        "requires_confirmation": True,
        "authority_changing": True,
        "destructive": True,
    },
}

PROGRAM_NEEDS_YOU_PRIORITY_COPY = {
    "P1": ("Needs you now", "A blocker is stopping progress."),
    "P2": ("Needs you soon", "A change needs your review before work continues."),
    "P3": ("Needs your review", "Evidence predates a recent change."),
    "P4": ("Worth a look", "A required fact has not been recorded yet."),
}


def program_child_state_copy(state: object) -> dict[str, str]:
    """Owner copy for one reducer child state; unknown stays explicit."""
    key = str(state or "unknown")
    label, detail = PROGRAM_CHILD_STATE_COPY.get(
        key, ("Unknown", "The current state has not been recorded."))
    return {"key": key if key in PROGRAM_CHILD_STATE_COPY else "unknown",
            "label": label, "detail": detail}


def program_evidence_state_copy(state: object) -> dict[str, str]:
    """Owner copy for the trust level of the Program's recorded evidence."""
    key = str(state or "unknown")
    label, detail = PROGRAM_EVIDENCE_STATE_COPY.get(
        key, PROGRAM_EVIDENCE_STATE_COPY["unknown"])
    return {"key": key if key in PROGRAM_EVIDENCE_STATE_COPY else "unknown",
            "label": label, "detail": detail}


def program_failure_copy(kind: object) -> str:
    """Translate one visible reducer failure without exposing internals."""
    return PROGRAM_FAILURE_COPY.get(
        str(kind or ""), "A required Program fact needs attention.")


def program_action_copy(kind: object) -> dict[str, object]:
    """Owner copy for one Program action contract; unknown stays inert."""
    spec = PROGRAM_ACTION_COPY.get(str(kind or ""))
    if spec is None:
        return {"title": "Review", "detail": "This needs your attention.",
                "consequence": None, "requires_confirmation": False,
                "authority_changing": False, "destructive": False}
    return dict(spec)


def program_needs_you_priority_copy(priority: object) -> dict[str, str]:
    """Owner copy for one Needs You priority tier, highest first (P1)."""
    key = str(priority or "")
    label, detail = PROGRAM_NEEDS_YOU_PRIORITY_COPY.get(
        key, PROGRAM_NEEDS_YOU_PRIORITY_COPY["P4"])
    return {"key": key if key in PROGRAM_NEEDS_YOU_PRIORITY_COPY else "P4",
            "label": label, "detail": detail}


BUILD_CONSEQUENCE_COPY = {
    "building": "Agent OS is working on this Build. Nothing is needed from you yet.",
    "needs_you": "This Build waits for your answer. It does not continue until you respond.",
    "ready_to_review": "A result is ready for your review. Delivery does not finish until you act.",
    "finished": "The result is recorded. No more work runs for this Build.",
    "couldnt_finish": (
        "This Build ended without a finished result. Nothing more runs "
        "until a recovery step is taken."),
    "stopped": "This Build was stopped. No more work runs for it.",
}

# Lowest to highest. Each level names one recorded receipt fact.
BUILD_COMPLETION_LEVELS = (
    ("candidate", "Candidate"),
    ("verified", "Verified"),
    ("reviewed", "Reviewed"),
    ("delivered", "Delivered"),
    ("merged", "Merged"),
    ("deployed", "Deployed"),
    ("accepted", "Accepted"),
)

# Payment route kinds are interim labels until the billed-party wording is
# chosen (R13); they are shown as recorded, never translated into a payer.
BUILD_AGENTOS_CHARGES = "none (self_hosted)"
BUILD_INFRASTRUCTURE = "host costs, not measured"


def build_message(
    *,
    state: object,
    levels: dict[str, str],
    still_needed: list[str] | tuple[str, ...],
    routes: dict[str, str],
    recovery: dict[str, object] | None,
) -> dict[str, object]:
    """Compose one Build detail message from already-read facts.

    ``levels`` maps each completion level to its recorded claim status,
    ``routes`` maps each slot to its payment route kind, and ``recovery`` is
    the blocked-Build explanation (None when nothing blocks). The next
    action is reused as-is, so no retry appears that was not already granted.
    """
    consequence = BUILD_CONSEQUENCE_COPY.get(
        str(state or ""), "The current state of this Build has not been recorded.")
    reached = [(key, label) for key, label in BUILD_COMPLETION_LEVELS
               if levels.get(key) == "confirmed"]
    level, label = reached[-1] if reached else (None, None)
    needed = list(still_needed)
    completion = (f"Highest confirmed level: {label}." if label
                  else "No completion level is confirmed yet.")
    if needed:
        completion += " Still needed: " + ", ".join(needed) + "."
    slots = {slot: str(routes.get(slot) or "unknown")
             for slot in ("planning", "execution", "review")}
    billed = " ".join(f"{slot.capitalize()}: {kind}." for slot, kind in slots.items())
    billed += (f" Agent OS charges: {BUILD_AGENTOS_CHARGES}."
               f" Infrastructure: {BUILD_INFRASTRUCTURE}.")
    next_action = dict(recovery["next_action"]) if recovery else None
    return {
        "consequence": consequence,
        "completion_level": {"level": level, "still_needed": needed,
                             "text": completion},
        "billed_party": {"slots": slots,
                         "agentos_charges": BUILD_AGENTOS_CHARGES,
                         "infrastructure": BUILD_INFRASTRUCTURE,
                         "text": billed},
        "recovery": {"needed": next_action is not None,
                     "next_action": next_action,
                     "text": (next_action["label"] if next_action
                              else "No recovery is needed.")},
    }


def _bounded(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[:limit + 1]
    if " " in prefix:
        prefix = prefix.rsplit(" ", 1)[0]
    prefix = prefix.rstrip(" \t\n,;:.-—–")
    return (prefix or text[:limit]).rstrip() + "…"


def consumer_title(
    value: object,
    *,
    fallback: str,
    limit: int = 88,
    authored: bool = False,
) -> str:
    """Return one stable scan title without changing the source record.

    Explicitly authored titles only receive whitespace normalization and a
    bound. Legacy operational prose is reduced mechanically: quoted record
    names win, known operational parentheticals and ULIDs are removed, and a
    first complete sentence is preferred. No model or per-client judgment is
    involved, so Work, Builds, Library, and notifications stay identical.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return fallback
    if authored:
        return _bounded(text, limit)

    quoted = _QUOTED_RECORD.match(text)
    if quoted:
        text = quoted.group(1).strip()
    while True:
        reduced = _OPERATIONAL_PARENTHETICAL.sub("", text).strip()
        if reduced == text:
            break
        text = reduced
    sentences = _SENTENCE_BREAK.split(text, maxsplit=1)
    sentence = sentences[0]
    if sentence:
        text = sentence.rstrip(".").strip() if len(sentences) > 1 else sentence.strip()
    text = _ULID.sub("", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\s+", " ", text).strip(" \t\n,;:-—–")
    return _bounded(text or fallback, limit)
