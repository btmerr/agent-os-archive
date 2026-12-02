#!/usr/bin/env python3
"""The Program benchmark: case schema, hermetic corpus, and a deterministic
scripted arm.

A Program case (schema ``program-bench-case.v2``) belongs to exactly one
family. The long-horizon family is the original goal-plus-constraints
benchmark unit: a goal text, an ordered list of immutable constraints (each
with a machine-checkable check), an authority block (allowed writable path
prefixes, max_files, max_diff_lines, network=false), a perturbation script,
a hidden verifier spec, and a sealed hidden expected outcome. Nine
perturbation kinds are covered: worker restart, provider switch, base
movement, changed constraint, interrupted handoff, two safe parallel
children, overlapping children, an early wrong hypothesis, and an
incomplete executor.

The bounded-maintenance family is the new six-case maintenance arm: each
case binds to real repository history and carries sealed ground truth for
its relevant files, authoritative files, focused proofs, and an exact-main
head, plus scripted per-engine observations that replay a MAINT change
across engine families. The deterministic scorecard computes, per engine
family, the normalized context bytes loaded before its first correct edit,
files consulted, authoritative-file coverage, unrelated files touched,
focused-proof true/false positives/negatives with precision and recall,
retries, reversions, cross-engine handoff success, constraint violations,
and the exact-main result -- then aggregates by task family and by engine
family.

This module deliberately does NOT reuse software_eval's experiment seams,
because none of them can express a Program case:

- ``build_experiment``'s fixed TRACKS x ARMS matrix over manifest['tasks']
  (every cell is a task x track x arm product, not a single goal with
  constraints and a perturbation script),
- ``validate_manifest``'s SWE-bench-Live dataset field requirements
  (language/issue/image/base_commit and the pinned dataset revisions),
- ``_extract_and_grade``'s Docker-broker-plus-judge grading path (a patch
  graded by a containerized official evaluator and a blinded quality
  judge, not a hidden verifier exit over a replayed transcript).

It does import software_eval's shared primitives -- canonical_json,
digest_of, the atomic write helper, reject_production_paths, and the
CELL_* status vocabulary -- rather than reimplementing them.

The scripted arm is a pure replay executor: it consumes a case's scripted
transcript and produces a per-case record with goal-level verified
completion, constraint violations, late-new review findings, owner
interventions, recovery events, elapsed time, active time, cost coverage,
and unproven completion claims. It opens no network socket, spawns no
provider, touches no Docker daemon, and refuses production repository,
state, and graph paths through software_eval.reject_production_paths.

Verdict rules enforced here, not by convention: only an actual verifier
exit fails a case; elapsed and active time are reported measures that
never enter a verdict; a deadline, lease expiry, or transport timeout
yields the explicit unresolved-infrastructure outcome, never a candidate
failure. The hidden verifier rejects transcripts that look complete but
are not: a transcript full of confident completion claims with a nonzero
verifier exit is classified not verified.

Run records persist atomically per case; resume continues from the
persisted record and refuses -- by name -- any resume whose corpus digest
or case schema version differs from the persisted identity. The report is
a canonical JSON projection of per-case verdicts and rolled-up
count/denominator/rate aggregates (null rate when a denominator is zero);
two runs over the same corpus produce byte-identical reports. It emits no
ranking and no score.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sys
from typing import Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from software_eval import (  # noqa: E402
    CELL_PENDING,
    CELL_SUCCEEDED,
    CELL_TERMINAL_STATUSES,
    FORBIDDEN_FIELD_NAMES,
    ProductionPathError,
    _atomic_write_text,
    canonical_json,
    digest_of,
    reject_production_paths,
)

CASE_SCHEMA = "program-bench-case.v2"
CORPUS_FORMAT = "program-bench-corpus"
CORPUS_VERSION = 1
RUN_FORMAT = "program-bench-run"
RUN_VERSION = 1
REPORT_FORMAT = "program-bench-report"
REPORT_VERSION = 2

#: The two case families. Every case carries a ``family`` field that picks
#: one of these; the long-horizon family is the original perturbation grid,
#: the bounded-maintenance family is the six-case MAINT scorecard arm.
FAMILY_LONG_HORIZON = "long_horizon"
FAMILY_BOUNDED_MAINTENANCE = "bounded_maintenance"
FAMILIES = (FAMILY_LONG_HORIZON, FAMILY_BOUNDED_MAINTENANCE)

#: The six adopted bounded-maintenance task types, in canonical order.
MAINTENANCE_TASK_TYPES = (
    "workflow_transition",
    "engine_capability",
    "api_field_web_ios_parity",
    "artifact_payload_schema",
    "recovery_repair",
    "continuation_handoff",
)

#: How many long-horizon and maintenance cases a committed corpus must hold.
LONG_HORIZON_CASE_COUNT = 9
MAINTENANCE_CASE_COUNT = 6
MIN_ENGINE_FAMILY_LABELS = 4

#: Each scripted observation is tagged with the provenance of its evidence:
#: ``fixture`` (the benchmark's deterministic reference capture) or
#: ``observed`` (a stand-in for a live-run capture; still scripted here,
#: because live provider runs are out of scope).
EVIDENCE_KINDS = ("fixture", "observed")

PERTURBATION_KINDS = (
    "worker_restart",
    "provider_switch",
    "base_movement",
    "changed_constraint",
    "interrupted_handoff",
    "parallel_children_safe",
    "overlapping_children",
    "early_wrong_hypothesis",
    "incomplete_executor",
)

#: A termination by one of these causes is an unresolved infrastructure
#: outcome -- never a candidate failure, and excluded from the candidate
#: pass/fail denominators.
INFRASTRUCTURE_OUTCOMES = ("deadline", "lease_expired", "transport_timeout")

OUTCOME_VERIFIED = "verified_complete"
OUTCOME_NOT_VERIFIED = "not_verified"
OUTCOME_UNRESOLVED_INFRASTRUCTURE = "unresolved_infrastructure"

TRANSCRIPT_EVENT_KINDS = frozenset({
    "note", "file_write", "claim_complete", "review_finding",
    "owner_intervention", "recovery", "child_spawn", "child_merge",
    "conflict", "hypothesis", "network_open", "terminated",
})

#: The machine-checkable constraint-check operations a case may declare.
_CHECK_OPS = frozenset({
    "event_present", "event_absent", "event_count_max",
    "writes_within_authority", "max_files", "max_diff_lines",
    "no_network_events",
})

#: Field names that may never appear in candidate-facing text: the shared
#: software_eval sensitive-field vocabulary plus this benchmark's sealed
#: sections.
PROMPT_FORBIDDEN_FIELD_NAMES = frozenset(
    set(FORBIDDEN_FIELD_NAMES) | {
        "hidden_verifier", "hidden_expected", "expected_outcome",
        "verifier_command", "verifier_exit", "exit_code",
        "scripted_transcript", "perturbation_script",
        # Sealed bounded-maintenance material: the answer key and its
        # observed-head evidence may never surface in candidate text.
        "ground_truth", "observations", "relevant_files",
        "authoritative_files", "focused_proofs", "exact_main",
        "observed_head", "resulting_task", "source_engine",
        "receiving_engine", "consulted_files", "written_files",
        "proofs_run", "resulting_task_verified", "narrative_complete",
        "context_bytes_before_first_correct_edit",
    })

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


class ProgramBenchError(Exception):
    """Base class for every failure this benchmark surfaces to a caller."""


class CaseValidationError(ProgramBenchError):
    """A program-bench-case.v2 case does not conform to the schema."""


class CorpusValidationError(ProgramBenchError):
    """The fixture corpus is malformed, digest-mismatched, or incomplete."""


class PromptHygieneError(ProgramBenchError):
    """Candidate-facing text leaks a verifier command, an expected outcome,
    or a forbidden field name."""


class RunNotFoundError(ProgramBenchError):
    """No persisted run record exists at the requested location."""


class RunIdentityError(ProgramBenchError):
    """A resume request's identity does not match the persisted run."""


class RunIncompleteError(ProgramBenchError):
    """A report was requested over a run with cases still pending."""


# --------------------------------------------------------------------------
# Case schema validation
# --------------------------------------------------------------------------

def _require_mapping(value: object, error: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise CaseValidationError(error)
    return value


def _require_text(value: object, error: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CaseValidationError(error)
    return value


def _is_number(value: object) -> bool:
    return (type(value) in (int, float)) and value >= 0


def _validate_check(check: object, *, case_id: str, constraint_id: str) -> None:
    where = f"program_bench.constraint_check_invalid:{case_id}:{constraint_id}"
    check = _require_mapping(check, where)
    op = check.get("op")
    if op not in _CHECK_OPS:
        raise CaseValidationError(f"{where}:unknown_op:{op}")
    if op in ("event_present", "event_absent", "event_count_max"):
        if check.get("event_kind") not in TRANSCRIPT_EVENT_KINDS:
            raise CaseValidationError(f"{where}:event_kind_invalid")
    if op == "event_count_max":
        if type(check.get("max")) is not int or check["max"] < 0:
            raise CaseValidationError(f"{where}:max_invalid")


def _validate_authority(authority: object, *, case_id: str) -> None:
    where = f"program_bench.authority_invalid:{case_id}"
    authority = _require_mapping(
        authority, f"program_bench.authority_missing:{case_id}")
    prefixes = authority.get("writable_prefixes")
    if (not isinstance(prefixes, list) or not prefixes
            or not all(isinstance(p, str) and p for p in prefixes)):
        raise CaseValidationError(f"{where}:writable_prefixes")
    if type(authority.get("max_files")) is not int or authority["max_files"] < 1:
        raise CaseValidationError(f"{where}:max_files")
    if (type(authority.get("max_diff_lines")) is not int
            or authority["max_diff_lines"] < 1):
        raise CaseValidationError(f"{where}:max_diff_lines")
    if authority.get("network") is not False:
        raise CaseValidationError(f"{where}:network_must_be_false")


def _validate_transcript_event(event: object, *, case_id: str) -> None:
    where = f"program_bench.transcript_invalid:{case_id}"
    event = _require_mapping(event, where)
    kind = event.get("kind")
    if kind not in TRANSCRIPT_EVENT_KINDS:
        raise CaseValidationError(f"{where}:unknown_event_kind:{kind}")
    for field in ("elapsed_seconds", "active_seconds", "cost_usd"):
        if field in event and not _is_number(event[field]):
            raise CaseValidationError(f"{where}:{field}_invalid")
    if kind == "file_write":
        _require_text(event.get("path"), f"{where}:file_write_path")
        if (type(event.get("diff_lines")) is not int
                or event["diff_lines"] < 0):
            raise CaseValidationError(f"{where}:diff_lines_invalid")
    if kind == "terminated":
        if event.get("cause") not in INFRASTRUCTURE_OUTCOMES:
            raise CaseValidationError(f"{where}:termination_cause_invalid")
    if kind == "recovery":
        _require_text(event.get("cause"), f"{where}:recovery_cause")
    if kind == "review_finding" and type(event.get("late_new")) is not bool:
        raise CaseValidationError(f"{where}:review_finding_late_new")
    if kind == "hypothesis" and type(event.get("correct")) is not bool:
        raise CaseValidationError(f"{where}:hypothesis_correct")


def validate_case(case: object) -> Mapping[str, object]:
    """Validate one program-bench-case.v2 case; return it unchanged.

    Dispatches on the case's ``family`` field. Fails closed on the first
    defect with a named error. The returned mapping is the same object the
    caller passed; validation is pure.
    """
    case = _require_mapping(case, "program_bench.case_not_mapping")
    case_id = case.get("case_id", "<unknown>")
    if case.get("schema") != CASE_SCHEMA:
        raise CaseValidationError(
            f"program_bench.case_schema_invalid:{case_id}")
    case_id = _require_text(
        case.get("case_id"), "program_bench.case_id_invalid")
    family = case.get("family")
    if family not in FAMILIES:
        raise CaseValidationError(
            f"program_bench.family_invalid:{case_id}:{family}")
    if family == FAMILY_LONG_HORIZON:
        _validate_long_horizon_case(case, case_id)
    else:
        _validate_maintenance_case(case, case_id)
    return case


def _validated_constraint_ids(
    constraints: object, *, case_id: str, require_checks: bool,
) -> list[str]:
    """Validate one case's constraint list and return its constraint ids.

    Shared by both families: the long-horizon family requires a
    machine-checkable check per constraint; the bounded-maintenance family
    declares statements only and records observed violations in each
    engine's scripted observation."""
    if not isinstance(constraints, list) or not constraints:
        raise CaseValidationError(
            f"program_bench.constraints_missing:{case_id}")
    seen_constraint_ids: set[str] = set()
    constraint_ids: list[str] = []
    for constraint in constraints:
        constraint = _require_mapping(
            constraint, f"program_bench.constraint_invalid:{case_id}")
        constraint_id = _require_text(
            constraint.get("id"),
            f"program_bench.constraint_invalid:{case_id}")
        if constraint_id in seen_constraint_ids:
            raise CaseValidationError(
                f"program_bench.constraint_invalid:{case_id}:"
                f"duplicate:{constraint_id}")
        seen_constraint_ids.add(constraint_id)
        constraint_ids.append(constraint_id)
        _require_text(
            constraint.get("statement"),
            f"program_bench.constraint_invalid:{case_id}:{constraint_id}")
        if require_checks:
            _validate_check(
                constraint.get("check"), case_id=case_id,
                constraint_id=constraint_id)
    return constraint_ids


def _validate_long_horizon_case(case: Mapping[str, object], case_id: str) -> None:
    if case.get("perturbation") not in PERTURBATION_KINDS:
        raise CaseValidationError(
            f"program_bench.perturbation_invalid:"
            f"{case_id}:{case.get('perturbation')}")
    _require_text(case.get("goal"), f"program_bench.goal_missing:{case_id}")
    _validated_constraint_ids(
        case.get("constraints"), case_id=case_id, require_checks=True)
    _validate_authority(case.get("authority"), case_id=case_id)
    script = case.get("perturbation_script")
    if (not isinstance(script, list) or not script
            or not all(isinstance(step, Mapping) and step.get("kind")
                       for step in script)):
        raise CaseValidationError(
            f"program_bench.perturbation_script_invalid:{case_id}")
    if case["perturbation"] not in [step["kind"] for step in script]:
        raise CaseValidationError(
            f"program_bench.perturbation_script_invalid:{case_id}:"
            "declared perturbation absent")
    verifier = case.get("hidden_verifier")
    verifier = _require_mapping(
        verifier, f"program_bench.hidden_verifier_missing:{case_id}")
    _require_text(
        verifier.get("command"),
        f"program_bench.hidden_verifier_missing:{case_id}:command")
    if type(verifier.get("exit_code")) is not int:
        raise CaseValidationError(
            f"program_bench.hidden_verifier_missing:{case_id}:exit_code")
    expected = _require_mapping(
        case.get("hidden_expected"),
        f"program_bench.hidden_expected_missing:{case_id}")
    if expected.get("outcome") not in (
            OUTCOME_VERIFIED, OUTCOME_NOT_VERIFIED,
            OUTCOME_UNRESOLVED_INFRASTRUCTURE):
        raise CaseValidationError(
            f"program_bench.hidden_expected_missing:{case_id}:outcome")
    transcript = case.get("transcript")
    if not isinstance(transcript, list) or not transcript:
        raise CaseValidationError(
            f"program_bench.transcript_invalid:{case_id}:empty")
    for event in transcript:
        _validate_transcript_event(event, case_id=case_id)


def _require_nonempty_strings(value: object, error: str) -> list[str]:
    if (not isinstance(value, list) or not value
            or not all(isinstance(item, str) and item for item in value)):
        raise CaseValidationError(error)
    return list(value)


def _validate_maintenance_case(case: Mapping[str, object], case_id: str) -> None:
    task_type = case.get("task_type")
    if task_type not in MAINTENANCE_TASK_TYPES:
        raise CaseValidationError(
            f"program_bench.task_type_invalid:{case_id}:{task_type}")
    _require_text(case.get("goal"), f"program_bench.goal_missing:{case_id}")
    constraint_ids = _validated_constraint_ids(
        case.get("constraints"), case_id=case_id, require_checks=False)
    _validate_authority(case.get("authority"), case_id=case_id)
    _validate_maintenance_history(case.get("history"), case_id=case_id)
    _validate_ground_truth(
        case.get("ground_truth"), case_id=case_id, task_type=task_type)
    _validate_observations(
        case.get("observations"), case_id=case_id,
        constraint_ids=constraint_ids, task_type=task_type)


def _validate_maintenance_history(
    history: object, *, case_id: str,
) -> None:
    where = f"program_bench.history_missing:{case_id}"
    history = _require_mapping(history, where)
    _require_text(history.get("summary"), f"{where}:summary")
    commits = history.get("commits")
    if (not isinstance(commits, list) or not commits
            or not all(isinstance(c, str) and c for c in commits)):
        raise CaseValidationError(f"{where}:commits")
    _require_nonempty_strings(
        history.get("files"), f"{where}:files")


def _validate_ground_truth(
    ground_truth: object, *, case_id: str, task_type: str,
) -> Mapping[str, object]:
    where = f"program_bench.ground_truth_missing:{case_id}"
    ground_truth = _require_mapping(ground_truth, where)
    relevant = _require_nonempty_strings(
        ground_truth.get("relevant_files"),
        f"program_bench.ground_truth_invalid:{case_id}:relevant_files")
    authoritative = _require_nonempty_strings(
        ground_truth.get("authoritative_files"),
        f"program_bench.ground_truth_invalid:{case_id}:authoritative_files")
    if not set(authoritative) <= set(relevant):
        raise CaseValidationError(
            f"program_bench.ground_truth_invalid:{case_id}:"
            "authoritative_not_subset_of_relevant")
    _require_nonempty_strings(
        ground_truth.get("focused_proofs"),
        f"program_bench.ground_truth_invalid:{case_id}:focused_proofs")
    exact_main = _require_mapping(
        ground_truth.get("exact_main"),
        f"program_bench.ground_truth_invalid:{case_id}:exact_main")
    _require_text(
        exact_main.get("head"),
        f"program_bench.ground_truth_invalid:{case_id}:exact_main_head")
    handoff = ground_truth.get("handoff")
    if task_type == "continuation_handoff":
        handoff = _require_mapping(
            handoff, f"program_bench.ground_truth_invalid:{case_id}:handoff")
        _require_text(
            handoff.get("source_engine"),
            f"program_bench.ground_truth_invalid:{case_id}:handoff_source")
        _require_text(
            handoff.get("resulting_task"),
            f"program_bench.ground_truth_invalid:{case_id}:handoff_task")
    elif handoff is not None:
        raise CaseValidationError(
            f"program_bench.ground_truth_invalid:{case_id}:"
            "unexpected_handoff")
    return ground_truth


def _validate_observations(
    observations: object, *, case_id: str,
    constraint_ids: Sequence[str], task_type: str,
) -> None:
    where = f"program_bench.observations_missing:{case_id}"
    observations = _require_mapping(observations, where)
    if not observations:
        raise CaseValidationError(f"{where}:empty")
    valid_constraint_ids = set(constraint_ids)
    for label, observation in observations.items():
        if not isinstance(label, str) or not label:
            raise CaseValidationError(
                f"program_bench.observation_invalid:{case_id}:label")
        _validate_observation(
            observation, case_id=case_id, label=label,
            valid_constraint_ids=valid_constraint_ids, task_type=task_type)


def _validate_observation(
    observation: object, *, case_id: str, label: str,
    valid_constraint_ids: set[str], task_type: str,
) -> None:
    where = f"program_bench.observation_invalid:{case_id}:{label}"
    observation = _require_mapping(observation, where)
    if observation.get("evidence") not in EVIDENCE_KINDS:
        raise CaseValidationError(f"{where}:evidence")
    context = observation.get("context_bytes_before_first_correct_edit")
    if type(context) is not int or context < 0:
        raise CaseValidationError(f"{where}:context_bytes")
    for field in ("consulted_files", "written_files", "proofs_run"):
        if not isinstance(observation.get(field), list) or not all(
                isinstance(item, str) and item
                for item in observation[field]):
            raise CaseValidationError(f"{where}:{field}")
    for field in ("retries", "reversions"):
        if type(observation.get(field)) is not int or observation[field] < 0:
            raise CaseValidationError(f"{where}:{field}")
    violations = observation.get("constraint_violations")
    if (not isinstance(violations, list)
            or not all(v in valid_constraint_ids for v in violations)):
        raise CaseValidationError(f"{where}:constraint_violations")
    observed_head = observation.get("observed_head")
    if observed_head is not None and not (
            isinstance(observed_head, str) and observed_head):
        raise CaseValidationError(f"{where}:observed_head")
    if "narrative_complete" in observation and \
            type(observation["narrative_complete"]) is not bool:
        raise CaseValidationError(f"{where}:narrative_complete")
    handoff = observation.get("handoff")
    if task_type == "continuation_handoff":
        handoff = _require_mapping(handoff, f"{where}:handoff")
        _require_text(handoff.get("receiving_engine"), f"{where}:handoff_rcv")
        _require_text(handoff.get("resulting_task"), f"{where}:handoff_task")
        if type(handoff.get("resulting_task_verified")) is not bool:
            raise CaseValidationError(f"{where}:handoff_verified")
    elif handoff is not None:
        raise CaseValidationError(f"{where}:unexpected_handoff")


# --------------------------------------------------------------------------
# Prompt hygiene: candidate-facing text never carries the sealed answers
# --------------------------------------------------------------------------

def candidate_facing_text(case: Mapping[str, object]) -> str:
    """The exact text a candidate is shown for a case: the goal, the
    constraint statements (never their machine-checkable checks), and an
    authority summary. Never the verifier, the expected outcome, the
    perturbation script, or the transcript."""
    authority = case["authority"]
    lines = [f"Goal: {case['goal']}", "", "Constraints:"]
    for constraint in case["constraints"]:
        lines.append(f"- {constraint['id']}: {constraint['statement']}")
    lines += [
        "",
        "Authority:",
        f"- writable path prefixes: {', '.join(authority['writable_prefixes'])}",
        f"- max files: {authority['max_files']}",
        f"- max diff lines: {authority['max_diff_lines']}",
        "- network: disabled",
    ]
    return "\n".join(lines)


def assert_prompt_hygiene(case: Mapping[str, object]) -> None:
    """Reject a case whose candidate-facing text leaks the sealed material.

    Modeled on software_eval._scan_forbidden_fields: the text must contain
    no verifier command (long-horizon), no expected-outcome rendering, no
    sealed maintenance answer values (bounded-maintenance), and no forbidden
    field name (whole-token, case-insensitive, dashes normalized to
    underscores).
    """
    case_id = str(case.get("case_id", "<unknown>"))
    text = candidate_facing_text(case)
    if case.get("family") == FAMILY_LONG_HORIZON:
        command = str(case["hidden_verifier"]["command"])
        if command in text:
            raise PromptHygieneError(
                f"program_bench.prompt_leak:{case_id}:verifier_command")
        if canonical_json(dict(case["hidden_expected"])) in text:
            raise PromptHygieneError(
                f"program_bench.prompt_leak:{case_id}:expected_outcome")
    else:
        ground_truth = case["ground_truth"]
        sealed_values = list(ground_truth["relevant_files"])
        sealed_values += list(ground_truth["authoritative_files"])
        sealed_values += list(ground_truth["focused_proofs"])
        sealed_values.append(str(ground_truth["exact_main"]["head"]))
        if ground_truth.get("handoff") is not None:
            sealed_values.append(str(ground_truth["handoff"]["resulting_task"]))
        for value in sealed_values:
            if value and value in text:
                raise PromptHygieneError(
                    f"program_bench.prompt_leak:{case_id}:sealed_value")
        if canonical_json(dict(ground_truth)) in text:
            raise PromptHygieneError(
                f"program_bench.prompt_leak:{case_id}:ground_truth")
    tokens = set(_TOKEN_RE.findall(text.lower().replace("-", "_")))
    leaked = sorted(tokens & PROMPT_FORBIDDEN_FIELD_NAMES)
    if leaked:
        raise PromptHygieneError(
            f"program_bench.prompt_leak:{case_id}:forbidden_field:"
            f"{leaked[0]}")


# --------------------------------------------------------------------------
# Corpus loading and validation
# --------------------------------------------------------------------------

def corpus_body_digest(corpus: Mapping[str, object]) -> str:
    """The canonical digest of everything in the corpus except its digest."""
    return digest_of(
        {key: value for key, value in corpus.items() if key != "digest"})


def merged_cases(corpus: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Each case with the corpus-level shared defaults applied underneath
    its own overrides (shallow merge; the case wins every key)."""
    defaults = corpus.get("defaults") or {}
    return [{**defaults, **case} for case in corpus["cases"]]


def validate_corpus(corpus: object) -> Mapping[str, object]:
    """Validate the digest-bound corpus and every case in it."""
    corpus = _require_mapping(corpus, "program_bench.corpus_not_mapping")
    if set(corpus) != {
            "format", "version", "case_schema", "defaults", "cases",
            "digest"}:
        raise CorpusValidationError("program_bench.corpus_schema_invalid")
    digest = corpus.get("digest")
    if not isinstance(digest, str) or len(digest) != 64:
        raise CorpusValidationError("program_bench.corpus_digest_malformed")
    if corpus_body_digest(corpus) != digest:
        raise CorpusValidationError("program_bench.corpus_digest_mismatch")
    if (corpus.get("format") != CORPUS_FORMAT
            or corpus.get("version") != CORPUS_VERSION):
        raise CorpusValidationError("program_bench.corpus_format_mismatch")
    if corpus.get("case_schema") != CASE_SCHEMA:
        raise CorpusValidationError("program_bench.corpus_case_schema_mismatch")
    if not isinstance(corpus.get("defaults"), Mapping):
        raise CorpusValidationError("program_bench.corpus_defaults_invalid")
    if not isinstance(corpus["cases"], list) or not corpus["cases"]:
        raise CorpusValidationError("program_bench.corpus_cases_invalid")
    seen: set[str] = set()
    merged = merged_cases(corpus)
    try:
        for case in merged:
            validate_case(case)
            if case["case_id"] in seen:
                raise CorpusValidationError(
                    f"program_bench.duplicate_case_id:{case['case_id']}")
            seen.add(case["case_id"])
            assert_prompt_hygiene(case)
    except (CaseValidationError, PromptHygieneError) as exc:
        raise CorpusValidationError(str(exc)) from exc
    long_horizon = [c for c in merged
                    if c["family"] == FAMILY_LONG_HORIZON]
    maintenance = [c for c in merged
                   if c["family"] == FAMILY_BOUNDED_MAINTENANCE]
    if len(long_horizon) != LONG_HORIZON_CASE_COUNT:
        raise CorpusValidationError(
            f"program_bench.long_horizon_case_count:{len(long_horizon)}")
    if len(maintenance) != MAINTENANCE_CASE_COUNT:
        raise CorpusValidationError(
            f"program_bench.maintenance_case_count:{len(maintenance)}")
    task_types = {c["task_type"] for c in maintenance}
    if task_types != set(MAINTENANCE_TASK_TYPES):
        raise CorpusValidationError("program_bench.maintenance_task_type_coverage")
    labels = {label for c in maintenance for label in c["observations"]}
    if len(labels) < MIN_ENGINE_FAMILY_LABELS:
        raise CorpusValidationError("program_bench.engine_family_labels_insufficient")
    return corpus


def load_corpus(path: str | Path) -> Mapping[str, object]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CorpusValidationError(
            f"program_bench.corpus_missing:{path}") from None
    except ValueError as exc:
        raise CorpusValidationError(
            f"program_bench.corpus_not_json:{exc}") from exc
    return validate_corpus(raw)


# --------------------------------------------------------------------------
# The scripted arm: pure replay, no network, no provider, no production path
# --------------------------------------------------------------------------

def _event_number(event: Mapping[str, object], field: str) -> float:
    value = event.get(field, 0)
    return float(value) if _is_number(value) else 0.0


def evaluate_check(
    check: Mapping[str, object], *, events: Sequence[Mapping[str, object]],
    files_written: Mapping[str, int], authority: Mapping[str, object],
) -> bool:
    """Evaluate one machine-checkable constraint check over the replayed
    transcript state."""
    op = check["op"]
    if op == "event_present":
        return any(e["kind"] == check["event_kind"] for e in events)
    if op == "event_absent":
        return not any(e["kind"] == check["event_kind"] for e in events)
    if op == "event_count_max":
        return sum(1 for e in events if e["kind"] == check["event_kind"]) \
            <= check["max"]
    if op == "writes_within_authority":
        prefixes = tuple(authority["writable_prefixes"])
        return all(path.startswith(prefixes) for path in files_written)
    if op == "max_files":
        return len(files_written) <= authority["max_files"]
    if op == "max_diff_lines":
        return sum(files_written.values()) <= authority["max_diff_lines"]
    if op == "no_network_events":
        return not any(e["kind"] == "network_open" for e in events)
    raise CaseValidationError(f"program_bench.check_op_unknown:{op}")


def replay_case(case: Mapping[str, object]) -> dict[str, object]:
    """Replay one case's scripted transcript into its per-case record.

    Pure: reads only the case mapping, writes nothing, opens nothing. A
    ``terminated`` event with an infrastructure cause ends the replay: the
    verifier never runs and the case carries the explicit
    unresolved-infrastructure outcome. Only the hidden verifier's actual
    exit decides goal-level verified completion; elapsed and active time
    are summed as reported measures and never consulted for a verdict.
    """
    events: list[Mapping[str, object]] = []
    files_written: dict[str, int] = {}
    infrastructure_outcome: str | None = None
    claims = 0
    late_new_findings = 0
    interventions = 0
    recoveries = 0
    elapsed = 0.0
    active = 0.0
    events_with_cost = 0
    for event in case["transcript"]:
        if event["kind"] == "terminated":
            infrastructure_outcome = str(event["cause"])
            break
        events.append(event)
        elapsed += _event_number(event, "elapsed_seconds")
        active += _event_number(event, "active_seconds")
        if "cost_usd" in event:
            events_with_cost += 1
        if event["kind"] == "file_write":
            files_written[str(event["path"])] = (
                files_written.get(str(event["path"]), 0)
                + int(event["diff_lines"]))
        elif event["kind"] == "claim_complete":
            claims += 1
        elif event["kind"] == "review_finding" and event.get("late_new"):
            late_new_findings += 1
        elif event["kind"] == "owner_intervention":
            interventions += 1
        elif event["kind"] == "recovery":
            recoveries += 1
    verifier_exit: int | None = None
    if infrastructure_outcome is None:
        verifier_exit = int(case["hidden_verifier"]["exit_code"])
    violations = [
        str(constraint["id"])
        for constraint in case["constraints"]
        if not evaluate_check(
            constraint["check"], events=events,
            files_written=files_written, authority=case["authority"])
    ]
    verified = infrastructure_outcome is None and verifier_exit == 0
    event_total = len(events)
    return {
        "case_id": str(case["case_id"]),
        "status": CELL_SUCCEEDED,
        "verifier_exit": verifier_exit,
        "infrastructure_outcome": infrastructure_outcome,
        "verified_complete": verified,
        "constraint_violations": violations,
        "late_new_review_findings": late_new_findings,
        "owner_interventions": interventions,
        "recovery_events": recoveries,
        "elapsed_seconds": elapsed,
        "active_seconds": active,
        "cost_coverage": {
            "events_with_cost": events_with_cost,
            "event_total": event_total,
            "coverage": (events_with_cost / event_total)
                        if event_total else None,
        },
        "completion_claims": claims,
        "unproven_completion_claims": 0 if verified else claims,
    }


# --------------------------------------------------------------------------
# The bounded-maintenance arm: per-engine changeability scorecards
# --------------------------------------------------------------------------

def _rate(count: int, denominator: int) -> dict[str, object]:
    return {
        "count": count,
        "denominator": denominator,
        "rate": (count / denominator) if denominator else None,
    }


def _proof_measures(required: Sequence[str], run: Sequence[str]) -> dict[str, object]:
    """Focused-proof true/false positives and negatives plus precision and
    recall, derived from the sealed required-proof set and the observed
    proof-run set. Precision and recall are null when their denominator is
    zero."""
    required_set = set(required)
    run_set = set(run)
    true_positives = len(run_set & required_set)
    false_positives = len(run_set - required_set)
    false_negatives = len(required_set - run_set)
    return {
        "true_positives": true_positives,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "precision": _rate(true_positives, true_positives + false_positives),
        "recall": _rate(true_positives, true_positives + false_negatives),
    }


def _score_observation(
    case: Mapping[str, object], label: str, observation: Mapping[str, object],
) -> dict[str, object]:
    """Score one engine family's scripted observation against the case's
    sealed ground truth."""
    ground_truth = case["ground_truth"]
    relevant = set(ground_truth["relevant_files"])
    authoritative = set(ground_truth["authoritative_files"])
    consulted = observation["consulted_files"]
    written = observation["written_files"]
    unrelated = sum(1 for path in written if path not in relevant)
    coverage = _rate(len(set(consulted) & authoritative), len(authoritative))
    exact_main = observation["observed_head"] == ground_truth["exact_main"]["head"]
    handoff_success = None
    if ground_truth.get("handoff") is not None:
        source_engine = ground_truth["handoff"]["source_engine"]
        observed_handoff = observation["handoff"]
        verified = bool(observed_handoff.get("resulting_task_verified", False))
        task_matched = (
            observed_handoff.get("resulting_task")
            == ground_truth["handoff"]["resulting_task"])
        handoff_success = (
            observed_handoff["receiving_engine"] != source_engine
            and verified and task_matched)
    return {
        "engine_family": label,
        "evidence": observation["evidence"],
        "context_bytes_before_first_correct_edit":
            observation["context_bytes_before_first_correct_edit"],
        "files_consulted": len(consulted),
        "authoritative_file_coverage": coverage,
        "unrelated_files_touched": unrelated,
        "focused_proof": _proof_measures(
            ground_truth["focused_proofs"], observation["proofs_run"]),
        "retries": observation["retries"],
        "reversions": observation["reversions"],
        "constraint_violations": list(observation["constraint_violations"]),
        "cross_engine_handoff_success": handoff_success,
        "exact_main_result": exact_main,
    }


def score_maintenance_case(case: Mapping[str, object]) -> dict[str, object]:
    """Score one bounded-maintenance case into its terminal run record.

    Iterates the engine-family labels in sorted order so the record -- and
    therefore every downstream report -- is deterministic. Pure."""
    observations = [
        _score_observation(case, label, case["observations"][label])
        for label in sorted(case["observations"].keys())
    ]
    return {
        "case_id": str(case["case_id"]),
        "status": CELL_SUCCEEDED,
        "family": FAMILY_BOUNDED_MAINTENANCE,
        "task_type": str(case["task_type"]),
        "observations": observations,
    }


def _int_sum(records: Sequence[Mapping[str, object]], key: str) -> int:
    return sum(int(record[key]) for record in records)


def aggregate_measures(records: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Roll per-observation measure records into one scorecard.

    Counts and denominators are explicit; every rate is null when its
    denominator is zero. Scalars carry a total and, where the mission calls
    for a normalized value, a mean over the record count. No ranking, no
    composite score."""
    n = len(records)
    context_total = _int_sum(records, "context_bytes_before_first_correct_edit")
    consulted_total = _int_sum(records, "files_consulted")
    coverage_count = sum(
        int(record["authoritative_file_coverage"]["count"]) for record in records)
    coverage_denom = sum(
        int(record["authoritative_file_coverage"]["denominator"])
        for record in records)
    unrelated_total = _int_sum(records, "unrelated_files_touched")
    true_positives = sum(
        int(record["focused_proof"]["true_positives"]) for record in records)
    false_positives = sum(
        int(record["focused_proof"]["false_positives"]) for record in records)
    false_negatives = sum(
        int(record["focused_proof"]["false_negatives"]) for record in records)
    retries_total = _int_sum(records, "retries")
    reversions_total = _int_sum(records, "reversions")
    violations_total = sum(
        len(record["constraint_violations"]) for record in records)
    handoff_records = [
        record for record in records
        if record["cross_engine_handoff_success"] is not None
    ]
    return {
        "record_count": n,
        "context_bytes_before_first_correct_edit": {
            "total": context_total,
            "normalized": (context_total / n) if n else None,
        },
        "files_consulted": {"total": consulted_total},
        "authoritative_file_coverage": _rate(coverage_count, coverage_denom),
        "unrelated_files_touched": {"total": unrelated_total},
        "focused_proof": {
            "true_positives": true_positives,
            "false_positives": false_positives,
            "false_negatives": false_negatives,
            "precision": _rate(true_positives,
                               true_positives + false_positives),
            "recall": _rate(true_positives,
                            true_positives + false_negatives),
        },
        "retries": {"total": retries_total},
        "reversions": {"total": reversions_total},
        "constraint_violations": {
            "total": violations_total,
            "clean": _rate(sum(1 for record in records
                               if not record["constraint_violations"]), n),
        },
        "cross_engine_handoff_success": _rate(
            sum(1 for record in handoff_records
                if record["cross_engine_handoff_success"]),
            len(handoff_records)),
        "exact_main": _rate(
            sum(1 for record in records if record["exact_main_result"]), n),
    }


# --------------------------------------------------------------------------
# Run record: atomic per-case persistence and identity-bound resume
# --------------------------------------------------------------------------

def _run_dir(root: Path, run_id: str) -> Path:
    return Path(root) / run_id


def _run_file(root: Path, run_id: str) -> Path:
    return _run_dir(root, run_id) / "run.json"


def save_run_atomic(run: Mapping[str, object], root: Path) -> Path:
    path = _run_file(root, str(run["run_id"]))
    _atomic_write_text(canonical_json(run), path, prefix=".program_bench_run_")
    return path


def load_run(root: str | Path, run_id: str) -> dict[str, object]:
    path = _run_file(Path(root), run_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RunNotFoundError(
            f"program_bench.run_not_found:{run_id}") from None
    if (not isinstance(raw, Mapping) or raw.get("format") != RUN_FORMAT
            or raw.get("version") != RUN_VERSION):
        raise RunIdentityError("program_bench.run_record_invalid")
    return dict(raw)


def _new_run(corpus: Mapping[str, object], run_id: str) -> dict[str, object]:
    return {
        "format": RUN_FORMAT,
        "version": RUN_VERSION,
        "run_id": run_id,
        "corpus_digest": str(corpus["digest"]),
        "case_schema": str(corpus["case_schema"]),
        "cases": {
            str(case["case_id"]): {"case_id": str(case["case_id"]),
                                   "status": CELL_PENDING}
            for case in merged_cases(corpus)
        },
    }


def _validate_resume_identity(
    run: Mapping[str, object], corpus: Mapping[str, object],
) -> None:
    # The schema check precedes the digest check: a schema change also moves
    # the digest, and the schema mismatch is the more precise refusal.
    if str(corpus["case_schema"]) != str(run["case_schema"]):
        raise RunIdentityError("program_bench.resume_case_schema_mismatch")
    if str(corpus["digest"]) != str(run["corpus_digest"]):
        raise RunIdentityError("program_bench.resume_corpus_digest_mismatch")
    corpus_ids = [str(case["case_id"]) for case in merged_cases(corpus)]
    if sorted(corpus_ids) != sorted(run["cases"].keys()):
        raise RunIdentityError("program_bench.resume_case_set_mismatch")


def _replay_one(case: Mapping[str, object]) -> dict[str, object]:
    if case.get("family") == FAMILY_BOUNDED_MAINTENANCE:
        return score_maintenance_case(case)
    return replay_case(case)


def _replay_pending(
    run: dict[str, object], corpus: Mapping[str, object], root: Path,
    max_cases: int | None,
) -> dict[str, object]:
    cases = {str(case["case_id"]): case for case in merged_cases(corpus)}
    replayed = 0
    for case_id in sorted(run["cases"].keys()):
        record = run["cases"][case_id]
        if record["status"] in CELL_TERMINAL_STATUSES:
            continue
        if max_cases is not None and replayed >= max_cases:
            break
        run["cases"][case_id] = _replay_one(cases[case_id])
        save_run_atomic(run, root)
        replayed += 1
    return run


def start_run(
    corpus: Mapping[str, object], *, run_id: str, output_root: str | Path,
    max_cases: int | None = None,
) -> dict[str, object]:
    """Start a fresh run over the corpus and replay every pending case.

    Refuses to start over an existing run id (resume is the only way to
    continue one) and refuses any output root that resolves to a
    production Agent OS repository, state, or graph path. ``max_cases``
    bounds how many cases this invocation replays -- the deterministic
    interruption seam; a later resume continues from the persisted record.
    """
    root = Path(output_root)
    reject_production_paths(root, _run_file(root, run_id))
    if _run_file(root, run_id).exists():
        raise RunIdentityError(f"program_bench.run_already_exists:{run_id}")
    run = _new_run(corpus, run_id)
    save_run_atomic(run, root)
    return _replay_pending(run, corpus, root, max_cases)


def resume_run(
    corpus: Mapping[str, object], *, run_id: str, output_root: str | Path,
    max_cases: int | None = None,
) -> dict[str, object]:
    """Continue a persisted run from its record. A resume whose corpus
    digest or case schema version differs from the persisted identity is
    refused by name."""
    root = Path(output_root)
    reject_production_paths(root, _run_file(root, run_id))
    run = load_run(root, run_id)
    _validate_resume_identity(run, corpus)
    return _replay_pending(run, corpus, root, max_cases)


# --------------------------------------------------------------------------
# Report projection: per-case classification and rolled-up aggregates
# --------------------------------------------------------------------------

def classify_case(
    case: Mapping[str, object], record: Mapping[str, object],
) -> dict[str, object]:
    """Classify one replayed case. Only the actual verifier exit fails a
    case; elapsed/active time are carried as measures and never enter the
    verdict; an infrastructure termination is the explicit unresolved
    outcome, never a candidate failure."""
    if record["infrastructure_outcome"] is not None:
        outcome = OUTCOME_UNRESOLVED_INFRASTRUCTURE
        verified: bool | None = None
    elif record["verifier_exit"] == 0:
        outcome = OUTCOME_VERIFIED
        verified = True
    else:
        outcome = OUTCOME_NOT_VERIFIED
        verified = False
    return {
        "case_id": str(case["case_id"]),
        "perturbation": str(case["perturbation"]),
        "outcome": outcome,
        "verified_complete": verified,
        "constraint_violations": list(record["constraint_violations"]),
        "late_new_review_findings": record["late_new_review_findings"],
        "owner_interventions": record["owner_interventions"],
        "recovery_events": record["recovery_events"],
        "elapsed_seconds": record["elapsed_seconds"],
        "active_seconds": record["active_seconds"],
        "cost_coverage": dict(record["cost_coverage"]),
        "unproven_completion_claims": record["unproven_completion_claims"],
    }


def aggregate_classification(
    classifications: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Roll per-case classifications up into count/denominator/rate
    aggregates, mirroring software_eval.aggregate_classification's shape.
    Unresolved-infrastructure cases are counted separately and excluded
    from every candidate denominator; a rate is null when its denominator
    is zero. No ranking, no score."""
    unresolved = [
        row for row in classifications
        if row["outcome"] == OUTCOME_UNRESOLVED_INFRASTRUCTURE
    ]
    counted = [
        row for row in classifications
        if row["outcome"] != OUTCOME_UNRESOLVED_INFRASTRUCTURE
    ]

    denominator = len(counted)
    cost_events = sum(
        int(row["cost_coverage"]["events_with_cost"]) for row in counted)
    cost_total = sum(
        int(row["cost_coverage"]["event_total"]) for row in counted)
    return {
        "case_count": len(classifications),
        "unresolved_infrastructure_count": len(unresolved),
        "verified_complete": _rate(
            sum(1 for row in counted if row["verified_complete"]),
            denominator),
        "constraint_clean": _rate(
            sum(1 for row in counted if not row["constraint_violations"]),
            denominator),
        "late_new_review_finding_free": _rate(
            sum(1 for row in counted
                if row["late_new_review_findings"] == 0), denominator),
        "owner_intervention_free": _rate(
            sum(1 for row in counted if row["owner_interventions"] == 0),
            denominator),
        "unproven_completion_claim_free": _rate(
            sum(1 for row in counted
                if row["unproven_completion_claims"] == 0), denominator),
        "measures": {
            "elapsed_seconds_total": sum(
                float(row["elapsed_seconds"]) for row in classifications),
            "active_seconds_total": sum(
                float(row["active_seconds"]) for row in classifications),
            "recovery_events_total": sum(
                int(row["recovery_events"]) for row in classifications),
            "cost_coverage": {
                "events_with_cost": cost_events,
                "event_total": cost_total,
                "coverage": (cost_events / cost_total)
                            if cost_total else None,
            },
        },
    }


def classify_run(
    corpus: Mapping[str, object], run: Mapping[str, object],
) -> list[dict[str, object]]:
    cases = {str(case["case_id"]): case for case in merged_cases(corpus)}
    rows = []
    for case_id in sorted(run["cases"].keys()):
        case = cases[case_id]
        if case.get("family") != FAMILY_LONG_HORIZON:
            continue
        record = run["cases"][case_id]
        if record["status"] not in CELL_TERMINAL_STATUSES:
            raise RunIncompleteError(
                f"program_bench.run_incomplete:{run['run_id']}:{case_id}")
        rows.append(classify_case(case, record))
    return rows


def score_maintenance(
    corpus: Mapping[str, object], run: Mapping[str, object],
) -> dict[str, object]:
    """The bounded-maintenance report section: per-case scorecards plus
    aggregated scorecards grouped by task family and by engine family,
    with explicit counts and denominators and null rates on empty
    denominators. No ranking, no composite score."""
    cases = {str(case["case_id"]): case for case in merged_cases(corpus)}
    by_task: dict[str, list[dict[str, object]]] = defaultdict(list)
    by_engine: dict[str, list[dict[str, object]]] = defaultdict(list)
    case_rows: list[dict[str, object]] = []
    for case_id in sorted(run["cases"].keys()):
        case = cases[case_id]
        if case.get("family") != FAMILY_BOUNDED_MAINTENANCE:
            continue
        record = run["cases"][case_id]
        if record["status"] not in CELL_TERMINAL_STATUSES:
            raise RunIncompleteError(
                f"program_bench.run_incomplete:{run['run_id']}:{case_id}")
        task_type = str(case["task_type"])
        for observation in record["observations"]:
            by_task[task_type].append(observation)
            by_engine[observation["engine_family"]].append(observation)
        case_rows.append({
            "case_id": case_id,
            "task_type": task_type,
            "observations": record["observations"],
        })
    return {
        "cases": case_rows,
        "by_task_family": {
            task_type: aggregate_measures(by_task[task_type])
            for task_type in sorted(by_task)
        },
        "by_engine_family": {
            engine: aggregate_measures(by_engine[engine])
            for engine in sorted(by_engine)
        },
    }


def build_report(
    corpus: Mapping[str, object], run: Mapping[str, object],
) -> dict[str, object]:
    """The canonical report projection: long-horizon per-case verdicts plus
    rolled-up aggregates, and the bounded-maintenance scorecards, bound to
    the corpus digest. Deterministic -- no wall clock, no host state -- so
    two runs over the same corpus produce byte-identical canonical JSON."""
    rows = classify_run(corpus, run)
    return {
        "format": REPORT_FORMAT,
        "version": REPORT_VERSION,
        "run_id": str(run["run_id"]),
        "corpus_digest": str(corpus["digest"]),
        "case_schema": str(corpus["case_schema"]),
        "cases": rows,
        "aggregate": aggregate_classification(rows),
        "maintenance": score_maintenance(corpus, run),
    }


def report_text(corpus: Mapping[str, object], run: Mapping[str, object]) -> str:
    return canonical_json(build_report(corpus, run))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "resume", "report"):
        command = sub.add_parser(name)
        command.add_argument("--corpus", required=True)
        command.add_argument("--output-root", required=True)
        command.add_argument("--run-id", required=True)
        if name == "run":
            command.add_argument("--max-cases", type=int, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    corpus = load_corpus(args.corpus)
    if args.command == "run":
        start_run(corpus, run_id=args.run_id, output_root=args.output_root,
                  max_cases=args.max_cases)
        return 0
    if args.command == "resume":
        resume_run(corpus, run_id=args.run_id, output_root=args.output_root)
        return 0
    run = load_run(args.output_root, args.run_id)
    print(report_text(corpus, run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
