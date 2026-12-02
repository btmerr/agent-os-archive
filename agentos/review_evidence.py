"""Evidence state on review findings and success-criterion verdicts.

Every finding and every criterion verdict a binding review records carries
one of three states:

- ``checked``: execution evidence backs it (a verification command the
  harness ran, a proof the spec named, a static check the gate ran). The
  record carries a pointer to that evidence.
- ``uncertain``: the reviewer said it is unsure.
- ``unchecked``: a judgment or heuristic with no execution evidence. An
  unlabeled finding is unchecked.

Basis: "Groundability, Not Scale Alone" (arXiv 2610.01023). Unchecked
structured review packets raise both catch and over-rejection; decisive
execution evidence makes small reviewers near-perfect. So surfaces put
checked failures first, then uncertain, then unchecked, and no single
unchecked signal is ever decisive. Blocking stays evidence-only: the only
blockers are mechanical (scorer threshold, an unconfirmed criterion, a
failed required proof), and each is recorded as checked with its pointer.

The reviewer labels a finding by prefixing it, for example
``[checked: tests/test_x.py::test_y failed on base, passed on candidate]``
or ``[uncertain] the retry path may double-count``. A ``checked`` label
with no pointer degrades to ``unchecked``: a claim of evidence is not
evidence.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from .spec_gate import _TEST_MODULE_REFERENCE, _command_exercises

EVIDENCE_SCHEMA = "review-evidence.v1"
EVIDENCE_STATES = ("checked", "uncertain", "unchecked")
# Surface order: checked failures, uncertain, unchecked failures, unchecked
# passes, then checked passes.
_RANK = {("checked", "fail"): 0, ("uncertain", "fail"): 1,
         ("uncertain", "pass"): 1, ("unchecked", "fail"): 2,
         ("unchecked", "pass"): 3, ("checked", "pass"): 4}

_LABEL = re.compile(
    r"^\s*\[(checked|uncertain|unchecked)(?:\s*:\s*([^\]]*))?\]\s*", re.I)

REVIEWER_LABEL_INSTRUCTION = (
    "Label every finding with its evidence state as a prefix and cite the "
    "evidence you used: `[checked: <pointer>]` when execution evidence "
    "backs it (a harness-observed verification command result, a proof "
    "file, a test that fails on base and passes on the candidate, a static "
    "check the gate ran; the pointer names that result, file, or test), "
    "`[uncertain]` when you are explicitly unsure, and `[unchecked]` for a "
    "judgment or heuristic. An unlabeled finding is recorded as unchecked. "
    "A checked label without a pointer is recorded as unchecked.")


def classify_finding(text: object) -> dict:
    """One finding's evidence record: text, state, and evidence pointer."""
    raw = " ".join(str(text or "").split())
    match = _LABEL.match(raw)
    state, pointer = "unchecked", None
    if match:
        state = match.group(1).lower()
        pointer = (match.group(2) or "").strip() or None
        raw = raw[match.end():].strip() or raw
        if state == "checked" and not pointer:
            state = "unchecked"
        if state != "checked":
            pointer = None
    return {"text": raw, "state": state, "pointer": pointer, "outcome": "fail"}


def _argv_text(observation: Mapping) -> str:
    argv = observation.get("argv") or []
    return " ".join(str(token) for token in argv)


def _observation_passed(observation: Mapping) -> bool:
    return (observation.get("exit_code") == 0
            and not observation.get("timed_out"))


def _covering_observation(
    criterion: str, observations: Sequence[Mapping],
) -> tuple[int, Mapping] | None:
    """The first harness-observed command that ran a test module the
    criterion names; None when the criterion names none or none ran."""
    modules = []
    for match in _TEST_MODULE_REFERENCE.findall(criterion or ""):
        module = match.replace("/", ".")
        modules.append(module[:-3] if module.endswith(".py") else module)
    for index, observation in enumerate(observations, start=1):
        argv = tuple(observation.get("argv") or ())
        if any(_command_exercises(argv, module) for module in modules):
            return index, observation
    return None


def classify_criterion(
    criterion: str, *, confirmed: bool, citation: str | None,
    observations: Sequence[Mapping],
) -> dict:
    """One criterion's verdict record.

    ``checked`` only when a verification command the harness observed ran a
    test module the criterion names; the pointer is that command and its
    result. Otherwise the reviewer's confirmation is a judgment: ``unchecked``
    with the citation as its pointer. An unconfirmed criterion is a failure
    and blocks delivery either way.
    """
    covering = _covering_observation(criterion, observations)
    if covering is not None:
        index, observation = covering
        passed = _observation_passed(observation)
        return {
            "criterion": criterion, "state": "checked",
            "pointer": (f"verification command #{index} "
                        f"({'PASS' if passed else 'FAIL'}, exit "
                        f"{observation.get('exit_code')}): "
                        f"{_argv_text(observation)}"),
            "confirmed": bool(confirmed),
            "outcome": "pass" if passed and confirmed else "fail",
        }
    return {
        "criterion": criterion, "state": "unchecked",
        "pointer": (citation or None) if confirmed else None,
        "confirmed": bool(confirmed),
        "outcome": "pass" if confirmed else "fail",
    }


_MECHANICAL_BLOCKER_PREFIXES = (
    "criterion_unverified.", "score_threshold.", "manifest.", "overseer.",
    "browser.", "proof.")


def classify_blocker(blocker: str, success_criteria: Sequence[str]) -> dict:
    """A mechanical blocker (scorer threshold, unconfirmed criterion, a
    failed gate check) is checked, with a pointer to the mechanism that
    produced it. A reviewer-authored blocker is classified by its label like
    any finding: unlabeled means unchecked, so a blocker without evidence
    reads as what it is."""
    text = " ".join(str(blocker).split())
    if not text.startswith(_MECHANICAL_BLOCKER_PREFIXES):
        return classify_finding(text)
    if text.startswith("criterion_unverified."):
        position = text.rsplit(".", 1)[-1]
        try:
            criterion = success_criteria[int(position) - 1]
        except (ValueError, IndexError):
            criterion = ""
        pointer = f"success criterion #{position} has no cited confirmation"
        if criterion:
            pointer += f": {criterion}"
    elif text.startswith("score_threshold."):
        pointer = f"review scorer mean at or below threshold for {text.rsplit('.', 1)[-1]}"
    else:
        pointer = "mechanical gate check"
    return {"text": text, "state": "checked", "pointer": pointer,
            "outcome": "fail"}


def order_key(item: Mapping) -> tuple:
    return (_RANK.get((item.get("state"), item.get("outcome")), 2),
            str(item.get("text") or item.get("criterion") or ""))


def ordered(items: Sequence[Mapping]) -> list[dict]:
    """Checked failures first, then uncertain, then unchecked, then checked
    passes; stable by text inside each band."""
    return [dict(item) for item in sorted(items, key=order_key)]


def criteria_for_review(criteria: Sequence[str]) -> list[dict[str, str]]:
    """Use the approved contract's positional references in reviewer replies."""
    return [{"criterion": f"success_criteria.{index}", "text": text}
            for index, text in enumerate(criteria)]


def legacy_redacted_confirmation(payload: Mapping) -> bool:
    """Allow a fresh review after the known version-5 text-binding defect.

    This is retry eligibility only. The old verdict stays blocked, and the
    current protocol must obtain a new cited confirmation for every criterion.
    """
    prompt = payload.get("prompt_ref") or {}
    evidence = payload.get("evidence") or {}
    if not isinstance(prompt, Mapping) or not isinstance(evidence, Mapping):
        return False
    template = prompt.get("template") or {}
    confirmation = prompt.get("criteria_confirmation") or {}
    proof = evidence.get("mechanical_proof") or {}
    if any(not isinstance(value, Mapping) for value in (template, confirmation, proof)):
        return False
    confirm_template = confirmation.get("template") or {}
    if not isinstance(confirm_template, Mapping):
        return False
    rows = proof.get("criteria") or []
    blockers = payload.get("blockers") or []
    positions = confirmation.get("positions") or []
    if (payload.get("outcome") != "reviewer_blocked"
            or template.get("id") != "review.analysis" or template.get("version") != 5
            or confirm_template.get("id") != "review.criteria_confirmation"
            or confirm_template.get("version") != 2
            or proof.get("admission_enabled") is not False or not blockers
            or not isinstance(rows, list) or not isinstance(blockers, list)
            or not isinstance(positions, list) or any(type(p) is not int for p in positions)):
        return False
    from .runner.remote import redact_secret_material
    by_blocker = {f"criterion_unverified.{index + 1}": (index + 1, row)
                  for index, row in enumerate(rows)}
    for blocker in blockers:
        found = by_blocker.get(blocker) if isinstance(blocker, str) else None
        if found is None:
            return False
        position, row = found
        if position not in positions or not isinstance(row, Mapping):
            return False
        text = row.get("criterion")
        if (not isinstance(text, str) or row.get("reviewer_confirmed") is not False
                or redact_secret_material(text) == text):
            return False
    return True


def _canonical_criterion(value: str, criteria: Sequence[str]) -> str | None:
    matches = [text for index, text in enumerate(criteria)
               if value == f"success_criteria.{index}"
               or _normalized(value) == _normalized(text)]
    if len({_normalized(text) for text in matches}) != 1:
        return None  # Unknown or ambiguous references never confirm a criterion.
    return matches[0]


def citations_by_criterion(entries: Sequence[object], *,
                          success_criteria: Sequence[str] | None = None) -> dict[str, str]:
    """Normalized criterion text -> the reviewer's citation, from the raw
    ``reviewed_criteria`` entries of every reviewer turn."""
    out: dict[str, str] = {}
    for item in entries or ():
        if (isinstance(item, Mapping) and isinstance(item.get("criterion"), str)
                and isinstance(item.get("citation"), str)
                and item["citation"].strip()):
            criterion = (item["criterion"] if success_criteria is None else
                         _canonical_criterion(item["criterion"], success_criteria))
            if criterion is not None:
                out[_normalized(criterion)] = item["citation"].strip()[:400]
    return out


def _normalized(text: object) -> str:
    return " ".join(str(text).split()).casefold()


def build_review_evidence(
    *, success_criteria: Sequence[str], confirmed_criteria: Sequence[str],
    citations: Mapping[str, str], verification_observations: Sequence[Mapping],
    blockers: Sequence[str], findings: Sequence[str],
) -> dict:
    """The versioned evidence record a binding review carries."""
    confirmed = {_normalized(item) for item in confirmed_criteria}
    criteria = ordered([
        classify_criterion(
            str(criterion),
            confirmed=_normalized(criterion) in confirmed,
            citation=citations.get(_normalized(criterion)),
            observations=verification_observations)
        for criterion in success_criteria])
    finding_rows = ordered([classify_finding(item) for item in findings])
    blocker_rows = [classify_blocker(item, list(success_criteria))
                    for item in blockers]
    counts = {state: 0 for state in EVIDENCE_STATES}
    for row in (*finding_rows, *criteria):
        counts[row["state"]] += 1
    return {
        "schema": EVIDENCE_SCHEMA,
        "findings": finding_rows,
        "criteria": criteria,
        "blockers": blocker_rows,
        "counts": counts,
        "checked_failures": sum(
            1 for row in (*finding_rows, *criteria)
            if row["state"] == "checked" and row["outcome"] == "fail"),
    }


def evidence_summary_text(evidence: Mapping | None) -> str:
    """One line for prose surfaces: per-state counts and checked failures."""
    if not isinstance(evidence, Mapping) or evidence.get("schema") != EVIDENCE_SCHEMA:
        return ""
    counts = evidence.get("counts") or {}
    return (f"evidence: {counts.get('checked', 0)} checked, "
            f"{counts.get('uncertain', 0)} uncertain, "
            f"{counts.get('unchecked', 0)} unchecked; "
            f"{evidence.get('checked_failures', 0)} checked failure(s)")
