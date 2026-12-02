"""Harness-owned executor completion framing.

Executor prose is useful input, not workflow authority.  A successful process
and the observed candidate determine whether the harness proceeds.  This
module preserves a well-formed optional decision ledger when one is present,
repairs the common missing-footer shape, and otherwise records an explicit
no-decisions ledger.  Model-authored marker syntax never blocks a candidate.
"""

from __future__ import annotations

import re


DECISION_LEDGER_HEADER = "EXECUTOR DECISION LEDGER"
DECISION_LEDGER_FOOTER = "END EXECUTOR DECISION LEDGER"
NO_DECISIONS_STATEMENT = (
    "No material specification decisions; the specification settled every "
    "material choice."
)
NO_STRUCTURED_DECISIONS_STATEMENT = (
    "No structured executor decision ledger was supplied; the harness "
    "recorded no auditable decision entries."
)

_TERMINAL_SENTINEL_LINE = re.compile(
    r"AGENTOS-(?:COMPLETE|NO-CHANGES):\s*\S.*"
)
_EXECUTOR_INCOMPLETE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?Incomplete(?: work)?:[ \t]*(\S.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_DECISION_ENTRY_CONFIDENCE = re.compile(
    r"(?P<number>[1-9][0-9]*)\. Confidence: (?P<confidence>[0-9]{1,3})"
)


class ExecutorDecisionLedgerError(ValueError):
    """An executor-supplied decision ledger is malformed."""


def is_empty_incomplete_report(detail: str) -> bool:
    """An explicit 'none' is not an admission; 'none of it works' still is."""
    match = re.match(r'^(?:none|nothing)(?:\s+for\s+(?:the\s+)?executor\s+scope)?(?:[.!](?:\s|$)|$)',
                     detail.strip(), re.IGNORECASE)
    return bool(match) and not re.search(r'\bincomplete(?:\s+work)?:',
                                         detail.strip()[match.end():], re.IGNORECASE)


def executor_incomplete_observation(
    final_message: str, *, background_task_killed_after_final: bool,
) -> dict[str, str] | None:
    """Return the one fail-closed executor incompletion fact, if present."""
    if background_task_killed_after_final:
        detail = (
            "executor ended while a background task was still running; "
            "the provider killed it at process exit"
        )
        return {
            "reason": "background_task_killed",
            "detail": detail,
            "blocked": f"run.executor_interrupted: {detail}",
        }
    matches = [detail for detail in _EXECUTOR_INCOMPLETE.findall(str(final_message or ""))
               if not is_empty_incomplete_report(detail)]
    if not matches:
        return None
    detail = matches[-1].strip()[:400]
    return {
        "reason": "executor_reported_incomplete",
        "detail": detail,
        "blocked": f"run.executor_incomplete: {detail}"[:400],
    }


def _parse_body(body: list[str]) -> dict:
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    if body == [NO_DECISIONS_STATEMENT]:
        return {
            "entries": [],
            "no_decisions": True,
            "no_decisions_statement": NO_DECISIONS_STATEMENT,
        }
    if not body or len(body) % 3:
        raise ExecutorDecisionLedgerError(
            "decision-ledger entries must use three lines each")
    entries: list[dict] = []
    prior_confidence = -1
    for offset in range(0, len(body), 3):
        first, guess_line, question_line = body[offset:offset + 3]
        match = _DECISION_ENTRY_CONFIDENCE.fullmatch(first)
        expected_number = offset // 3 + 1
        if match is None or int(match.group("number")) != expected_number:
            raise ExecutorDecisionLedgerError(
                "decision-ledger entries must be consecutively numbered")
        confidence = int(match.group("confidence"))
        if confidence > 100:
            raise ExecutorDecisionLedgerError(
                "decision-ledger confidence must be from 0 through 100")
        if confidence < prior_confidence:
            raise ExecutorDecisionLedgerError(
                "decision-ledger confidence must be in ascending order")
        if not guess_line.startswith("   Guess: "):
            raise ExecutorDecisionLedgerError(
                "decision-ledger Guess line is malformed")
        if not question_line.startswith("   Would have asked: "):
            raise ExecutorDecisionLedgerError(
                "decision-ledger Would have asked line is malformed")
        guess = guess_line.removeprefix("   Guess: ").strip()
        question = question_line.removeprefix(
            "   Would have asked: ").strip()
        if not guess or not question:
            raise ExecutorDecisionLedgerError(
                "decision-ledger guess and question must be non-empty")
        entries.append({
            "confidence": confidence,
            "guess": guess,
            "would_have_asked": question,
        })
        prior_confidence = confidence
    return {
        "entries": entries,
        "no_decisions": False,
        "no_decisions_statement": None,
    }


def parse_executor_decision_ledger(final_message: str) -> dict:
    """Strictly parse one complete optional executor-supplied ledger."""
    lines = str(final_message or "").splitlines()
    headers = [
        index for index, line in enumerate(lines)
        if line.strip() == DECISION_LEDGER_HEADER
    ]
    footers = [
        index for index, line in enumerate(lines)
        if line.strip() == DECISION_LEDGER_FOOTER
    ]
    if len(headers) != 1 or len(footers) != 1 or headers[0] >= footers[0]:
        raise ExecutorDecisionLedgerError(
            "exactly one complete decision-ledger block is required")
    header_index, footer_index = headers[0], footers[0]
    parsed = _parse_body(lines[header_index + 1:footer_index])
    return {
        **parsed,
        "rendered_ledger": "\n".join(
            lines[header_index:footer_index + 1]),
    }


def _default_ledger() -> dict:
    rendered = "\n".join((
        DECISION_LEDGER_HEADER,
        NO_STRUCTURED_DECISIONS_STATEMENT,
        DECISION_LEDGER_FOOTER,
    ))
    return {
        "entries": [],
        "no_decisions": True,
        "no_decisions_statement": NO_STRUCTURED_DECISIONS_STATEMENT,
        "rendered_ledger": rendered,
    }


def canonical_executor_protocol(final_message: str, *, changed: bool) -> dict:
    """Return canonical harness framing without rejecting executor prose.

    A single unterminated ledger is repaired because provider truncation has
    produced that exact shape in real runs.  Any other malformed or absent
    ledger becomes the truthful default: the executor disclosed no material
    decisions in a machine-readable form.
    """
    text = str(final_message or "")
    lines = text.splitlines()
    headers = [
        index for index, line in enumerate(lines)
        if line.strip() == DECISION_LEDGER_HEADER
    ]
    footers = [
        index for index, line in enumerate(lines)
        if line.strip() == DECISION_LEDGER_FOOTER
    ]
    repair: str | None = None
    ledger_source = "executor"
    try:
        parsed = parse_executor_decision_ledger(text)
    except ExecutorDecisionLedgerError as exact_error:
        parsed = None
        if len(headers) == 1 and not footers:
            end = len(lines)
            for index in range(headers[0] + 1, len(lines)):
                if _TERMINAL_SENTINEL_LINE.fullmatch(lines[index].strip()):
                    end = index
                    break
            try:
                body = _parse_body(lines[headers[0] + 1:end])
                parsed = {
                    **body,
                    "rendered_ledger": "\n".join((
                        DECISION_LEDGER_HEADER,
                        *lines[headers[0] + 1:end],
                        DECISION_LEDGER_FOOTER,
                    )),
                }
                repair = "missing_footer"
            except ExecutorDecisionLedgerError:
                pass
        if parsed is None:
            parsed = _default_ledger()
            ledger_source = "harness_default"
            repair = (
                "missing_ledger" if not headers and not footers
                else f"invalid_ledger: {exact_error}"
            )

    completion_kind = "changed" if changed else "no_changes"
    completion_line = (
        "AGENTOS-COMPLETE: Harness observed a successful executor exit with "
        "candidate changes."
        if changed else
        "AGENTOS-NO-CHANGES: Harness observed a successful executor exit with "
        "no candidate changes."
    )
    return {
        **parsed,
        "ledger_source": ledger_source,
        "framing_source": "harness",
        "framing_repair": repair,
        "completion_kind": completion_kind,
        "rendered_completion": completion_line,
        "rendered_protocol": f"{parsed['rendered_ledger']}\n{completion_line}",
    }
