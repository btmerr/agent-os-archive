"""Failure-cause vocabulary plus a conservative verification classifier.

The historical strings stay importable so the read side
(``MissionService._recovery_failure_cause`` in ``agentos/service.py``)
can interpolate stored ``payload['failure_cause']`` values on
``fix.exhausted`` artifacts. New contained-verification failures add
five more values, classified from recorded command observations rather
than from those historical families.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
import re
from typing import Literal


CAUSE_ENVIRONMENT = "environment"
CAUSE_CANDIDATE_DEFECT = "candidate_defect"
CAUSE_SPEC_DEFECT = "spec_defect"
CAUSE_INFRASTRUCTURE = "infrastructure"
CAUSE_UNKNOWN = "unknown"
CAUSE_COMMAND_FAILED = "command_failed"
CAUSE_CONTAINMENT_UNAVAILABLE = "containment_unavailable"
CAUSE_ENVIRONMENT_MISSING_TOOL = "environment_missing_tool"
CAUSE_ENVIRONMENT_RESOURCE = "environment_resource"
CAUSE_MISSING_TEST_MODULE = "missing_test_module"

Cause = Literal[
    "environment", "candidate_defect", "spec_defect", "infrastructure",
    "unknown", "command_failed", "containment_unavailable",
    "environment_missing_tool", "environment_resource", "missing_test_module",
]

CAUSES: frozenset[str] = frozenset({
    CAUSE_ENVIRONMENT,
    CAUSE_CANDIDATE_DEFECT,
    CAUSE_SPEC_DEFECT,
    CAUSE_INFRASTRUCTURE,
    CAUSE_UNKNOWN,
    CAUSE_COMMAND_FAILED,
    CAUSE_CONTAINMENT_UNAVAILABLE,
    CAUSE_ENVIRONMENT_MISSING_TOOL,
    CAUSE_ENVIRONMENT_RESOURCE,
    CAUSE_MISSING_TEST_MODULE,
})

VERIFICATION_FAILURE_CAUSES: frozenset[str] = frozenset({
    CAUSE_COMMAND_FAILED,
    CAUSE_CONTAINMENT_UNAVAILABLE,
    CAUSE_ENVIRONMENT_MISSING_TOOL,
    CAUSE_ENVIRONMENT_RESOURCE,
    CAUSE_MISSING_TEST_MODULE,
})

ENVIRONMENT_RECOVERY_CAUSES: frozenset[str] = frozenset({
    CAUSE_CONTAINMENT_UNAVAILABLE,
    CAUSE_ENVIRONMENT_MISSING_TOOL,
    CAUSE_ENVIRONMENT_RESOURCE,
})

_MISSING_TOOL_MARKERS = (
    "cannot resolve or attest",
    "command not found",
)
_RESOURCE_MARKERS = (
    "fork: resource temporarily unavailable",
    "cannot allocate memory",
    "no space left on device",
    "queued: disk below floor (",
)
#: A command names a test module the candidate does not have. unittest
#: reports "Failed to import test module: test_x" and then "No module named
#: 'tests.test_x'" ('tests/test_x' for a path); pytest reports the path.
#: The same command fails the same way on every retry of that candidate.
_FAILED_TEST_IMPORT = re.compile(r"failed to import test module: ([\w./-]+)")
_NO_MODULE = re.compile(r"no module named ['\"]([\w./-]+)['\"]")
_PYTEST_NOT_FOUND = "error: file or directory not found: "

_CONTAINMENT_MARKERS = (
    "verification containment unavailable",
    "verification profile compilation failed",
    "sandbox_apply",
)


def classify_verification_failure(observations: object = None) -> str:
    """Map recorded contained-verification evidence to one typed cause.

    Unknown, mixed, or incomplete evidence is ``command_failed`` so the
    failure stays fail-closed on the existing command path.
    """
    failed = [
        _observation_cause(item)
        for item in _failed_observations(observations)
    ]
    unique = set(failed)
    if len(unique) == 1 and unique <= ENVIRONMENT_RECOVERY_CAUSES | {
            CAUSE_MISSING_TEST_MODULE}:
        return next(iter(unique))
    return CAUSE_COMMAND_FAILED


def _failed_observations(observations: object) -> list[Mapping]:
    if not isinstance(observations, Iterable) or isinstance(
            observations, (str, bytes, bytearray)):
        return []
    failed: list[Mapping] = []
    for item in observations:
        if isinstance(item, Mapping) and _observation_failed(item):
            failed.append(item)
    return failed


def _observation_cause(observation: Mapping) -> str:
    matches: set[str] = set()
    if _containment_unavailable(observation):
        matches.add(CAUSE_CONTAINMENT_UNAVAILABLE)
    if _missing_tool(observation):
        matches.add(CAUSE_ENVIRONMENT_MISSING_TOOL)
    if _resource_exhausted(observation):
        matches.add(CAUSE_ENVIRONMENT_RESOURCE)
    if _missing_test_module(observation):
        matches.add(CAUSE_MISSING_TEST_MODULE)
    if len(matches) == 1:
        return next(iter(matches))
    if observation.get("outcome") == "infrastructure":
        return CAUSE_CONTAINMENT_UNAVAILABLE
    return CAUSE_COMMAND_FAILED


def _observation_failed(observation: Mapping) -> bool:
    if observation.get("outcome") in ("pass", "fail", "infrastructure"):
        return observation["outcome"] != "pass"
    return _timed_out(observation) or _exit_code(observation) not in (None, 0)


def _containment_unavailable(observation: Mapping) -> bool:
    if observation.get("outcome") == "fail":
        return False
    containment = _containment(observation)
    if containment.get("available") is False:
        return True
    diagnostics = _diagnostics(observation)
    if any(marker in diagnostics for marker in _CONTAINMENT_MARKERS[:2]):
        return True
    return _exit_code(observation) == 71 and "sandbox_apply" in diagnostics


def _missing_tool(observation: Mapping) -> bool:
    diagnostics = _diagnostics(observation)
    if any(marker in diagnostics for marker in _MISSING_TOOL_MARKERS):
        return True
    return _exit_code(observation) == 127


def _missing_test_module(observation: Mapping) -> bool:
    """The missing module is a test module, not a dependency a test imports."""
    diagnostics = _diagnostics(observation)
    if _PYTEST_NOT_FOUND in diagnostics:
        return True
    loaded = {_module_name(name).rsplit(".", 1)[-1]
              for name in _FAILED_TEST_IMPORT.findall(diagnostics)}
    for name in map(_module_name, _NO_MODULE.findall(diagnostics)):
        if name.split(".")[0] == "tests" or name.rsplit(".", 1)[-1] in loaded:
            return True
    return False


def _module_name(name: str) -> str:
    return name.removesuffix(".py").replace("/", ".")


def _resource_exhausted(observation: Mapping) -> bool:
    if _timed_out(observation):
        return True
    diagnostics = _diagnostics(observation)
    return any(marker in diagnostics for marker in _RESOURCE_MARKERS)


def _containment(observation: Mapping) -> Mapping:
    containment = observation.get("containment")
    if isinstance(containment, Mapping):
        return containment
    receipt = observation.get("receipt")
    if not isinstance(receipt, Mapping):
        return {}
    binding = receipt.get("binding")
    if not isinstance(binding, Mapping):
        return {}
    nested = binding.get("containment")
    return nested if isinstance(nested, Mapping) else {}


def _result(observation: Mapping) -> Mapping:
    receipt = observation.get("receipt")
    if not isinstance(receipt, Mapping):
        return {}
    result = receipt.get("result")
    return result if isinstance(result, Mapping) else {}


def _exit_code(observation: Mapping) -> int | None:
    for value in (observation.get("exit_code"), _result(observation).get("exit_code")):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _timed_out(observation: Mapping) -> bool:
    if observation.get("timed_out") is True:
        return True
    return _result(observation).get("timed_out") is True


def _diagnostics(observation: Mapping) -> str:
    result = _result(observation)
    parts = (
        observation.get("stdout_tail"),
        observation.get("stderr_tail"),
        result.get("receipt_error"),
    )
    return "\n".join(
        part for part in parts if isinstance(part, str)
    ).casefold()


def _one_impact_added_failure(evidence, failed, artifacts, head):
    """One failed verification at ``head``, and only impact-added commands failed.

    The spec's own verification commands are what the executor was told to make
    pass, so their failure is the candidate's. An impact-added check (for
    example a timing test on a shared check cell, 2026-10-30) gets exactly one
    more sample before a re-plan is required."""
    if sum(1 for node in evidence if node.payload.get('passed') is False
           and node.payload.get('head_commit') == head) != 1:
        return False
    events = [node for _, node in artifacts if node.type == 'Event'
              and node.payload.get('kind') == 'verification.test_impact_selected']
    latest = max(events, key=lambda node: (node.created_at, node.id), default=None)
    added = {tuple(command) for command in (latest.payload.get('added_commands') or [])} if latest else set()
    return bool(failed) and all(tuple(item.get('argv') or ()) in added for item in failed)


#: Check-cell refusals of a command the cell already finished. The check
#: operation is bound to the run, so retry_pipeline replays the same refusal
#: and image; only a fresh run verifies again (trial Build 01M6J2RDKQ,
#: 2026-11-04). A lost machine or an API failure stays resumable.
DEAD_CHECK_CODES = ("check_cell.command_not_launched", "check_cell.run_user_unenforced",
                    "check_cell.terminal_inconsistent", "check_cell.network_unenforced",
                    "check_cell.output_path_invalid", "check_cell.output_digest_mismatch")


#: Test-impact refusals whose size is a property of the change itself: too
#: many test modules match the changed symbols, or too many symbols changed.
#: retry_pipeline plans the same change into the same cap again.
_SYMBOL_FANOUT = re.compile(
    r"changed-symbol test-impact closure failed: (?:\d+ registered modules statically "
    r"match changed symbols|candidate changes \d+ callable symbols)")


def replan_for_symbol_fanout(eligibility, blocked_reason):
    """Point a changed-symbol test-impact fanout at a narrower re-plan."""
    if (eligibility.retry_pipeline != "eligible"
            or not _SYMBOL_FANOUT.search(str(blocked_reason or ""))):
        return eligibility
    return replace(eligibility, recommended_action="replan", retry_pipeline="ineligible",
                   rejection_code="retry.test_impact_fanout",
                   reason=("The change matched more test modules or changed more callable "
                           "symbols than test impact inspects, and a retry plans the same "
                           "change again. Re-plan to narrow the change into smaller "
                           "callable seams."))


def replan_for_failed_host_proof(eligibility, blocked_reason):
    """Point a failed required host proof at a re-plan. The blocked reason lists only
    commands that ran and failed (deferrals never), so the candidate's own checks
    failed and a retry repeats them on the same candidate. A deliberate retry stays
    allowed for a host fault the output shows (01M7J926QG retried into the same 9
    errors, 2026-11-17)."""
    if (eligibility.retry_pipeline != "eligible"
            or not str(blocked_reason or "").startswith("host_proof_failed: ")):
        return eligibility
    return replace(eligibility, recommended_action="replan", reason=(
        "A required host proof failed on this exact candidate; a retry runs the same "
        "checks on the same code. Read the failure output, then repair the candidate "
        "through a corrective re-plan. Retry only when the output shows a host fault."))


def fresh_run_for_dead_check(eligibility, blocked_reason):
    """Point a dead check operation at retry_run instead of a replaying retry_pipeline.

    A changed-symbol test-impact fanout or a failed host proof points at a re-plan instead.
    """
    for narrow in (replan_for_symbol_fanout, replan_for_failed_host_proof):
        narrowed = narrow(eligibility, blocked_reason)
        if narrowed is not eligibility:
            return narrowed
    reason = str(blocked_reason or "")
    if (eligibility.retry_pipeline != "eligible"
            or not reason.startswith("verification.check_cell_unavailable: ")
            or not any(code in reason for code in DEAD_CHECK_CODES)):
        return eligibility
    return replace(eligibility, recommended_action="retry_run", retry_run="eligible",
                   retry_pipeline="ineligible", rejection_code="retry.check_operation_replays",
                   reason=("The check cell refused a command it had finished, and a retry on this "
                           "run replays the same check operation and image. retry_run starts a "
                           "fresh run, whose checks use the current check-cell image."))


def diagnose_verification_retry(eligibility, artifacts, *, head, dirty, repo_root):
    """An unchanged failed candidate needs a reason to repeat its checks.

    This only narrows existing eligibility. Changed candidates still pass
    through the normal scope, verification, review, and receipt checks.
    """
    if eligibility.retry_pipeline != 'eligible':
        return eligibility
    evidence = [node for _, node in artifacts if node.type == 'Evidence'
                and isinstance(node.payload.get('observations'), list)]
    latest = max(evidence, key=lambda node: (node.created_at, node.id), default=None)
    if (latest is None or latest.payload.get('passed') is not False or dirty is True
            or not head or latest.payload.get('head_commit') != head):
        return eligibility
    failed = _failed_observations(latest.payload['observations'])
    if not failed:
        return eligibility
    cause = classify_verification_failure(failed)
    text = '\n'.join(_diagnostics(item) for item in failed)
    raw = '\n'.join(str(item.get(key) or '') for item in failed for key in ('stdout_tail', 'stderr_tail'))
    packages = re.findall(r"no module named ['\"]([a-zA-Z_][\w.]*)['\"]", raw, re.I)
    missing_only = all(_observation_cause(item) == CAUSE_ENVIRONMENT_MISSING_TOOL
                       or 'no module named' in _diagnostics(item) for item in failed)
    if cause == CAUSE_MISSING_TEST_MODULE:
        reason = ('A verification command names a test module that does not exist in this '
                  'candidate, so a retry fails the same way. Re-plan with a corrected '
                  'specification that names existing test modules or creates the missing one.')
    elif (packages or cause == CAUSE_ENVIRONMENT_MISSING_TOOL) and missing_only and 'assertionerror' not in text:
        from .verification_preflight import _check_command
        from .verification_readiness import command_findings
        commands = [list(item.get('argv') or []) for item in failed]
        findings = [finding for index, argv in enumerate(commands)
                    for finding in _check_command(index, argv, repo_root=repo_root)
                    if finding['severity'] == 'blocking']
        findings.extend(command_findings(commands, repo_root, required_packages=packages))
        if not findings:
            return replace(eligibility, reason='The previously missing verification dependency now resolves in the selected runtime. Resume verification and review of the retained candidate.')
        reason = findings[0]['message']
    elif cause in ENVIRONMENT_RECOVERY_CAUSES:
        return replace(eligibility, reason=f'Recorded verification infrastructure failure: {cause}. The retained candidate remains bound; retry must produce fresh verification and review evidence.')
    elif _one_impact_added_failure(evidence, failed, artifacts, head):
        return replace(eligibility, reason='Only checks the test-impact closure added (not the spec\'s own) failed, once, at this head. One re-run of the retained candidate decides between a flaky check and a real regression; a second failure needs a re-plan.')
    elif any(marker in text for marker in ('operation not permitted', 'permission denied', 'sandbox blocked')):
        reason = 'The recorded check was denied by its verification environment. Correct its permitted operations or proof phase before retrying.'
    else:
        reason = 'This exact candidate already failed its verification commands. Repair the retained candidate or create a corrected specification before retrying the same checks.'
    return replace(eligibility, recommended_action='replan', retry_pipeline='ineligible',
                   rejection_code='retry.verification_unchanged', reason=reason)
