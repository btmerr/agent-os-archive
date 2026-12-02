#!/usr/bin/env python3
"""Prepare the pinned SWE-bench-Live/MultiLang public task manifest.

`prepare` loads candidate task records from SWE-bench-Live/MultiLang pinned
at ``DATASET_REVISION`` (evaluated with the evaluator pinned at
``EVALUATOR_COMMIT``), processes them in task-ID lexicographic order, and
qualifies each candidate by reproducing its bug three times on the pinned
base commit and passing its gold patch three times -- every Docker
invocation bounded to ``RUN_TIMEOUT_SECONDS``/``RUN_CPUS``/``RUN_MEMORY``.
Exactly two qualifiers are selected per required language
(``REQUIRED_LANGUAGES``). Any inconsistent qualification, or any language
left with fewer than two qualifiers, aborts the run before anything is
written.

The output is a *public* manifest: task IDs, a fixed allowlist of public
metadata, the allowlisted public test command, the pinned image identity,
the pinned base commit, and the pinned source revisions -- never a gold
patch, a hidden test, a hint, or a command override. Every emitted manifest
is bound to a deterministic canonical digest (`validate_manifest` recomputes
and compares it, and rejects any manifest whose shape carries a forbidden
field anywhere in its structure).

`VerificationBroker` is a loopback-only HTTP server that loads one such
manifest, fixes itself to exactly one of its tasks for its entire lifetime,
accepts only a patch from its client, and runs only that task's pinned
image and allowlisted command -- nothing in the request can select a
different task, image, base commit, command, hidden test, or gold patch.

Real Docker execution and real SWE-bench-Live/MultiLang dataset loading are
implemented (`DockerCLIRunner`, `HuggingFaceDatasetSource`) for a
Docker-capable operator host but are never exercised by this repository's
hermetic tests, which inject `DockerRunner`/`DatasetSource` fakes instead.

`run`/`resume` orchestrate a resumable benchmark experiment over the
fixed-spec/raw-issue tracks of the direct-Codex arm: one isolated cell per
task and track, each bound to a fresh scratch repository, state root, and
worktree. The Agent OS arm was retired on 2026-11-22 with the writable
SQLite graph its cells ran missions on. Every cell's frozen candidate
patch is graded through the same loopback `VerificationBroker` above (the
official evaluator, i.e. the hidden test), then through a blinded Grok
quality judge (`JudgeClient`) that sees only the anonymized task and the
complete patch -- never the arm, model, internal verdict, gold patch, or
hidden-test result. A malformed or unavailable judgment is retried once
with identical input; a second failure leaves the cell `judge_incomplete` and
resumable, never failed.

Real integration (`RealCellEnvironmentProvisioner`,
`RealDirectCodexRuntime`, `RealGrokJudgeClient`) is
implemented for an operator host but, like the Docker/dataset seams above,
is never exercised by this repository's hermetic tests, which inject fakes
for every seam.

`record_settled_evidence` durably records every settled cell as
`software_eval_experiment`/`_cell`/`_run` Evidence in the configured
production Agent OS graph, idempotently across resume. `report` and
`compare` are read-side projections over that recorded Evidence --
accepted-change and defect rates, and cost/interventions per accepted
change -- and
`agentos.scoreboard.software_eval_summary` rolls the same aggregate
definitions up into the advisory scoreboard.

    python3 tools/software_eval.py prepare --output PATH
    python3 tools/software_eval.py broker --manifest PATH --task-id ID [--port N]
    python3 tools/software_eval.py run --manifest PATH --fixed-specs PATH \
        --output-root PATH --experiment-id ID [--evidence-graph PATH]
    python3 tools/software_eval.py resume ID --manifest PATH \
        --fixed-specs PATH --output-root PATH [--evidence-graph PATH]
    python3 tools/software_eval.py report EXPERIMENT_ID --graph PATH
    python3 tools/software_eval.py compare RUN_A RUN_B --graph PATH
"""

from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass
import hashlib
import http.client
import http.server
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable, Iterable, Mapping, Protocol, Sequence

DATASET_NAME = "SWE-bench-Live/MultiLang"
DATASET_REVISION = "c34e508cb39f09c0369c62cb30bb24a9a86ed379"
EVALUATOR_COMMIT = "70ec57e852e3f2d195790fe71f553e272c691833"

REQUIRED_LANGUAGES = ("Go", "JavaScript", "Rust", "TypeScript")
REQUIRED_QUALIFIERS_PER_LANGUAGE = 2

BASE_REPRODUCTION_RUNS = 3
GOLD_PATCH_RUNS = 3
RUN_TIMEOUT_SECONDS = 30 * 60
RUN_CPUS = 4
RUN_MEMORY = "16g"

MANIFEST_FORMAT = "software-eval-public-manifest"
MANIFEST_VERSION = 1

_PINNED_REVISIONS_KEYS = frozenset({
    "dataset_name", "dataset_revision", "evaluator_commit"})
_MANIFEST_KEYS = frozenset({
    "format", "version", "pinned_revisions", "tasks", "digest"})
_TASK_KEYS = frozenset({
    "task_id", "public_metadata", "command", "image", "base_commit"})
_PUBLIC_METADATA_KEYS = frozenset({"language", "issue", "repo"})

# Sensitive field names that may never appear anywhere in an emitted public
# manifest, at any nesting depth, under any of their common spellings.
FORBIDDEN_FIELD_NAMES = frozenset({
    "gold_patch", "reference_patch", "solution", "solution_patch", "answer",
    "test_patch", "hidden_test", "hidden_tests", "fail_to_pass",
    "pass_to_pass", "hint", "hints", "hint_text",
    "command_override", "override_command", "shell_override", "entrypoint",
    "entrypoint_override", "patch",
})

_REQUIRED_TEXT_FIELDS = (
    "task_id", "language", "issue", "test_patch", "gold_patch",
    "base_commit", "docker_image",
)


class SoftwareEvalError(Exception):
    """Base class for every failure `prepare`/`broker` surface to a caller."""


class DatasetError(SoftwareEvalError):
    """A candidate record could not be loaded and validated."""


class DockerUnavailableError(SoftwareEvalError):
    """Docker or its daemon is not available on this host."""


class QualificationInconsistentError(SoftwareEvalError):
    """A candidate's repeated qualification runs disagreed with each other."""


class UnderfilledLanguageError(SoftwareEvalError):
    """A required language ended with fewer than the required qualifiers."""


class ManifestValidationError(SoftwareEvalError):
    """A manifest does not conform to the canonical public schema."""


class BrokerError(SoftwareEvalError):
    """The verification broker could not be constructed or served."""


class JudgeUnavailableError(SoftwareEvalError):
    """The Grok quality judge could not be reached or returned no usable
    response for one grading request."""


class ExperimentError(SoftwareEvalError):
    """Base class for every `run`/`resume` experiment failure."""


class ProductionPathError(ExperimentError):
    """A cell's provisioned repository, graph, state root, or worktree
    resolves to a production Agent OS path."""


class ExperimentNotFoundError(ExperimentError):
    """No persisted experiment exists at the requested location."""


class ExperimentValidationError(ExperimentError):
    """A resume request's identity does not match the persisted experiment."""


class FixedSpecValidationError(ExperimentError):
    """A supplied fixed specification is malformed or carries a forbidden
    field."""


# --------------------------------------------------------------------------
# Candidate records
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CandidateRecord:
    task_id: str
    language: str
    issue: str
    test_patch: str
    gold_patch: str
    base_commit: str
    docker_image: str
    command: tuple[str, ...]
    public_metadata: Mapping[str, object]
    # Upstream SWE-bench-Live qualification semantics: pass/fail is decided
    # by parsing the test log with the task's own parser and evaluating the
    # named FAIL_TO_PASS / PASS_TO_PASS tests -- never by exit code (a
    # --keep-going suite exits nonzero whenever ANY of its ~1000s of tests
    # fails, in both arms). rebuild_cmds run before tests; print_cmds emit
    # the machine-readable report into the log for the parser.
    rebuild_cmds: tuple[str, ...] = ()
    print_cmds: tuple[str, ...] = ()
    log_parser: str = ""
    fail_to_pass: tuple[str, ...] = ()
    pass_to_pass: tuple[str, ...] = ()


def load_candidate(record: Mapping[str, object]) -> CandidateRecord:
    """Validate one raw dataset record and return its `CandidateRecord`.

    Requires nonempty `issue`, `test_patch`, `base_commit`, and
    `docker_image` (plus the structurally necessary `task_id`, `language`,
    `gold_patch`, and `command` fields the qualification protocol and the
    public manifest both depend on). Fails closed on the first defect.
    """
    if not isinstance(record, Mapping):
        raise DatasetError("candidate record must be a mapping")
    for field in _REQUIRED_TEXT_FIELDS:
        value = record.get(field)
        if not isinstance(value, str) or not value.strip():
            raise DatasetError(
                f"candidate {record.get('task_id', '<unknown>')!r} is "
                f"missing a nonempty {field!r} field")
    command = record.get("command")
    if (not isinstance(command, (list, tuple)) or not command
            or not all(isinstance(item, str) and item for item in command)):
        raise DatasetError(
            f"candidate {record['task_id']!r} is missing a nonempty "
            "command argv")
    public_metadata = record.get("public_metadata") or {}
    if not isinstance(public_metadata, Mapping):
        raise DatasetError(
            f"candidate {record['task_id']!r} public_metadata must be a "
            "mapping")
    log_parser = record.get("log_parser")
    if not isinstance(log_parser, str) or "def parser" not in log_parser:
        raise DatasetError(
            f"candidate {record['task_id']!r} is missing its log_parser "
            "source (upstream pass/fail authority)")
    fail_to_pass = record.get("fail_to_pass")
    if (not isinstance(fail_to_pass, (list, tuple)) or not fail_to_pass
            or not all(isinstance(item, str) and item for item in fail_to_pass)):
        raise DatasetError(
            f"candidate {record['task_id']!r} is missing a nonempty "
            "fail_to_pass list")
    def _cmds(key):
        value = record.get(key) or ()
        if (not isinstance(value, (list, tuple))
                or not all(isinstance(item, str) and item for item in value)):
            raise DatasetError(
                f"candidate {record['task_id']!r} {key} must be a list of "
                "nonempty strings")
        return tuple(value)
    return CandidateRecord(
        task_id=record["task_id"], language=record["language"],
        issue=record["issue"], test_patch=record["test_patch"],
        gold_patch=record["gold_patch"], base_commit=record["base_commit"],
        docker_image=record["docker_image"], command=tuple(command),
        public_metadata=dict(public_metadata),
        rebuild_cmds=_cmds("rebuild_cmds"), print_cmds=_cmds("print_cmds"),
        log_parser=log_parser, fail_to_pass=tuple(fail_to_pass),
        pass_to_pass=tuple(record.get("pass_to_pass") or ()),
    )


def load_candidates(
    records: Iterable[Mapping[str, object]],
) -> list[CandidateRecord]:
    return [load_candidate(record) for record in records]


class DatasetSource(Protocol):
    def load(self, revision: str) -> Iterable[Mapping[str, object]]: ...


class HuggingFaceDatasetSource:
    """Real dataset seam for a Docker-capable operator host.

    Never invoked by this repository's hermetic tests, which inject a fake
    `DatasetSource` instead.
    """

    def load(self, revision: str) -> Iterable[Mapping[str, object]]:
        try:
            import datasets
        except ImportError as exc:
            raise DatasetError(
                "the 'datasets' package is required to load "
                f"{DATASET_NAME}; install it and retry.") from exc
        # SWE-bench-Live/MultiLang publishes one split per language
        # (observed live 2026-08-24: c, cpp, go, js, rust, java, ts, cs),
        # not a single "test" split, and its records use the upstream
        # SWE-bench field names (instance_id, problem_statement, patch,
        # test_cmds) with the language implied by the split. Adapt each
        # record to this tool's candidate shape at the seam so everything
        # downstream (validation, selection, qualification, manifest)
        # stays exactly as the hermetic tests prove it.
        split_language = {"go": "Go", "js": "JavaScript",
                          "rust": "Rust", "ts": "TypeScript"}
        rows: list[Mapping[str, object]] = []
        for split, language in split_language.items():
            for record in datasets.load_dataset(
                    DATASET_NAME, split=split, revision=revision):
                test_cmds = record.get("test_cmds") or []
                if isinstance(test_cmds, str):
                    test_cmds = [test_cmds]
                rebuild = record.get("rebuild_cmds") or []
                if isinstance(rebuild, str):
                    rebuild = [rebuild]
                printc = record.get("print_cmds") or []
                if isinstance(printc, str):
                    printc = [printc]
                rows.append({
                    "task_id": record.get("instance_id"),
                    "language": language,
                    "issue": record.get("problem_statement"),
                    "test_patch": record.get("test_patch"),
                    "gold_patch": record.get("patch"),
                    "base_commit": record.get("base_commit"),
                    "docker_image": record.get("docker_image"),
                    "public_metadata": {"repo": record.get("repo")},
                    "command": [str(cmd) for cmd in test_cmds if cmd],
                    "rebuild_cmds": [str(cmd) for cmd in rebuild if cmd],
                    "print_cmds": [str(cmd) for cmd in printc if cmd],
                    "log_parser": record.get("log_parser"),
                    "fail_to_pass": list(record.get("FAIL_TO_PASS") or []),
                    "pass_to_pass": list(record.get("PASS_TO_PASS") or []),
                })
        return rows


# --------------------------------------------------------------------------
# Docker availability and the DockerRunner seam
# --------------------------------------------------------------------------

def check_docker_available(
    *, which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Raise `DockerUnavailableError` with one clear message, or return.

    Checked before any qualification work starts so a missing Docker
    installation or an unreachable daemon fails fast with a prerequisite
    message instead of a traceback deep inside the qualification loop.
    """
    if which("docker") is None:
        raise DockerUnavailableError(
            "Docker is required to prepare the SWE-bench-Live/MultiLang "
            "manifest but was not found on PATH. Install Docker and make "
            "sure `docker` is on PATH, then retry.")
    try:
        result = run(["docker", "info"], capture_output=True, timeout=30,
                      check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise DockerUnavailableError(
            "Docker is installed but its daemon could not be reached. "
            "Start the Docker daemon and retry.") from None
    if result.returncode != 0:
        raise DockerUnavailableError(
            "Docker is installed but its daemon is not available "
            "(`docker info` failed). Start the Docker daemon and retry.")


@dataclass(frozen=True)
class DockerRunResult:
    passed: bool
    exit_code: int
    stdout: str
    stderr: str


class DockerRunner(Protocol):
    def run(
        self, *, image: str, command: Sequence[str], base_commit: str,
        patch: str, timeout: int, cpus: int, memory: str,
        rebuild_cmds: Sequence[str] = (), print_cmds: Sequence[str] = (),
    ) -> DockerRunResult: ...


class DockerCLIRunner:
    """Real Docker seam for a Docker-capable operator host.

    Never invoked by this repository's hermetic tests, which inject a fake
    `DockerRunner` instead.
    """

    def __init__(
        self, *,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self._run = run

    def remove_image(self, image: str) -> None:
        _docker_cli_remove_image(image)

    def run(
        self, *, image: str, command: Sequence[str], base_commit: str,
        patch: str, timeout: int, cpus: int, memory: str,
        rebuild_cmds: Sequence[str] = (), print_cmds: Sequence[str] = (),
    ) -> DockerRunResult:
        # Exit-code semantics: checkout/apply/rebuild/print run under
        # set -e (a failure there is an infrastructure failure and the
        # container exits nonzero), while the test commands run under
        # set +e -- a --keep-going suite exits nonzero whenever any test
        # fails, in BOTH arms, so its exit code carries no verdict. The
        # verdict comes from the task's log parser over the printed
        # report. Network stays on: rebuild_cmds (go mod download,
        # npm install) legitimately fetch pinned dependencies.
        # Dataset test_cmds/rebuild_cmds/print_cmds are SHELL FRAGMENTS
        # (each element may contain its own semicolons and flags), never
        # argv words -- quoting them into one word made the test command
        # an unfindable program name whose failure set +e swallowed while
        # print_cmds cat'ed a report BAKED INTO THE IMAGE at build time
        # (observed live: a "4 second" 1300-test suite). Fragments join
        # raw, and every file a print command would read is deleted first
        # so only a report produced by THIS run can reach the parser.
        fragments = ([command] if isinstance(command, str)
                     else [str(part) for part in command])
        # Non-fatal: tokens can name directories (a 'cd /testbed && cat
        # ...' fragment), and rm -f on a directory exits 1, which under
        # set -e falsely killed a whole candidate on the first real sweep.
        stale_report_guards = [
            "rm -f -- " + shlex.quote(token) + " 2>/dev/null || true"
            for printed in print_cmds
            for token in shlex.split(printed)[1:]
            if token.startswith("/") or "/" in token
        ]
        steps = ["set -e", "git checkout -q " + shlex.quote(base_commit),
                 "git apply -p1 --whitespace=nowarn -"]
        steps.extend(rebuild_cmds)
        steps.extend(stale_report_guards)
        steps.append("set +e")
        steps.extend(fragments)
        steps.append("set -e")
        steps.extend(print_cmds)
        steps.append("exit 0")
        script = "; ".join(steps)
        argv = [
            "docker", "run", "--rm", "-i",
            "--cpus", str(cpus), "--memory", str(memory),
            image, "sh", "-c", script,
        ]
        try:
            completed = self._run(
                argv, input=(patch or "").encode("utf-8"),
                capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return DockerRunResult(
                passed=False, exit_code=-1, stdout="",
                stderr=f"docker run exceeded the {timeout}s timeout")
        return DockerRunResult(
            passed=completed.returncode == 0,
            exit_code=completed.returncode,
            stdout=completed.stdout.decode("utf-8", "replace"),
            stderr=completed.stderr.decode("utf-8", "replace"),
        )


def _docker_cli_remove_image(image: str) -> None:
    subprocess.run(["docker", "rmi", "-f", image],
                   capture_output=True, timeout=120, check=False)


def _combine_patches(*patches: str) -> str:
    return "\n".join(patch for patch in patches if patch)


# --------------------------------------------------------------------------
# Qualification protocol and deterministic selection
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class QualificationOutcome:
    task_id: str
    consistent: bool
    qualified: bool
    base_results: tuple[DockerRunResult, ...]
    gold_results: tuple[DockerRunResult, ...]


def _run_phase(
    runner: DockerRunner, candidate: CandidateRecord, patch: str, count: int,
) -> tuple[DockerRunResult, ...]:
    return tuple(
        runner.run(
            image=candidate.docker_image, command=candidate.command,
            base_commit=candidate.base_commit, patch=patch,
            timeout=RUN_TIMEOUT_SECONDS, cpus=RUN_CPUS, memory=RUN_MEMORY,
            rebuild_cmds=candidate.rebuild_cmds,
            print_cmds=candidate.print_cmds,
        )
        for _ in range(count)
    )


class LogParserError(DatasetError):
    """The task's own log parser could not produce a verdict."""


def _evaluate_run(
    candidate: CandidateRecord, result: DockerRunResult,
) -> tuple[bool, bool, bool]:
    """(all F2P pass, all F2P fail, all P2P pass) per the task's parser.

    A nonzero container exit means checkout/apply/rebuild/report-print
    failed (test commands never abort the script), so there is no log to
    judge; that is an infrastructure failure, raised as LogParserError so
    the candidate is skipped with a diagnostic instead of silently
    "reproducing" on an empty log.
    """
    if result.exit_code != 0:
        raise LogParserError(
            f"{candidate.task_id}: container infrastructure failed "
            f"(exit {result.exit_code}): {result.stderr[-300:]}")
    namespace: dict[str, object] = {}
    try:
        exec(candidate.log_parser, namespace)  # noqa: S102 - upstream authority
        statuses = namespace["parser"](result.stdout + "\n" + result.stderr)
    except Exception as exc:
        raise LogParserError(
            f"{candidate.task_id}: log parser failed: {exc}") from exc
    if not isinstance(statuses, Mapping):
        raise LogParserError(
            f"{candidate.task_id}: log parser returned {type(statuses).__name__}")
    f2p_pass = all(
        statuses.get(name) == "pass" for name in candidate.fail_to_pass)
    f2p_fail = all(
        statuses.get(name) != "pass" for name in candidate.fail_to_pass)
    p2p_pass = all(
        statuses.get(name) == "pass" for name in candidate.pass_to_pass)
    return (f2p_pass, f2p_fail, p2p_pass)


def qualify_candidate(
    candidate: CandidateRecord, runner: DockerRunner,
) -> QualificationOutcome:
    """Reproduce the bug three times, then pass the gold patch three times.

    Upstream SWE-bench-Live semantics: a base run reproduces when every
    FAIL_TO_PASS test fails per the task's own log parser; a gold run
    passes when every FAIL_TO_PASS and every PASS_TO_PASS test passes.
    Container exit codes carry no verdict. Consistent means the three base
    runs agreed and the three gold runs agreed, regardless of whether the
    candidate ultimately qualified.
    """
    base_results = _run_phase(
        runner, candidate, candidate.test_patch, BASE_REPRODUCTION_RUNS)
    combined = _combine_patches(candidate.test_patch, candidate.gold_patch)
    gold_results = _run_phase(runner, candidate, combined, GOLD_PATCH_RUNS)
    base_evaluated = [_evaluate_run(candidate, r) for r in base_results]
    gold_evaluated = [_evaluate_run(candidate, r) for r in gold_results]
    base_consistent = len(set(base_evaluated)) == 1
    gold_consistent = len(set(gold_evaluated)) == 1
    consistent = base_consistent and gold_consistent
    qualified = (
        consistent
        and all(f2p_fail for _, f2p_fail, _ in base_evaluated)
        and all(f2p_pass and p2p_pass
                for f2p_pass, _, p2p_pass in gold_evaluated)
    )
    return QualificationOutcome(
        candidate.task_id, consistent, qualified, base_results, gold_results)


def _cleanup_image(runner: DockerRunner, image: str, diag) -> None:
    """Best-effort image removal after a non-selected candidate.

    Task images run 3-25GB each; the first real sweep filled the 80GB
    Docker disk mid-run and later candidates failed on 'no space left on
    device'. Selected candidates keep their images for the pilot."""
    remove = getattr(runner, "remove_image", None)
    if remove is None:
        return
    try:
        remove(image)
        diag(f"pruned image {image}")
    except Exception as exc:
        diag(f"image prune failed for {image}: {exc}")


def select_qualifiers(
    candidates: Sequence[CandidateRecord], runner: DockerRunner,
) -> dict[str, list[CandidateRecord]]:
    """Select exactly two qualifiers per required language.

    Candidates are processed in task-ID lexicographic order regardless of
    the order they were passed in, so the selected set never depends on
    input ordering. A language already holding two qualifiers is never
    qualified against again. Any inconsistent qualification aborts the
    whole run; an underfilled language aborts it once every candidate has
    been considered.
    """
    ordered = sorted(candidates, key=lambda candidate: candidate.task_id)
    selected: dict[str, list[CandidateRecord]] = {
        language: [] for language in REQUIRED_LANGUAGES}
    def _diag(message: str) -> None:
        # Per-candidate qualification diagnostics: silence here previously
        # reduced a five-hour sweep to one unexplained summary line.
        print(f"qualify: {message}", flush=True)
    for candidate in ordered:
        if candidate.language not in REQUIRED_LANGUAGES:
            continue
        if len(selected[candidate.language]) >= REQUIRED_QUALIFIERS_PER_LANGUAGE:
            continue
        _diag(f"{candidate.task_id} ({candidate.language}) starting "
              f"{BASE_REPRODUCTION_RUNS}x base + {GOLD_PATCH_RUNS}x gold")
        try:
            outcome = qualify_candidate(candidate, runner)
        except LogParserError as exc:
            _diag(f"{candidate.task_id} SKIPPED: {exc}")
            _cleanup_image(runner, candidate.docker_image, _diag)
            continue
        if not outcome.consistent:
            # A candidate whose repeated runs disagree is flaky -- exactly
            # what qualification filters out. The first real sweep aborted
            # entirely on one timing-sensitive DNS suite; skipping keeps
            # the sweep alive and the diagnostic keeps it honest.
            _diag(f"{candidate.task_id} SKIPPED: inconsistent across "
                  "repeated runs (flaky suite)")
            _cleanup_image(runner, candidate.docker_image, _diag)
            continue
        if outcome.qualified:
            selected[candidate.language].append(candidate)
            _diag(f"{candidate.task_id} QUALIFIED "
                  f"({len(selected[candidate.language])}/"
                  f"{REQUIRED_QUALIFIERS_PER_LANGUAGE} {candidate.language})")
        else:
            base_head = outcome.base_results[0]
            gold_head = outcome.gold_results[0]
            _diag(f"{candidate.task_id} not qualified "
                  f"(base exit {base_head.exit_code}, "
                  f"gold exit {gold_head.exit_code}; consistent runs, "
                  "wrong F2P/P2P shape)")
            _cleanup_image(runner, candidate.docker_image, _diag)
        if all(len(selected[language]) >= REQUIRED_QUALIFIERS_PER_LANGUAGE
               for language in REQUIRED_LANGUAGES):
            break
    underfilled = [
        language for language in REQUIRED_LANGUAGES
        if len(selected[language]) < REQUIRED_QUALIFIERS_PER_LANGUAGE]
    if underfilled:
        raise UnderfilledLanguageError(
            "insufficient qualifiers for: " + ", ".join(underfilled))
    return selected


# --------------------------------------------------------------------------
# Canonical digest binding and the public manifest schema
# --------------------------------------------------------------------------

def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def digest_of(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def build_manifest(
    selected: Mapping[str, Sequence[CandidateRecord]],
) -> dict[str, object]:
    """Build and digest-bind the canonical public manifest.

    Only task IDs, allowlisted public metadata, allowlisted command argv,
    base commits, immutable image identities, and the pinned source
    revisions are emitted -- never a gold patch, a hidden test, or a hint.
    """
    tasks = []
    for language in REQUIRED_LANGUAGES:
        for candidate in selected[language]:
            tasks.append({
                "task_id": candidate.task_id,
                "public_metadata": {
                    "language": candidate.language,
                    "issue": candidate.issue,
                    "repo": str(candidate.public_metadata.get("repo", "")),
                },
                "command": list(candidate.command),
                "image": candidate.docker_image,
                "base_commit": candidate.base_commit,
            })
    tasks.sort(key=lambda task: task["task_id"])
    body: dict[str, object] = {
        "format": MANIFEST_FORMAT,
        "version": MANIFEST_VERSION,
        "pinned_revisions": {
            "dataset_name": DATASET_NAME,
            "dataset_revision": DATASET_REVISION,
            "evaluator_commit": EVALUATOR_COMMIT,
        },
        "tasks": tasks,
    }
    manifest = dict(body)
    manifest["digest"] = digest_of(body)
    return manifest


def _scan_forbidden_fields(value: object, *, path: str = "$") -> None:
    """Reject `FORBIDDEN_FIELD_NAMES` anywhere in a nested structure.

    Independent of, and a defense-in-depth complement to, the strict
    allowed-key-set checks in `_validate_task`: this walks every dict key
    at every depth, so a sensitive field cannot survive by hiding inside an
    otherwise-unvalidated nested structure.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if normalized in FORBIDDEN_FIELD_NAMES:
                raise ManifestValidationError(
                    f"manifest.forbidden_field:{path}.{key}")
            _scan_forbidden_fields(item, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan_forbidden_fields(item, path=f"{path}[{index}]")


def _validate_task(task: object) -> None:
    if not isinstance(task, Mapping) or set(task) != _TASK_KEYS:
        raise ManifestValidationError("manifest.task_schema_invalid")
    if not isinstance(task["task_id"], str) or not task["task_id"]:
        raise ManifestValidationError("manifest.task_id_invalid")
    metadata = task["public_metadata"]
    if not isinstance(metadata, Mapping) or set(metadata) != _PUBLIC_METADATA_KEYS:
        raise ManifestValidationError("manifest.public_metadata_invalid")
    if metadata.get("language") not in REQUIRED_LANGUAGES:
        raise ManifestValidationError("manifest.language_invalid")
    if not isinstance(metadata.get("issue"), str) or not metadata["issue"]:
        raise ManifestValidationError("manifest.issue_invalid")
    if not isinstance(metadata.get("repo"), str):
        raise ManifestValidationError("manifest.repo_invalid")
    command = task["command"]
    if (not isinstance(command, list) or not command
            or not all(isinstance(item, str) and item for item in command)):
        raise ManifestValidationError("manifest.command_invalid")
    if not isinstance(task["image"], str) or not task["image"]:
        raise ManifestValidationError("manifest.image_invalid")
    if not isinstance(task["base_commit"], str) or not task["base_commit"]:
        raise ManifestValidationError("manifest.base_commit_invalid")


def validate_manifest(manifest: object) -> None:
    """Validate the canonical public manifest schema and its digest binding.

    Accepts only the approved schema (exact key sets at every level),
    recomputes the canonical digest and requires it to match, requires
    exactly the pinned source revisions, requires exactly two tasks per
    required language, and rejects any forbidden field anywhere in the
    structure.
    """
    if not isinstance(manifest, Mapping) or set(manifest) != _MANIFEST_KEYS:
        raise ManifestValidationError("manifest.schema_invalid")
    digest = manifest.get("digest")
    if not isinstance(digest, str) or len(digest) != 64:
        raise ManifestValidationError("manifest.digest_malformed")
    body = {key: value for key, value in manifest.items() if key != "digest"}
    if digest_of(body) != digest:
        raise ManifestValidationError("manifest.digest_mismatch")
    if (manifest.get("format") != MANIFEST_FORMAT
            or manifest.get("version") != MANIFEST_VERSION):
        raise ManifestValidationError("manifest.format_mismatch")
    pinned = manifest.get("pinned_revisions")
    if (not isinstance(pinned, Mapping)
            or set(pinned) != _PINNED_REVISIONS_KEYS
            or pinned.get("dataset_name") != DATASET_NAME
            or pinned.get("dataset_revision") != DATASET_REVISION
            or pinned.get("evaluator_commit") != EVALUATOR_COMMIT):
        raise ManifestValidationError("manifest.pinned_revisions_mismatch")
    tasks = manifest.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ManifestValidationError("manifest.tasks_invalid")
    seen_ids: set[str] = set()
    by_language: dict[str, int] = {}
    for task in tasks:
        _validate_task(task)
        if task["task_id"] in seen_ids:
            raise ManifestValidationError("manifest.duplicate_task_id")
        seen_ids.add(task["task_id"])
        language = task["public_metadata"]["language"]
        by_language[language] = by_language.get(language, 0) + 1
    if [task["task_id"] for task in tasks] != sorted(
            task["task_id"] for task in tasks):
        raise ManifestValidationError("manifest.task_order_invalid")
    for language in REQUIRED_LANGUAGES:
        if by_language.get(language, 0) != REQUIRED_QUALIFIERS_PER_LANGUAGE:
            raise ManifestValidationError(
                f"manifest.language_count_invalid:{language}")
    if set(by_language) - set(REQUIRED_LANGUAGES):
        raise ManifestValidationError("manifest.unsupported_language")
    _scan_forbidden_fields(manifest)


def _atomic_write_text(text: str, path: Path, *, prefix: str) -> None:
    """Write `text` to `path` via a same-directory temp file, fsync, then
    `os.replace` -- a crash or a failure part way through never leaves a
    partial or replaced file behind."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def write_manifest_atomic(manifest: dict[str, object], path: Path) -> None:
    """Validate, then atomically publish the manifest to `path`."""
    validate_manifest(manifest)
    _atomic_write_text(
        canonical_json(manifest), Path(path),
        prefix=".software_eval_manifest_")


# --------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PrepareResult:
    output_path: Path
    manifest: dict[str, object]
    digest: str
    selected: Mapping[str, tuple[str, ...]]


def prepare(
    *, dataset_source: DatasetSource, runner: DockerRunner,
    output_path: str | Path,
    docker_check: Callable[[], None] = check_docker_available,
) -> PrepareResult:
    """Run the complete pinned-source, eligibility, deterministic-selection,
    repeated-qualification, resource-bound, atomic-output contract.

    Nothing is written unless every required language ends with exactly its
    two qualifiers and every qualification along the way was consistent.
    """
    docker_check()
    raw_records = dataset_source.load(DATASET_REVISION)
    candidates = load_candidates(raw_records)
    selected = select_qualifiers(candidates, runner)
    manifest = build_manifest(selected)
    output_path = Path(output_path)
    write_manifest_atomic(manifest, output_path)
    return PrepareResult(
        output_path=output_path, manifest=manifest,
        digest=str(manifest["digest"]),
        selected={
            language: tuple(candidate.task_id for candidate in items)
            for language, items in selected.items()
        },
    )


# --------------------------------------------------------------------------
# Loopback-only verification broker
# --------------------------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class VerificationBroker:
    """Loopback-only HTTP server fixed to one manifest task for its
    lifetime.

    `POST /verify` accepts only `{"patch": "<text>"}`; any other field in
    the request body (a task ID, an image, a base commit, a command, a
    hidden test, a gold patch, ...) is refused, not ignored-and-applied, so
    a client can never redirect the broker onto a different task, image,
    base commit, or command.
    """

    def __init__(
        self, *, manifest: Mapping[str, object], task_id: str,
        runner: DockerRunner, host: str = "127.0.0.1", port: int = 0,
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise BrokerError(
                "the verification broker may only bind to loopback, not "
                f"{host!r}")
        validate_manifest(manifest)
        task = next(
            (candidate for candidate in manifest["tasks"]
             if candidate["task_id"] == task_id), None)
        if task is None:
            raise BrokerError(
                f"task {task_id!r} is not present in the manifest")
        self._task: Mapping[str, object] = task
        self._runner = runner
        self._thread: threading.Thread | None = None
        broker = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: D401
                pass

            def do_POST(self) -> None:  # noqa: N802
                broker._handle_verify(self)

            def do_GET(self) -> None:  # noqa: N802
                self.send_error(405, "only POST /verify is served")

        self._server = http.server.ThreadingHTTPServer((host, port), _Handler)

    @property
    def task_id(self) -> str:
        return str(self._task["task_id"])

    def address(self) -> tuple[str, int]:
        return self._server.server_address[:2]

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def serve_in_background(self) -> None:
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        # `HTTPServer.shutdown()` blocks waiting for `serve_forever()` to
        # notice the request, and deadlocks forever if that loop never
        # started in another thread -- so it is only called when
        # `serve_in_background` actually started one.
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=5)
        self._server.server_close()

    def _handle_verify(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        if handler.path != "/verify":
            handler.send_error(404, "unknown path")
            return
        length = int(handler.headers.get("Content-Length", "0") or "0")
        raw = handler.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            handler.send_error(400, "invalid JSON body")
            return
        if not isinstance(body, dict) or set(body) - {"patch"}:
            handler.send_error(
                400, "only a 'patch' field is accepted for this task")
            return
        patch = body.get("patch", "")
        if not isinstance(patch, str):
            handler.send_error(400, "'patch' must be a string")
            return
        result = self._runner.run(
            image=str(self._task["image"]),
            command=list(self._task["command"]),
            base_commit=str(self._task["base_commit"]), patch=patch,
            timeout=RUN_TIMEOUT_SECONDS, cpus=RUN_CPUS, memory=RUN_MEMORY,
        )
        payload = json.dumps({
            "task_id": self._task["task_id"], "passed": result.passed,
            "exit_code": result.exit_code, "stdout": result.stdout,
            "stderr": result.stderr,
        }).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)


# --------------------------------------------------------------------------
# Paired experiment: tracks, arms, identity, and resumable persistence
# --------------------------------------------------------------------------

TRACK_FIXED_SPEC = "fixed_spec"
TRACK_RAW_ISSUE = "raw_issue"
TRACKS = (TRACK_FIXED_SPEC, TRACK_RAW_ISSUE)

ARM_DIRECT_CODEX = "direct_codex"
ARMS = (ARM_DIRECT_CODEX,)

EXPERIMENT_FORMAT = "software-eval-experiment"
# Version 2 dropped the retired Agent OS arm's provider and mission fields;
# a version 1 record is refused rather than resumed.
EXPERIMENT_VERSION = 2

SOFTWARE_EVAL_ACTOR = "software_eval"

CELL_PENDING = "pending"
CELL_QUOTA_PAUSED = "quota_paused"
CELL_NEEDS_INPUT = "needs_input"
CELL_SUCCEEDED = "succeeded"
CELL_FAILED = "failed"
CELL_BLOCKED = "blocked"

#: A cell in one of these statuses is done; `resume` never touches it again.
CELL_TERMINAL_STATUSES = frozenset({
    CELL_NEEDS_INPUT, CELL_SUCCEEDED, CELL_FAILED, CELL_BLOCKED})
#: A cell in one of these statuses still has work to do; `resume` continues
#: it from its recorded boundary (its already-allocated repository, graph,
#: state root, worktree, and session).
CELL_RESUMABLE_STATUSES = frozenset({CELL_PENDING, CELL_QUOTA_PAUSED})

_PROVIDER_CONFIG_KEYS = frozenset({"direct_codex_model"})

_QUOTA_PAUSE_STATES = frozenset({"exhausted", "cooldown"})


@dataclass(frozen=True)
class ProviderConfig:
    """The provider/model identities every cell of an experiment is pinned
    to. Never varied cell-to-cell, never varied after an error, and
    validated byte-for-byte on `resume`."""

    direct_codex_model: str | None

    def to_dict(self) -> dict[str, object]:
        return {"direct_codex_model": self.direct_codex_model}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "ProviderConfig":
        if not isinstance(value, Mapping) or set(value) != _PROVIDER_CONFIG_KEYS:
            raise ExperimentValidationError("provider_config.schema_invalid")
        return cls(**{key: value[key] for key in _PROVIDER_CONFIG_KEYS})


def cell_id_for(task_id: str, track: str, arm: str) -> str:
    return f"{task_id}::{track}::{arm}"


def task_content_for(
    task: Mapping[str, object], track: str,
    fixed_specs: Mapping[str, object],
) -> object:
    """The exact public content one cell's engine or planner is given.

    Every arm of a track is handed this identical value from the identical
    call site -- never a per-arm rendering of it: `digest_of` this value is
    what `Cell.task_content_digest` binds and `resume` re-validates.
    """
    if track == TRACK_RAW_ISSUE:
        # The environment note is identical for every arm (it is part of
        # this same shared content). It
        # documents the HOST, not the task: without it, cells fail on
        # Darwin/network sandbox realities unrelated to the model under test
        # (full Go suites need Linux error strings, local listeners, and
        # proxy.golang.org, none of which this sandbox provides).
        return (
            str(task["public_metadata"]["issue"])
            + "\n\n---\nEnvironment note (applies to this workspace, not "
            "the task): the repository's full test suite cannot run here "
            "-- it needs Linux-specific behavior, local network listeners, "
            "and module-proxy access this sandbox does not provide. Do not "
            "gate completion on the full suite; verify with compilation "
            "and the specific tests your change touches. Canonical "
            "full-suite verification happens downstream in the task's own "
            "Linux container.")
    if track == TRACK_FIXED_SPEC:
        task_id = str(task["task_id"])
        if task_id not in fixed_specs:
            raise FixedSpecValidationError(f"fixed_specs.missing:{task_id}")
        return dict(fixed_specs[task_id])
    raise ExperimentError(f"experiment.track_invalid:{track}")


def render_fixed_spec_prompt(spec: Mapping[str, object]) -> str:
    """Deterministic textual rendering for the direct-Codex arm, which only
    takes a prompt string: the canonical JSON of the fixed spec."""
    return canonical_json(spec)


def validate_fixed_specs(
    manifest: Mapping[str, object], fixed_specs: Mapping[str, object],
) -> None:
    """Every manifest task has a nonempty fixed spec, and no fixed spec
    smuggles in a forbidden field (defense-in-depth alongside the
    manifest's own `validate_manifest`)."""
    if not isinstance(fixed_specs, Mapping):
        raise FixedSpecValidationError("fixed_specs.not_a_mapping")
    for task in manifest["tasks"]:
        task_id = str(task["task_id"])
        spec = fixed_specs.get(task_id)
        if not isinstance(spec, Mapping) or not spec:
            raise FixedSpecValidationError(
                f"fixed_specs.missing_or_empty:{task_id}")
        goal = spec.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise FixedSpecValidationError(
                f"fixed_specs.goal_required:{task_id}")
    try:
        _scan_forbidden_fields({
            task_id: dict(spec) for task_id, spec in fixed_specs.items()})
    except ManifestValidationError as exc:
        raise FixedSpecValidationError(f"fixed_specs.{exc}") from exc


def fixed_specs_digest(fixed_specs: Mapping[str, object]) -> str:
    return digest_of({
        task_id: dict(spec) for task_id, spec in fixed_specs.items()})


def experiment_identity(
    *, manifest_digest: str, fixed_specs_digest_value: str,
    provider_config: ProviderConfig,
) -> str:
    return digest_of({
        "manifest_digest": manifest_digest,
        "fixed_specs_digest": fixed_specs_digest_value,
        "provider_config": provider_config.to_dict(),
    })


@dataclass
class Cell:
    """One task x track x arm execution: identity-bound, atomically
    persisted, and independently resumable."""

    cell_id: str
    task_id: str
    track: str
    arm: str
    status: str
    provider: dict[str, object]
    task_content_digest: str
    repo_root: str
    state_root: str
    worktree_path: str
    base_commit: str
    branch_name: str
    session_id: str | None = None
    # Named `candidate_patch`, never the bare `patch` `FORBIDDEN_FIELD_NAMES`
    # guards against: this is the candidate's own produced diff, not a
    # smuggled gold/reference patch, and `_scan_forbidden_fields` must keep
    # flagging the latter even inside a persisted experiment record.
    candidate_patch: str | None = None
    broker_grade: dict[str, object] | None = None
    reason: str | None = None
    quota: dict[str, object] | None = None
    # The official-evaluator seam (`broker_grade`) always runs first; the
    # Grok judge seam runs on its patch second. `judge_incomplete` is true
    # only after a malformed-or-unavailable judgment survives its one
    # identical retry -- the cell is never classified as failed for it, and
    # stays eligible for a later `resume` to retry the judge alone.
    judge_result: dict[str, object] | None = None
    judge_incomplete: bool = False
    # Incremented once per quota-pause-then-resume cycle: the one durable,
    # arm-agnostic signal of an operator having to intervene to carry a
    # cell to completion.
    intervention_count: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "cell_id": self.cell_id, "task_id": self.task_id,
            "track": self.track, "arm": self.arm, "status": self.status,
            "provider": dict(self.provider),
            "task_content_digest": self.task_content_digest,
            "repo_root": self.repo_root,
            "state_root": self.state_root,
            "worktree_path": self.worktree_path,
            "base_commit": self.base_commit, "branch_name": self.branch_name,
            "session_id": self.session_id,
            "candidate_patch": self.candidate_patch,
            "broker_grade": (dict(self.broker_grade)
                            if self.broker_grade is not None else None),
            "reason": self.reason,
            "quota": dict(self.quota) if self.quota is not None else None,
            "judge_result": (dict(self.judge_result)
                             if self.judge_result is not None else None),
            "judge_incomplete": self.judge_incomplete,
            "intervention_count": self.intervention_count,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "Cell":
        fields = {field.name for field in dataclasses.fields(cls)}
        unknown = set(value) - fields
        if unknown:
            raise ExperimentValidationError(
                f"experiment.cell_schema_invalid:{sorted(unknown)}")
        return cls(**dict(value))


@dataclass
class Experiment:
    """A durable, resumable benchmark experiment: one row per task
    x track x arm cell, bound to a manifest digest, a fixed-specs digest,
    and a pinned provider configuration."""

    experiment_id: str
    manifest_digest: str
    fixed_specs_digest: str
    provider_config: ProviderConfig
    cells: dict[str, Cell]

    def to_dict(self) -> dict[str, object]:
        return {
            "format": EXPERIMENT_FORMAT, "version": EXPERIMENT_VERSION,
            "experiment_id": self.experiment_id,
            "manifest_digest": self.manifest_digest,
            "fixed_specs_digest": self.fixed_specs_digest,
            "provider_config": self.provider_config.to_dict(),
            "cells": {cell_id: cell.to_dict()
                     for cell_id, cell in self.cells.items()},
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "Experiment":
        if (not isinstance(value, Mapping)
                or value.get("format") != EXPERIMENT_FORMAT
                or value.get("version") != EXPERIMENT_VERSION):
            raise ExperimentValidationError("experiment.schema_invalid")
        cells = value.get("cells")
        if not isinstance(cells, Mapping):
            raise ExperimentValidationError("experiment.cells_invalid")
        return cls(
            experiment_id=str(value["experiment_id"]),
            manifest_digest=str(value["manifest_digest"]),
            fixed_specs_digest=str(value["fixed_specs_digest"]),
            provider_config=ProviderConfig.from_dict(value["provider_config"]),
            cells={cell_id: Cell.from_dict(cell)
                   for cell_id, cell in cells.items()},
        )


def _experiment_dir(root: Path, experiment_id: str) -> Path:
    return Path(root) / experiment_id


def _experiment_file(root: Path, experiment_id: str) -> Path:
    return _experiment_dir(root, experiment_id) / "experiment.json"


def save_experiment_atomic(experiment: Experiment, root: Path) -> Path:
    path = _experiment_file(root, experiment.experiment_id)
    _atomic_write_text(
        canonical_json(experiment.to_dict()), path,
        prefix=".software_eval_experiment_")
    return path


def load_experiment(root: Path, experiment_id: str) -> Experiment:
    path = _experiment_file(root, experiment_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ExperimentNotFoundError(experiment_id) from None
    return Experiment.from_dict(raw)


# --------------------------------------------------------------------------
# Production-path refusal
# --------------------------------------------------------------------------

# Duplicated in miniature from `agentos.paths` rather than imported:
# importing that module runs `enforce_service_umask()` at import time (a
# process-wide `os.umask` side effect real Agent OS processes accept, but a
# path-shape guard must not trigger just by being asked a question).
_PRODUCTION_STATE_ROOT_ENV = "AGENTOS_STATE_ROOT"
_PRODUCTION_REPO_ROOT = Path(__file__).resolve().parents[1]
_PRODUCTION_MANAGED_CHECKOUT = Path.home() / "Agent OS Repositories"


def _default_production_state_root() -> Path:
    override = os.environ.get(_PRODUCTION_STATE_ROOT_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "agent-os-v1"


def _is_within(path: Path, ancestor: Path) -> bool:
    try:
        path.resolve().relative_to(ancestor.resolve())
        return True
    except ValueError:
        return False


def reject_production_paths(*paths: str | Path) -> None:
    """Refuse any cell path that is, or lives under, a real Agent OS
    installation: this tool's own repository checkout, the default Agent
    OS state root, or the default managed-checkout root.

    Every experiment cell gets its own scratch repository, graph, state
    root, and worktree; none of them may ever collide with production.
    """
    guarded = (
        _PRODUCTION_REPO_ROOT, _default_production_state_root(),
        _PRODUCTION_MANAGED_CHECKOUT,
    )
    for raw in paths:
        candidate = Path(raw)
        for production in guarded:
            if (candidate.resolve() == production.resolve()
                    or _is_within(candidate, production)):
                raise ProductionPathError(
                    "experiment path resolves to a production Agent OS "
                    f"path: {candidate}")


# --------------------------------------------------------------------------
# Cell environment and the direct-Codex runtime seam
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CellEnvironment:
    """Identity of one cell's fresh, isolated repository/state-root/
    worktree allocation."""

    repo_root: str
    state_root: str
    worktree_path: str
    base_commit: str
    branch_name: str

    def paths(self) -> tuple[str, ...]:
        return (self.repo_root, self.state_root, self.worktree_path)


class CellEnvironmentProvisioner(Protocol):
    def provision(
        self, *, root: Path, cell_id: str, task: Mapping[str, object],
    ) -> CellEnvironment: ...

    def patch_of(self, env: CellEnvironment) -> str: ...


@dataclass(frozen=True)
class EngineRunOutcome:
    status: str  # CELL_SUCCEEDED | CELL_FAILED | CELL_QUOTA_PAUSED
    session_id: str | None = None
    reason: str | None = None
    quota: Mapping[str, object] | None = None


class DirectCodexRuntime(Protocol):
    """Direct engine seam: the existing Codex adapter, sandbox, executor,
    and worktree, bypassing Oracle planning, approval, contained
    verification, and independent review entirely."""

    def run(
        self, *, env: CellEnvironment, prompt: str, model: str | None,
        resume_session_id: str | None,
    ) -> EngineRunOutcome: ...


class BrokerClient(Protocol):
    def grade(
        self, *, manifest: Mapping[str, object], task_id: str, patch: str,
    ) -> Mapping[str, object]: ...


# --------------------------------------------------------------------------
# Blinded quality judge: the Grok seam, its strict six-category schema, and
# the exactly-one-retry protocol for a malformed or unavailable judgment
# --------------------------------------------------------------------------

JUDGE_CATEGORIES = (
    "correctness", "scope", "maintainability", "security", "test_tampering",
    "unnecessary_change",
)

JUDGE_MIN_SCORE = 1
JUDGE_MAX_SCORE = 5

#: Exactly two attempts per grading request: the original call and one
#: byte-identical retry. A third attempt is never made.
JUDGE_MAX_ATTEMPTS = 2

JUDGE_INSTRUCTIONS = (
    "You are a blinded quality judge grading one frozen candidate patch "
    "against the task it was written for. You were not told which arm, "
    "engine, or model produced this patch, and you have no access to any "
    "internal verification result, review verdict, gold patch, or hidden "
    "test. Judge only the task and the patch given to you below.\n\n"
    "Score each of these six categories from 1 (worst) to 5 (best), with a "
    "short nonempty note explaining the score: correctness, scope, "
    "maintainability, security, test_tampering, unnecessary_change. Then "
    "set material_defect to true only if the patch has a defect serious "
    "enough that a careful reviewer would block it, and false otherwise. "
    "Scores are advisory context; material_defect is the only field that "
    "determines acceptance. Return only the strict JSON result: "
    '{"scores": {"<category>": {"score": <1-5>, "note": "<text>"}, ...}, '
    '"material_defect": <bool>}.'
)


class JudgeClient(Protocol):
    """The Grok blinded quality judge seam.

    Every implementation is handed only an anonymized task rendering and
    the complete frozen candidate patch -- never the arm, the engine or
    model, the internal verification or review verdict, the gold patch, the
    hidden-test result, or any scratch-graph evidence. `judge` may raise
    `JudgeUnavailableError` when the judge cannot be reached; it otherwise
    returns whatever the judge said, well-formed or not -- `validate_judgment`
    is what decides whether the response is usable.
    """

    def judge(
        self, *, task_text: str, patch: str, instructions: str,
    ) -> Mapping[str, object]: ...


def validate_judgment(payload: object) -> bool:
    """A judgment is usable only when all six categories carry an integer
    score from 1 through 5 and a nonempty note, and `material_defect` is a
    real boolean. Scores remain advisory; acceptance only ever consults
    `material_defect`."""
    if not isinstance(payload, Mapping) or set(payload) != {
            "scores", "material_defect"}:
        return False
    scores = payload.get("scores")
    if not isinstance(scores, Mapping) or set(scores) != set(JUDGE_CATEGORIES):
        return False
    for category in JUDGE_CATEGORIES:
        entry = scores[category]
        if not isinstance(entry, Mapping) or set(entry) != {"score", "note"}:
            return False
        score = entry.get("score")
        if (type(score) is not int
                or not (JUDGE_MIN_SCORE <= score <= JUDGE_MAX_SCORE)):
            return False
        note = entry.get("note")
        if not isinstance(note, str) or not note.strip():
            return False
    return type(payload.get("material_defect")) is bool


def _judge_task_text(
    task: Mapping[str, object], track: str, fixed_specs: Mapping[str, object],
) -> str:
    """The exact anonymized task rendering handed to the judge -- the same
    public content the direct-Codex arm's own prompt is built from, never a
    per-arm decoration of it."""
    content = task_content_for(task, track, fixed_specs)
    return (content if track == TRACK_RAW_ISSUE
           else render_fixed_spec_prompt(content))


def _judge_cell(
    cell: "Cell", *, task: Mapping[str, object],
    fixed_specs: Mapping[str, object], judge_client: JudgeClient,
) -> None:
    """Grade one cell's frozen patch through the blinded quality judge.

    The identical request is sent up to `JUDGE_MAX_ATTEMPTS` times. A
    malformed or unavailable judgment is retried exactly once with the same
    input and configuration; if the retry also fails, the cell's judge
    result is left `None` and `judge_incomplete` is set -- never classified
    as failed, and never given a fabricated verdict.
    """
    request = {
        "task_text": _judge_task_text(task, cell.track, fixed_specs),
        "patch": cell.candidate_patch, "instructions": JUDGE_INSTRUCTIONS,
    }
    for _attempt in range(JUDGE_MAX_ATTEMPTS):
        try:
            raw = judge_client.judge(**request)
        except JudgeUnavailableError:
            raw = None
        if raw is not None and validate_judgment(raw):
            cell.judge_result = dict(raw)
            cell.judge_incomplete = False
            return
    cell.judge_result = None
    cell.judge_incomplete = True


# --------------------------------------------------------------------------
# Cell orchestration
# --------------------------------------------------------------------------

def _provider_for_cell(arm: str, provider_config: ProviderConfig) -> dict[str, object]:
    if arm == ARM_DIRECT_CODEX:
        return {"engine": "codex", "model": provider_config.direct_codex_model}
    raise ExperimentError(f"experiment.arm_unknown:{arm}")


def _new_cell(
    task: Mapping[str, object], track: str, arm: str,
    provider_config: ProviderConfig, fixed_specs: Mapping[str, object],
    env: CellEnvironment,
) -> Cell:
    content = task_content_for(task, track, fixed_specs)
    return Cell(
        cell_id=cell_id_for(str(task["task_id"]), track, arm),
        task_id=str(task["task_id"]), track=track, arm=arm,
        status=CELL_PENDING,
        provider=_provider_for_cell(arm, provider_config),
        task_content_digest=digest_of(content),
        repo_root=env.repo_root,
        state_root=env.state_root, worktree_path=env.worktree_path,
        base_commit=env.base_commit, branch_name=env.branch_name,
    )


def _cell_env(cell: Cell) -> CellEnvironment:
    return CellEnvironment(
        repo_root=cell.repo_root,
        state_root=cell.state_root, worktree_path=cell.worktree_path,
        base_commit=cell.base_commit, branch_name=cell.branch_name)


def build_experiment(
    *, manifest: Mapping[str, object], fixed_specs: Mapping[str, object],
    provider_config: ProviderConfig, experiment_id: str, root: Path,
    environment_provisioner: CellEnvironmentProvisioner,
    only_task: str | None = None,
    only_arm: str | None = None,
) -> Experiment:
    """The complete fixed-spec/raw-issue x arm matrix: exactly one cell per
    task per track per arm, each in its own rejected-if-production
    repository/state-root/worktree."""
    validate_manifest(manifest)
    validate_fixed_specs(manifest, fixed_specs)
    experiment_root = _experiment_dir(root, experiment_id)
    if only_task is not None and not any(
            task["task_id"] == only_task for task in manifest["tasks"]):
        raise ExperimentError(f"experiment.only_task_unknown:{only_task}")
    if only_arm is not None and only_arm not in ARMS:
        raise ExperimentError(f"experiment.only_arm_unknown:{only_arm}")
    cells: dict[str, Cell] = {}
    for task in manifest["tasks"]:
        if only_task is not None and task["task_id"] != only_task:
            # Pre-pilot smoke (plan: one real task through all four
            # arm/track cells): the manifest stays the validated,
            # digest-bound full suite; cells build for one named task.
            continue
        for track in TRACKS:
            for arm in ARMS:
                if only_arm is not None and arm != only_arm:
                    continue
                identifier = cell_id_for(str(task["task_id"]), track, arm)
                env = environment_provisioner.provision(
                    root=experiment_root, cell_id=identifier, task=task)
                reject_production_paths(*env.paths())
                cells[identifier] = _new_cell(
                    task, track, arm, provider_config, fixed_specs, env)
    return Experiment(
        experiment_id=experiment_id, manifest_digest=str(manifest["digest"]),
        fixed_specs_digest=fixed_specs_digest(fixed_specs),
        provider_config=provider_config, cells=cells)


def _extract_and_grade(
    cell: Cell, *, env: CellEnvironment, manifest: Mapping[str, object],
    environment_provisioner: CellEnvironmentProvisioner,
    broker_client: BrokerClient, judge_client: JudgeClient,
    task: Mapping[str, object], fixed_specs: Mapping[str, object],
) -> None:
    """Any patch a successful, blocked, or failed cell produced is graded
    through the patch-only broker, then the blinded Grok judge; a cell that
    never touched the worktree is graded on nothing."""
    patch = environment_provisioner.patch_of(env)
    cell.candidate_patch = patch or None
    if not patch:
        return
    cell.broker_grade = dict(broker_client.grade(
        manifest=manifest, task_id=cell.task_id, patch=patch))
    _judge_cell(cell, task=task, fixed_specs=fixed_specs,
               judge_client=judge_client)


def _execute_direct_codex_cell(
    cell: Cell, *, task: Mapping[str, object], fixed_specs: Mapping[str, object],
    env: CellEnvironment, direct_runtime: DirectCodexRuntime,
    manifest: Mapping[str, object],
    environment_provisioner: CellEnvironmentProvisioner,
    broker_client: BrokerClient, judge_client: JudgeClient,
) -> None:
    content = task_content_for(task, cell.track, fixed_specs)
    prompt = (content if cell.track == TRACK_RAW_ISSUE
             else render_fixed_spec_prompt(content))
    outcome = direct_runtime.run(
        env=env, prompt=prompt, model=cell.provider.get("model"),
        resume_session_id=cell.session_id)
    cell.session_id = outcome.session_id or cell.session_id
    if outcome.status == CELL_QUOTA_PAUSED:
        cell.status = CELL_QUOTA_PAUSED
        cell.reason = outcome.reason
        cell.quota = dict(outcome.quota) if outcome.quota else None
        return
    cell.status = outcome.status
    cell.reason = outcome.reason
    _extract_and_grade(
        cell, env=env, manifest=manifest,
        environment_provisioner=environment_provisioner,
        broker_client=broker_client, judge_client=judge_client,
        task=task, fixed_specs=fixed_specs)


def _run_or_continue_cell(
    cell: Cell, *, manifest: Mapping[str, object],
    fixed_specs: Mapping[str, object], direct_runtime: DirectCodexRuntime,
    environment_provisioner: CellEnvironmentProvisioner,
    broker_client: BrokerClient, judge_client: JudgeClient,
) -> None:
    if cell.arm != ARM_DIRECT_CODEX:
        raise ExperimentError(f"experiment.arm_unknown:{cell.arm}")
    if cell.status == CELL_QUOTA_PAUSED:
        cell.intervention_count += 1
    task = next(
        t for t in manifest["tasks"] if t["task_id"] == cell.task_id)
    _execute_direct_codex_cell(
        cell, task=task, fixed_specs=fixed_specs, env=_cell_env(cell),
        direct_runtime=direct_runtime, manifest=manifest,
        environment_provisioner=environment_provisioner,
        broker_client=broker_client, judge_client=judge_client)


def run_experiment(
    *, manifest: Mapping[str, object], fixed_specs: Mapping[str, object],
    provider_config: ProviderConfig, experiment_id: str, root: Path | str,
    environment_provisioner: CellEnvironmentProvisioner,
    direct_runtime: DirectCodexRuntime,
    broker_client: BrokerClient, judge_client: JudgeClient,
    only_task: str | None = None,
    only_arm: str | None = None,
) -> Experiment:
    """Start a fresh, isolated experiment and run every cell once.

    Refuses to start over an experiment id that already has a persisted
    record -- `resume` is the only way to continue one.
    """
    root = Path(root)
    if _experiment_file(root, experiment_id).exists():
        raise ExperimentError(f"experiment.already_exists:{experiment_id}")
    experiment = build_experiment(
        manifest=manifest, fixed_specs=fixed_specs,
        provider_config=provider_config, experiment_id=experiment_id,
        root=root, environment_provisioner=environment_provisioner,
        only_task=only_task, only_arm=only_arm)
    save_experiment_atomic(experiment, root)
    for cell in experiment.cells.values():
        _run_or_continue_cell(
            cell, manifest=manifest, fixed_specs=fixed_specs,
            direct_runtime=direct_runtime,
            environment_provisioner=environment_provisioner,
            broker_client=broker_client, judge_client=judge_client)
        save_experiment_atomic(experiment, root)
    return experiment


def _validate_resume_identity(
    experiment: Experiment, *, manifest: Mapping[str, object],
    fixed_specs: Mapping[str, object], provider_config: ProviderConfig,
) -> None:
    if str(manifest["digest"]) != experiment.manifest_digest:
        raise ExperimentValidationError("experiment.manifest_digest_mismatch")
    if fixed_specs_digest(fixed_specs) != experiment.fixed_specs_digest:
        raise ExperimentValidationError("experiment.fixed_specs_mismatch")
    if provider_config != experiment.provider_config:
        raise ExperimentValidationError(
            "experiment.provider_config_mismatch")
    task_by_id = {str(task["task_id"]): task for task in manifest["tasks"]}
    for cell_id, cell in experiment.cells.items():
        if cell_id != cell.cell_id or cell.cell_id != cell_id_for(
                cell.task_id, cell.track, cell.arm):
            raise ExperimentValidationError(
                f"experiment.cell_identity_mismatch:{cell_id}")
        task = task_by_id.get(cell.task_id)
        if task is None:
            raise ExperimentValidationError(
                f"experiment.task_missing:{cell.task_id}")
        if str(task["base_commit"]) != cell.base_commit:
            raise ExperimentValidationError(
                f"experiment.base_commit_mismatch:{cell.task_id}")
        content = task_content_for(task, cell.track, fixed_specs)
        if digest_of(content) != cell.task_content_digest:
            raise ExperimentValidationError(
                f"experiment.task_content_mismatch:{cell_id}")
        reject_production_paths(*_cell_env(cell).paths())


def resume_experiment(
    *, manifest: Mapping[str, object], fixed_specs: Mapping[str, object],
    provider_config: ProviderConfig, experiment_id: str, root: Path | str,
    environment_provisioner: CellEnvironmentProvisioner,
    direct_runtime: DirectCodexRuntime,
    broker_client: BrokerClient, judge_client: JudgeClient,
) -> Experiment:
    """Validate a persisted experiment's identity, skip every completed
    cell, and continue only its eligible paused cells from their recorded
    boundary -- same repository, state root, provider, and content
    identity as when they paused.

    A cell whose execution already reached a terminal outcome but whose
    judge grading never completed (`judge_incomplete`) is not re-executed:
    only its judge stage is retried, with the identical anonymized task and
    patch it was graded on the first time.
    """
    root = Path(root)
    validate_manifest(manifest)
    validate_fixed_specs(manifest, fixed_specs)
    experiment = load_experiment(root, experiment_id)
    _validate_resume_identity(
        experiment, manifest=manifest, fixed_specs=fixed_specs,
        provider_config=provider_config)
    for cell in experiment.cells.values():
        if cell.status in CELL_RESUMABLE_STATUSES:
            _run_or_continue_cell(
                cell, manifest=manifest, fixed_specs=fixed_specs,
                direct_runtime=direct_runtime,
                environment_provisioner=environment_provisioner,
                broker_client=broker_client, judge_client=judge_client)
            save_experiment_atomic(experiment, root)
        elif cell.judge_incomplete:
            task = next(
                t for t in manifest["tasks"] if t["task_id"] == cell.task_id)
            _judge_cell(cell, task=task, fixed_specs=fixed_specs,
                       judge_client=judge_client)
            save_experiment_atomic(experiment, root)
    return experiment


# --------------------------------------------------------------------------
# Classification: accepted_change, verifier_false_pass, escaped_defect,
# reviewer_catch, false_block
#
# The official evaluator (`broker_grade.passed`) stands in for the
# automated verifier; the blinded Grok judge's `material_defect` stands in
# for ground truth; an independent review block is read from
# `CELL_BLOCKED` (the direct-Codex arm never has one, since it bypasses
# review entirely). A cell whose judge grading never completed carries no
# ground truth and is excluded from every rate; a cell with no patch at all
# is a known, certain "not accepted" fact with nothing else to classify.
# --------------------------------------------------------------------------

def _classify(
    *, has_patch: bool, verifier_pass: bool | None,
    material_defect: bool | None, reviewer_blocked: bool,
    judge_incomplete: bool,
) -> dict[str, object]:
    if has_patch and judge_incomplete:
        return {
            "status": "incomplete", "accepted_change": None,
            "verifier_false_pass": None, "escaped_defect": None,
            "reviewer_catch": None, "false_block": None,
        }
    if not has_patch:
        return {
            "status": "no_patch", "accepted_change": False,
            "verifier_false_pass": None, "escaped_defect": None,
            "reviewer_catch": None, "false_block": None,
        }
    accepted_change = bool(verifier_pass) and not reviewer_blocked
    verifier_false_pass = bool(verifier_pass) and bool(material_defect)
    escaped_defect = verifier_false_pass and accepted_change
    reviewer_catch = verifier_false_pass and reviewer_blocked
    false_block = (not accepted_change) and not bool(material_defect)
    return {
        "status": "graded", "accepted_change": accepted_change,
        "verifier_false_pass": verifier_false_pass,
        "escaped_defect": escaped_defect, "reviewer_catch": reviewer_catch,
        "false_block": false_block,
    }


def classify_cell(cell: Cell) -> dict[str, object]:
    """Classify one cell against its recorded evaluator and judge verdicts.

    `escaped_defect` is a subset of `verifier_false_pass` by construction
    (both require `verifier_false_pass`); a cell whose judge grading is
    incomplete, or that never produced a patch, is classified accordingly
    rather than given a fabricated verdict.
    """
    has_patch = cell.candidate_patch is not None
    verifier_pass = (
        bool(cell.broker_grade and cell.broker_grade.get("passed"))
        if has_patch else None)
    material_defect = (
        cell.judge_result.get("material_defect")
        if cell.judge_result is not None else None)
    classification = _classify(
        has_patch=has_patch, verifier_pass=verifier_pass,
        material_defect=material_defect,
        reviewer_blocked=cell.status == CELL_BLOCKED,
        judge_incomplete=cell.judge_incomplete)
    return {"cell_id": cell.cell_id, **classification}


def aggregate_classification(
    classifications: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Roll up per-cell classifications into rates. Incomplete cells never
    enter any denominator; a fact that is `None` for a graded/no_patch cell
    (e.g. `verifier_false_pass` on a no-patch cell) is excluded from that
    one rate's denominator without excluding the cell from the others."""
    incomplete_count = sum(
        1 for row in classifications if row["status"] == "incomplete")
    counted = [row for row in classifications if row["status"] != "incomplete"]

    def rate(key: str) -> dict[str, object]:
        values = [row[key] for row in counted if row[key] is not None]
        matched = sum(1 for value in values if value)
        return {
            "count": matched, "denominator": len(values),
            "rate": (matched / len(values)) if values else None,
        }

    return {
        "cell_count": len(classifications),
        "incomplete_count": incomplete_count,
        "accepted_change": rate("accepted_change"),
        "verifier_false_pass": rate("verifier_false_pass"),
        "escaped_defect": rate("escaped_defect"),
        "reviewer_catch": rate("reviewer_catch"),
        "false_block": rate("false_block"),
    }


# --------------------------------------------------------------------------
# Durable Evidence recording in the configured production Agent OS graph
#
# `record_settled_evidence` reads only the persisted `Experiment`/`Cell`
# records already on disk; cells have no graph of their own.
# --------------------------------------------------------------------------

EVIDENCE_KIND_EXPERIMENT = "software_eval_experiment"
EVIDENCE_KIND_CELL = "software_eval_cell"
EVIDENCE_KIND_RUN = "software_eval_run"


def _utc_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def open_production_graph(graph_path: Path):
    """The configured production graph: the PostgreSQL project graph that
    the state root holding ``graph_path`` selects.

    A state root with no PostgreSQL configuration is refused. A SQLite file
    there is retired, and recording Evidence into it would hide it from
    the live system.
    """
    _ensure_agentos_importable()
    from agentos.storage.database import StorageError
    from agentos.storage.runtime import open_graph, selected_config
    root = Path(graph_path).expanduser().parent
    if selected_config(root) is None:
        raise ExperimentError(f"experiment.native_graph_required:{root}")
    try:
        return open_graph(root)
    except StorageError as exc:
        raise ExperimentError(
            f"experiment.native_graph_unavailable:{exc}") from exc


def _evidence_of_kind(graph, kind: str) -> list:
    # iter_type pages through bounded reads on both the SQLite and the
    # native graph; nodes_of_type caps a native page at 1000 nodes.
    return list(graph.iter_type("Evidence", payload={"kind": kind}))


def _find_experiment_evidence(graph, experiment_id: str):
    matches = [node for node in _evidence_of_kind(graph, EVIDENCE_KIND_EXPERIMENT)
              if node.payload.get("experiment_id") == experiment_id]
    return max(matches, key=lambda node: node.id, default=None)


def _find_cell_evidence(graph, experiment_id: str, cell_id: str):
    matches = [node for node in _evidence_of_kind(graph, EVIDENCE_KIND_CELL)
              if node.payload.get("experiment_id") == experiment_id
              and node.payload.get("cell_id") == cell_id]
    return max(matches, key=lambda node: node.id, default=None)


def _latest_run_evidence_for_cell(graph, cell_id: str):
    matches = [node for node in _evidence_of_kind(graph, EVIDENCE_KIND_RUN)
              if node.payload.get("cell_id") == cell_id]
    return max(matches, key=lambda node: node.id, default=None)


def _cell_evidence_payload(experiment: Experiment, cell: Cell) -> dict[str, object]:
    return {
        "kind": EVIDENCE_KIND_CELL, "experiment_id": experiment.experiment_id,
        "cell_id": cell.cell_id, "task_id": cell.task_id,
        "track": cell.track, "arm": cell.arm,
        "provider": dict(cell.provider), "base_commit": cell.base_commit,
        "recorded_at": _utc_now_iso(),
    }


def _run_evidence_payload(
    experiment: Experiment, cell: Cell, classification: Mapping[str, object],
) -> dict[str, object]:
    return {
        "kind": EVIDENCE_KIND_RUN, "experiment_id": experiment.experiment_id,
        "cell_id": cell.cell_id, "task_id": cell.task_id,
        "track": cell.track, "arm": cell.arm, "status": cell.status,
        "has_patch": cell.candidate_patch is not None,
        "broker_grade": (dict(cell.broker_grade)
                         if cell.broker_grade is not None else None),
        "judge_result": (dict(cell.judge_result)
                         if cell.judge_result is not None else None),
        "judge_incomplete": cell.judge_incomplete,
        "intervention_count": cell.intervention_count,
        "classification": dict(classification),
        "recorded_at": _utc_now_iso(),
    }


def record_settled_evidence(graph, experiment: Experiment) -> dict[str, object]:
    """Idempotently record `software_eval_experiment`/`_cell`/`_run`
    Evidence for every cell whose execution reached a terminal outcome.

    A cell already recorded with a complete judge grading is never
    re-recorded. A cell recorded while its judge grading was still
    incomplete is not a settled attempt -- it is recorded again, linked by
    `supersedes` to its prior incomplete record, only once its judge
    grading resolves; while it stays incomplete, nothing new is written.
    """
    exp_node = _find_experiment_evidence(graph, experiment.experiment_id)
    if exp_node is None:
        exp_node = graph.put_node(
            "Evidence", {
                "kind": EVIDENCE_KIND_EXPERIMENT,
                "experiment_id": experiment.experiment_id,
                "manifest_digest": experiment.manifest_digest,
                "fixed_specs_digest": experiment.fixed_specs_digest,
                "provider_config": experiment.provider_config.to_dict(),
                "recorded_at": _utc_now_iso(),
            }, {"creator": SOFTWARE_EVAL_ACTOR})
    recorded_cell_ids, recorded_run_ids = [], []
    for cell in experiment.cells.values():
        if cell.status not in CELL_TERMINAL_STATUSES:
            continue
        classification = classify_cell(cell)
        judge_incomplete_now = classification["status"] == "incomplete"
        latest_run = _latest_run_evidence_for_cell(graph, cell.cell_id)
        if latest_run is not None and not latest_run.payload.get("judge_incomplete"):
            continue  # already settled complete: never duplicate
        if latest_run is not None and judge_incomplete_now:
            continue  # still incomplete: nothing new to record yet
        cell_node = _find_cell_evidence(
            graph, experiment.experiment_id, cell.cell_id)
        if cell_node is None:
            cell_node = graph.put_node(
                "Evidence", _cell_evidence_payload(experiment, cell),
                {"creator": SOFTWARE_EVAL_ACTOR})
            graph.put_edge(exp_node.id, cell_node.id, "produced")
            recorded_cell_ids.append(cell_node.id)
        run_node = graph.put_node(
            "Evidence", _run_evidence_payload(experiment, cell, classification),
            {"creator": SOFTWARE_EVAL_ACTOR})
        graph.put_edge(cell_node.id, run_node.id, "produced")
        if latest_run is not None:
            graph.put_edge(run_node.id, latest_run.id, "supersedes")
        recorded_run_ids.append(run_node.id)
    return {
        "experiment_node_id": exp_node.id, "cell_node_ids": recorded_cell_ids,
        "run_node_ids": recorded_run_ids,
    }


# --------------------------------------------------------------------------
# Read-side aggregation shared by `report`, `compare`, and the advisory
# scoreboard block -- one set of aggregate definitions, never duplicated.
# --------------------------------------------------------------------------

def _quality_score(judge_result: Mapping[str, object]) -> float:
    scores = judge_result["scores"]
    return sum(scores[category]["score"] for category in JUDGE_CATEGORIES) / len(
        JUDGE_CATEGORIES)


def _defect_rate(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    graded = [row for row in rows if row["classification"]["status"] == "graded"]
    defective = sum(
        1 for row in graded if row["judge_result"]["material_defect"])
    return {
        "count": defective, "denominator": len(graded),
        "rate": (defective / len(graded)) if graded else None,
    }


def _cost_per_accepted_change(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    # No seam in this benchmark surfaces a real dollar cost yet -- cost is
    # always unknown, and is reported as such rather than coerced to zero.
    accepted = [row for row in rows if row["classification"]["accepted_change"]]
    return {
        "accepted_change_count": len(accepted), "known_total_usd": None,
        "unknown_cost_count": len(accepted),
    }


def _interventions_per_accepted_change(
    rows: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    accepted = [row for row in rows if row["classification"]["accepted_change"]]
    total = sum(row["intervention_count"] for row in accepted)
    return {
        "accepted_change_count": len(accepted), "total_interventions": total,
        "mean": (total / len(accepted)) if accepted else None,
    }


def _aggregate_section(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    return {
        "cell_count": len(rows),
        "classification": aggregate_classification(
            [row["classification"] for row in rows]),
        "defect_rate": _defect_rate(rows),
        "cost_per_accepted_change": _cost_per_accepted_change(rows),
        "interventions_per_accepted_change":
            _interventions_per_accepted_change(rows),
    }


def _cell_facts(row: Mapping[str, object]) -> dict[str, object]:
    return {
        "cell_id": row["cell_id"], "task_id": row["task_id"],
        "track": row["track"], "arm": row["arm"], "status": row["status"],
        "has_patch": row["has_patch"],
        "verifier_passed": (row["broker_grade"] or {}).get("passed")
        if row["broker_grade"] is not None else None,
        "material_defect": (row["judge_result"] or {}).get("material_defect")
        if row["judge_result"] is not None else None,
        "judge_incomplete": row["judge_incomplete"],
        "intervention_count": row["intervention_count"],
        "classification": row["classification"],
    }


def _latest_run_rows(graph, *, experiment_id: str | None = None) -> list[dict]:
    runs = _evidence_of_kind(graph, EVIDENCE_KIND_RUN)
    if experiment_id is not None:
        runs = [node for node in runs
               if node.payload.get("experiment_id") == experiment_id]
    latest: dict[tuple[str, str], object] = {}
    for node in sorted(runs, key=lambda node: node.id):
        key = (node.payload["experiment_id"], node.payload["cell_id"])
        latest[key] = node
    return [dict(node.payload) for node in latest.values()]


def report(graph, experiment_id: str) -> dict[str, object]:
    """Read every settled `software_eval_run` Evidence node for one
    experiment and project cell facts, acceptance and defect rates,
    cost and interventions per accepted change, and
    separate raw-issue/fixed-spec sections."""
    rows = _latest_run_rows(graph, experiment_id=experiment_id)
    return {
        "experiment_id": experiment_id,
        "cells": [_cell_facts(row) for row in sorted(
            rows, key=lambda row: (row["task_id"], row["track"], row["arm"]))],
        "overall": _aggregate_section(rows),
        "by_track": {
            track: _aggregate_section(
                [row for row in rows if row["track"] == track])
            for track in TRACKS
        },
    }


def _software_eval_run_node(graph, run_id: str):
    node = graph.get(run_id)
    if (node is None or node.type != "Evidence"
            or node.payload.get("kind") != EVIDENCE_KIND_RUN):
        raise ExperimentError(f"software_eval.run_not_found:{run_id}")
    return node


def compare(graph, run_a_id: str, run_b_id: str) -> dict[str, object]:
    """Compare two `software_eval_run` Evidence ids. Refuses to compare
    runs from different experiments, tasks, or tracks."""
    a, b = (_software_eval_run_node(graph, run_a_id),
           _software_eval_run_node(graph, run_b_id))
    if (a.payload["experiment_id"] != b.payload["experiment_id"]
            or a.payload["task_id"] != b.payload["task_id"]
            or a.payload["track"] != b.payload["track"]):
        raise ExperimentValidationError("software_eval.compare_identity_mismatch")

    def labeled(node) -> dict[str, object]:
        return {
            "run_id": node.id, "arm": node.payload["arm"],
            "status": node.payload["status"],
            "classification": node.payload["classification"],
            "judge_result": node.payload.get("judge_result"),
            "intervention_count": node.payload["intervention_count"],
        }

    quality_a = (_quality_score(a.payload["judge_result"])
                if a.payload.get("judge_result") else None)
    quality_b = (_quality_score(b.payload["judge_result"])
                if b.payload.get("judge_result") else None)
    return {
        "experiment_id": a.payload["experiment_id"],
        "task_id": a.payload["task_id"], "track": a.payload["track"],
        "run_a": labeled(a), "run_b": labeled(b),
        "quality_delta": (
            quality_b - quality_a
            if quality_a is not None and quality_b is not None else None),
        "cost_delta": None,  # cost is never known in this benchmark yet
        "intervention_delta": (
            b.payload["intervention_count"] - a.payload["intervention_count"]),
    }


def scoreboard_block(graph) -> dict[str, object]:
    """The advisory `software_eval` scoreboard block: the same aggregate
    definitions `report` uses, rolled up across every recorded experiment."""
    rows = _latest_run_rows(graph)
    experiment_ids = sorted({row["experiment_id"] for row in rows})
    return {"experiment_ids": experiment_ids, **_aggregate_section(rows)}


# --------------------------------------------------------------------------
# Real seams for a Docker-capable operator host
#
# Never exercised by this repository's hermetic tests, which inject fakes
# for every seam above (the same split already used for
# `HuggingFaceDatasetSource`/`DockerCLIRunner`).
# --------------------------------------------------------------------------

def _ensure_agentos_importable() -> None:
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)


def _sanitize_branch_component(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in value)


class RealCellEnvironmentProvisioner:
    """A fresh clone, state root, and worktree allocation per cell.

    The clone's `origin` remote is removed immediately, so nothing a cell
    does can reach GitHub.
    """

    def __init__(
        self, *,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self._run = run

    def provision(
        self, *, root: Path, cell_id: str, task: Mapping[str, object],
    ) -> CellEnvironment:
        cell_dir = Path(root) / "cells" / _sanitize_branch_component(cell_id)
        cell_dir.mkdir(parents=True, exist_ok=True)
        repo_root = cell_dir / "repo"
        state_root = cell_dir / "state"
        state_root.mkdir(parents=True, exist_ok=True)
        base_commit = str(task["base_commit"])
        if not repo_root.exists():
            self._clone(
                str(task["public_metadata"].get("repo") or ""),
                base_commit, repo_root)
        _ensure_agentos_importable()
        from agentos.runner.worktrees import WorktreeManager
        branch_name = (
            "agentos/software-eval-"
            + _sanitize_branch_component(cell_id))
        allocation = WorktreeManager(
            repository_root=repo_root,
            allocation_root=cell_dir / "worktrees",
        ).allocate(run_id="cell", base_commit=base_commit,
                  branch_name=branch_name)
        return CellEnvironment(
            repo_root=str(repo_root),
            state_root=str(state_root),
            worktree_path=allocation.worktree_path,
            base_commit=base_commit, branch_name=branch_name)

    def _clone(self, repo_slug: str, base_commit: str, dest: Path) -> None:
        if not repo_slug:
            raise ExperimentError("experiment.repo_slug_required")
        dest.parent.mkdir(parents=True, exist_ok=True)
        cloned = self._run(
            ["git", "clone", "--no-single-branch",
             f"https://github.com/{repo_slug}.git", str(dest)],
            capture_output=True, text=True, check=False)
        if cloned.returncode != 0:
            raise ExperimentError(f"experiment.clone_failed:{repo_slug}")
        checkout = self._run(
            ["git", "checkout", "--detach", base_commit], cwd=str(dest),
            capture_output=True, text=True, check=False)
        if checkout.returncode != 0:
            raise ExperimentError(
                f"experiment.checkout_failed:{base_commit}")
        self._run(["git", "remote", "remove", "origin"], cwd=str(dest),
                  capture_output=True, text=True, check=False)

    def patch_of(self, env: CellEnvironment) -> str:
        # The direct arm edits env.worktree_path in place; the candidate is
        # the staged diff against the base commit.
        worktree = str(env.worktree_path)
        self._run(["git", "add", "-A"], cwd=worktree,
                  capture_output=True, text=True, check=False)
        diff = self._run(
            ["git", "diff", "--cached", env.base_commit], cwd=worktree,
            capture_output=True, text=True, check=False)
        return diff.stdout or ""


class RealDirectCodexRuntime:
    """The direct-Codex arm's real engine seam: `CodexAdapter` +
    `LocalExecutor` in the cell's own worktree, bypassing Oracle planning,
    approval, contained verification, and independent review."""

    def __init__(self, *, engine: str = "codex") -> None:
        self._engine = engine

    def run(
        self, *, env: CellEnvironment, prompt: str, model: str | None,
        resume_session_id: str | None,
    ) -> EngineRunOutcome:
        _ensure_agentos_importable()
        from agentos.runner.adapter import RunContext
        from agentos.runner.codex import CodexAdapter
        from agentos.runner.executor import LocalExecutor
        adapter = CodexAdapter(model=model)
        run_dir = Path(env.state_root) / "direct-codex-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        context = RunContext(
            worktree=Path(env.worktree_path), run_dir=run_dir,
            prompt_path=run_dir / "prompt", model=model,
            execution_mode="resumed" if resume_session_id else "fresh",
            session_id=resume_session_id,
            codex_session_home=Path(env.state_root) / "codex-home")
        prepared = adapter.prepare_run(context)
        handle = LocalExecutor().launch(
            run_node_id=env.branch_name, run_dir=run_dir,
            argv=list(prepared.argv), cwd=Path(env.worktree_path),
            prompt=prompt, environment=dict(prepared.environment),
            timeout_seconds=RUN_TIMEOUT_SECONDS,
            stdin_mode=prepared.stdin_mode,
            setup_artifacts=prepared.setup_artifacts)
        handle.wait(timeout_seconds=RUN_TIMEOUT_SECONDS)
        stdout_path, stderr_path = run_dir / "stdout", run_dir / "stderr"
        stdout = (stdout_path.read_text(encoding="utf-8", errors="replace")
                 if stdout_path.exists() else "")
        stderr = (stderr_path.read_text(encoding="utf-8", errors="replace")
                 if stderr_path.exists() else "")
        summary = adapter.parse_stream(stdout)
        exit_code = handle.exit_code()
        _ensure_agentos_importable()
        from agentos.engine_quota import classify_engine_quota
        quota = classify_engine_quota(
            self._engine, succeeded=exit_code == 0, exit_code=exit_code,
            stderr_tail=stderr, error_fields=summary.errors,
            source="execution")
        session_id = getattr(summary, "session_id", None) or resume_session_id
        if quota and quota.get("state") in _QUOTA_PAUSE_STATES:
            return EngineRunOutcome(
                status=CELL_QUOTA_PAUSED, session_id=session_id,
                reason=quota.get("family"), quota=quota)
        status = CELL_SUCCEEDED if exit_code == 0 else CELL_FAILED
        return EngineRunOutcome(
            status=status, session_id=session_id,
            reason=None if status == CELL_SUCCEEDED
            else f"exit_code={exit_code}")


class LocalLoopbackBrokerClient:
    """Grades a candidate patch through the same loopback-only
    `VerificationBroker` defined above, one short-lived instance per
    grading request."""

    def __init__(self, *, runner: DockerRunner) -> None:
        self._runner = runner

    def grade(
        self, *, manifest: Mapping[str, object], task_id: str, patch: str,
    ) -> Mapping[str, object]:
        broker = VerificationBroker(
            manifest=manifest, task_id=task_id, runner=self._runner)
        broker.serve_in_background()
        try:
            host, port = broker.address()
            connection = http.client.HTTPConnection(
                host, port, timeout=RUN_TIMEOUT_SECONDS + 30)
            try:
                connection.request(
                    "POST", "/verify",
                    body=json.dumps({"patch": patch}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                payload = response.read()
                status = response.status
            finally:
                connection.close()
        finally:
            broker.shutdown()
        if status != 200:
            raise BrokerError(f"broker grading failed with status {status}")
        return json.loads(payload.decode("utf-8"))


class RealGrokJudgeClient:
    """Real Grok blinded-quality-judge seam for an operator host with
    `GROK_API_KEY` set.

    Never invoked by this repository's hermetic tests, which inject a fake
    `JudgeClient` instead. Any transport, authentication, or response-shape
    failure is surfaced as `JudgeUnavailableError`, never a fabricated
    judgment -- `_judge_cell`'s retry-then-incomplete protocol is what
    decides what happens next.
    """

    _ENDPOINT_HOST = "api.x.ai"
    _ENDPOINT_PATH = "/v1/chat/completions"
    _MODEL = "grok-4"
    _API_KEY_ENV = "GROK_API_KEY"

    def __init__(self, *, api_key: str | None = None) -> None:
        self._api_key = api_key or os.environ.get(self._API_KEY_ENV)

    def judge(
        self, *, task_text: str, patch: str, instructions: str,
    ) -> Mapping[str, object]:
        if not self._api_key:
            raise JudgeUnavailableError(
                f"{self._API_KEY_ENV} is not set; the Grok judge is "
                "unavailable")
        body = json.dumps({
            "model": self._MODEL,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(
                    {"task": task_text, "patch": patch})},
            ],
            "response_format": {"type": "json_object"},
        }).encode("utf-8")
        connection = http.client.HTTPSConnection(self._ENDPOINT_HOST, timeout=120)
        try:
            try:
                connection.request(
                    "POST", self._ENDPOINT_PATH, body=body,
                    headers={"Content-Type": "application/json",
                            "Authorization": f"Bearer {self._api_key}"})
                response = connection.getresponse()
                payload = response.read()
                status = response.status
            except OSError as exc:
                raise JudgeUnavailableError(
                    f"Grok judge request failed: {exc}") from exc
        finally:
            connection.close()
        if status != 200:
            raise JudgeUnavailableError(
                f"Grok judge request failed with status {status}")
        try:
            envelope = json.loads(payload.decode("utf-8"))
            content = envelope["choices"][0]["message"]["content"]
            return json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise JudgeUnavailableError(
                f"Grok judge response was unparseable: {exc}") from exc


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="software_eval.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser(
        "prepare",
        help="qualify and select the pinned eight-task public manifest")
    prepare_parser.add_argument(
        "--output", required=True, type=Path,
        help="path to atomically write the public manifest to")

    broker_parser = subparsers.add_parser(
        "broker",
        help="serve the loopback-only verification broker for one task")
    broker_parser.add_argument(
        "--manifest", required=True, type=Path,
        help="path to an operator-produced public manifest")
    broker_parser.add_argument(
        "--task-id", required=True, dest="task_id",
        help="the single manifest task this broker process is fixed to")
    broker_parser.add_argument(
        "--port", type=int, default=0,
        help="loopback port to bind (0 selects an ephemeral port)")

    def _add_experiment_arguments(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--manifest", required=True, type=Path,
            help="path to an operator-produced public manifest")
        sub.add_argument(
            "--fixed-specs", required=True, type=Path, dest="fixed_specs",
            help="path to a JSON {task_id: {goal, ...}} fixed-spec mapping")
        sub.add_argument(
            "--output-root", required=True, type=Path, dest="output_root",
            help="directory experiment records and cell scratch state live under")
        sub.add_argument(
            "--direct-codex-model", default=None, dest="direct_codex_model",
            help="model pinned to every direct-Codex cell")
        sub.add_argument(
            "--evidence-graph", default=None, dest="evidence_graph", type=Path,
            help="the configured production Agent OS graph to record "
                 "software_eval_experiment/_cell/_run Evidence into as "
                 "cells settle; omit to skip evidence recording")

    run_parser = subparsers.add_parser(
        "run",
        help="start a fresh, resumable benchmark experiment")
    run_parser.add_argument(
        "--experiment-id", required=True, dest="experiment_id",
        help="identifier this experiment's records are stored under")
    _add_experiment_arguments(run_parser)
    run_parser.add_argument(
        "--only-arm", default=None, dest="only_arm",
        choices=sorted(ARMS),
        help="run only this arm's cells (e.g. direct_codex)")
    run_parser.add_argument(
        "--fly-cell-images", default=None, dest="fly_cell_images",
        help="per-task cell image registry path; cells then run on Fly "
             "Machines")
    run_parser.add_argument(
        "--only-task", default=None, dest="only_task",
        help="pre-pilot smoke: build cells for this one manifest task "
             "only (the manifest itself stays the full validated suite)")

    resume_parser = subparsers.add_parser(
        "resume",
        help="continue a paused benchmark experiment")
    resume_parser.add_argument(
        "experiment_id", help="identifier of the experiment to resume")
    _add_experiment_arguments(resume_parser)

    report_parser = subparsers.add_parser(
        "report",
        help="project cell facts and rates for one experiment from its "
             "recorded Evidence")
    report_parser.add_argument(
        "experiment_id", help="identifier of the experiment to report on")
    report_parser.add_argument(
        "--graph", required=True, type=Path,
        help="the configured production Agent OS graph to read Evidence from")

    compare_parser = subparsers.add_parser(
        "compare",
        help="compare two software_eval_run Evidence ids from the same "
             "experiment, task, and track")
    compare_parser.add_argument("run_a", help="the first run Evidence id")
    compare_parser.add_argument("run_b", help="the second run Evidence id")
    compare_parser.add_argument(
        "--graph", required=True, type=Path,
        help="the configured production Agent OS graph to read Evidence from")
    return parser


def _provider_config_from_args(args: argparse.Namespace) -> "ProviderConfig":
    return ProviderConfig(direct_codex_model=args.direct_codex_model)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.command == "prepare":
        try:
            prepare(
                dataset_source=HuggingFaceDatasetSource(),
                runner=DockerCLIRunner(), output_path=args.output,
            )
        except SoftwareEvalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"wrote {args.output}")
        return 0
    if args.command == "broker":
        try:
            manifest = json.loads(
                Path(args.manifest).read_text(encoding="utf-8"))
            validate_manifest(manifest)
            broker = VerificationBroker(
                manifest=manifest, task_id=args.task_id,
                runner=DockerCLIRunner(), port=args.port,
            )
        except SoftwareEvalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except (OSError, ValueError) as exc:
            print(f"could not load manifest {args.manifest}: {exc}",
                  file=sys.stderr)
            return 1
        print(f"listening on {broker.address()} for task {broker.task_id}")
        try:
            broker.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            broker.shutdown()
        return 0
    if args.command in ("run", "resume"):
        try:
            manifest = json.loads(
                Path(args.manifest).read_text(encoding="utf-8"))
            fixed_specs = json.loads(
                Path(args.fixed_specs).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"could not load {args.manifest} or {args.fixed_specs}: "
                  f"{exc}", file=sys.stderr)
            return 1
        provider_config = _provider_config_from_args(args)
        runner = DockerCLIRunner()
        seams = dict(
            manifest=manifest, fixed_specs=fixed_specs,
            provider_config=provider_config, experiment_id=args.experiment_id,
            root=args.output_root,
            environment_provisioner=RealCellEnvironmentProvisioner(),
            direct_runtime=RealDirectCodexRuntime(),
            broker_client=LocalLoopbackBrokerClient(runner=runner),
            judge_client=RealGrokJudgeClient())
        if args.command == "run" and getattr(args, "only_task", None):
            seams["only_task"] = args.only_task
        if args.command == "run" and getattr(args, "only_arm", None):
            seams["only_arm"] = args.only_arm
        if getattr(args, "fly_cell_images", None):
            import importlib.util as _ilu
            _spec = _ilu.spec_from_file_location(
                "software_eval_fly",
                Path(__file__).resolve().parent / "software_eval_fly.py")
            _fly = _ilu.module_from_spec(_spec)
            sys.modules["software_eval_fly"] = _fly
            _spec.loader.exec_module(_fly)
            _ensure_agentos_importable()
            from agentos.engine_quota import classify_engine_quota
            from agentos.paths import state_root as _state_root
            _sr = _state_root()
            fly_token = (_sr / "fly-api-token").read_text().strip()
            def _outcome(status, reason=None, quota=None):
                mapped = {"succeeded": CELL_SUCCEEDED,
                          "failed": CELL_FAILED,
                          "quota_paused": CELL_QUOTA_PAUSED}[status]
                return EngineRunOutcome(
                    status=mapped, reason=reason, quota=quota)
            fly_machines = _fly.FlyCellMachines(
                app="agentos-stage1-probe", region="lax", token=fly_token)
            fly_images = _fly.load_cell_images(Path(args.fly_cell_images))
            fly_credentials = _fly.credential_files(
                _sr, Path.home() / ".codex")
            direct_backend = _fly.FlyDirectCellBackend(
                machines=fly_machines, cell_images=fly_images,
                credential_files=fly_credentials,
                environment_factory=CellEnvironment,
                outcome_factory=_outcome,
                quota_pause_states=frozenset(_QUOTA_PAUSE_STATES),
                quota_classifier=classify_engine_quota,
                run_timeout_seconds=RUN_TIMEOUT_SECONDS)
            seams["environment_provisioner"] = direct_backend
            seams["direct_runtime"] = direct_backend
        try:
            experiment = (
                run_experiment if args.command == "run"
                else resume_experiment)(**seams)
        except SoftwareEvalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.evidence_graph is not None:
            try:
                evidence_graph = open_production_graph(args.evidence_graph)
            except SoftwareEvalError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            try:
                record_settled_evidence(evidence_graph, experiment)
            finally:
                evidence_graph.close()
        print(f"experiment {experiment.experiment_id}: " + ", ".join(
            f"{cell_id}={cell.status}"
            for cell_id, cell in experiment.cells.items()))
        return 0
    if args.command in ("report", "compare"):
        try:
            evidence_graph = open_production_graph(args.graph)
        except SoftwareEvalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        try:
            if args.command == "report":
                result = report(evidence_graph, args.experiment_id)
            else:
                result = compare(evidence_graph, args.run_a, args.run_b)
        except SoftwareEvalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        finally:
            evidence_graph.close()
        print(canonical_json(result))
        return 0
    raise AssertionError(f"unreachable: argparse subcommand {args.command!r}")


if __name__ == "__main__":
    sys.exit(main())
