"""Pure, read-only diagnosis and proposal data for a red deploy gate.

Callers provide the gate transcript and observation facts, optionally backed
by a bounded diagnostics sidecar. This module has no execution authority and never lands,
submits, measures, or otherwise applies a proposal.  In particular, the
``argv`` values below are inert plan data for an ask-first operator action.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import posixpath
import re
from typing import Any, Iterable

from .ids import content_digest
from .verification_preflight import (
    DRIFT_GATES,
    PROOF_MANIFEST,
    SLOPCHECK_BASELINES,
)

CLASSIFICATIONS = frozenset({
    "stale_pin", "unpaid_toll", "flake", "real_defect",
})
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DIAGNOSTICS_LIMIT = 8 * 1024 * 1024
_UNAVAILABLE_EVIDENCE = {"Fly/local aggregate failure", "unresolved local shard evidence",
                         "See diagnostics_artifact"}
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([a-z0-9_]*(?:token|password|secret|api[_-]?key|authorization|credential)"
    r"[a-z0-9_]*)([\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)")

_STATUS_LINE_RE = re.compile(r"^gate shard status:\s*(.+)$", re.MULTILINE)
_STATUS_ITEM_RE = re.compile(
    r"(\d+):(.+?)\[([^]]*)\](?=\s+\d+:|$)")
_OUTPUT_SECTION_RE = re.compile(
    r"^=== shard (\d+)/(\d+) full output ===\s*$", re.MULTILINE)
_FAILURE_RE = re.compile(r"^(?:FAIL|ERROR):\s+(.+)$", re.MULTILINE)
_PASS_LANE_RE = re.compile(r"^shard (\d+)/(\d+) PASS\b", re.MULTILINE)
_TESTS_MODULE_RE = re.compile(r"\btests[./](test_[A-Za-z0-9_]+)(?:\.py)?\b")
_PLAIN_MODULE_RE = re.compile(r"\b(test_[A-Za-z0-9_]+)\b")
_RATCHET_MEASURE_RE = re.compile(
    r"structure ratchet:\s+(.+?)\s+"
    r"(near_clone_lines|high_cc_functions|high_cc_mass|loc)\s+"
    r"(grew|baseline is stale)\b",
    re.IGNORECASE,
)


def _valid_failure_rows(rows: Any) -> bool:
    return bool(isinstance(rows, list) and rows and all(
        isinstance(row, dict)
        and set(row) == {"module", "test", "evidence"}
        and all(isinstance(row[key], str) and row[key]
                for key in ("module", "test", "evidence"))
        for row in rows))


def _diagnostics_failures(verdict: dict, evidence_root: Path | None) -> list[dict]:
    if evidence_root is None:
        raise ValueError("no evidence root")
    root = evidence_root.resolve(strict=True)
    path = Path(verdict["diagnostics_artifact"])
    if ".." in path.parts:
        raise ValueError("unsafe diagnostics path")
    path = path if path.is_absolute() else root / path
    # Inspect the lexical path before resolving, including directory symlinks.
    if not path.is_relative_to(root):
        raise ValueError("diagnostics path outside evidence root")
    relative = path.relative_to(root)
    if any(part.is_symlink() for part in (path, *path.parents) if part != root
           and root in part.parents):
        raise ValueError("symlink diagnostics path")
    if not relative.parts or not path.resolve(strict=True).is_relative_to(root):
        raise ValueError("unsafe diagnostics path")
    if not path.is_file():
        raise ValueError("diagnostics is not a regular file")
    if path.stat().st_size > _DIAGNOSTICS_LIMIT:
        raise ValueError("diagnostics size exceeds limit")
    with path.open("rb", buffering=0) as stream:
        data = stream.read(_DIAGNOSTICS_LIMIT)
        # Detect growth without reading a byte beyond the budget.
        if stream.seek(0, 2) > _DIAGNOSTICS_LIMIT:
            raise ValueError("diagnostics size exceeds limit")
    if hashlib.sha256(data).hexdigest() != verdict.get("diagnostics_sha256"):
        raise ValueError("diagnostics digest mismatch")
    diagnostics = json.loads(data)
    if not isinstance(diagnostics, dict) or diagnostics.get("schema") != "agentos.gate-diagnostics.v1":
        raise ValueError("wrong diagnostics schema")
    rows = diagnostics.get("failures")
    if not _valid_failure_rows(rows):
        raise ValueError("malformed diagnostics rows")
    return rows


def redact_diagnostics(value):
    """Redact credential-shaped strings before evidence is persisted or sensed."""
    from .flight_recorder import redact
    from .runner.remote import redact_secret_material
    if isinstance(value, str):
        return _SECRET_ASSIGNMENT.sub(r"\1\2<redacted>", redact_secret_material(redact(value)))
    if isinstance(value, list):
        return [redact_diagnostics(item) for item in value]
    if isinstance(value, dict):
        return {key: ("<redacted>" if _SECRET_ASSIGNMENT.match(str(key) + "=value")
                      else redact_diagnostics(item)) for key, item in value.items()}
    return value


def release_failures(checks, failures):
    """Normalize recorded worker failures without inventing absent tracebacks."""
    rows = []
    for failure in failures:
        if not isinstance(failure, dict):
            continue
        if _valid_failure_rows([failure]):
            rows.append(dict(failure))
            continue
        test, detail = failure.get("test"), failure.get("detail")
        if not isinstance(test, str) or not isinstance(detail, str) or not detail:
            continue
        matches = [check for check in checks if test == check
                   or test.startswith("tests." + check + ".")
                   or test == "tests." + check]
        if len(matches) == 1:
            rows.append({"module": matches[0], "test": test, "evidence": detail})
    return redact_diagnostics(rows)


def receipt_diagnostics_binding(repository_identity, candidate, verdict):
    """Associate diagnostic bytes with the same candidate as the gate receipt."""
    return {"schema": "agentos.deploy-diagnostics-binding.v1",
            "repository_identity": repository_identity, "candidate": candidate,
            "verdict_digest": content_digest(verdict)}


def _fixed_json(root, relative):
    """Read a bounded regular artifact, rejecting symlinks at every component."""
    path = root / relative
    if any(part.is_symlink() for part in (path, *path.parents)
           if part == root or root in part.parents):
        raise ValueError("symlink_artifact")
    if not path.is_file() or path.stat().st_size > _DIAGNOSTICS_LIMIT:
        raise ValueError("artifact_missing_or_oversized")
    with path.open("rb", buffering=0) as stream:
        data = stream.read(_DIAGNOSTICS_LIMIT)
        if stream.seek(0, 2) > _DIAGNOSTICS_LIMIT:
            raise ValueError("artifact_oversized")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("artifact_malformed")
    return value


def _legacy_repository_matches(root, repository_identity):
    from .repo_identity import normalize_origin
    attestation = _fixed_json(root, "continuous-deploy.json")
    remote = attestation.get("remote") or {}
    return repository_identity in (
        attestation.get("source_repository"), attestation.get("checkout"),
        normalize_origin(remote.get("url", "")))


def _attempt_diagnostics(verdict):
    """Keep earlier evidence useful without crediting it to the final attempt."""
    rerun = verdict.get("rerun") or {}
    initial = verdict.get("checks") or [rerun.get("first_attempt")]
    attempts = []
    for label, source, rows in (("initial", "checks", initial),
                                ("rerun", "rerun.checks", rerun.get("checks", []))):
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            failures = [failure for failure in release_failures(
                row.get("checks", []), row.get("failures", []))
                if failure["evidence"] not in _UNAVAILABLE_EVIDENCE]
            if failures or row.get("failing_tests") or row.get("failed_modules") or row.get('proof_artifacts'):
                attempts.append({"attempt": label,
                    "source": f"{source}[{index}]" if verdict.get("checks") or label == "rerun"
                              else "rerun.first_attempt",
                    "exit_code": row.get("exit_code"),
                    "failing_tests": row.get("failing_tests", []),
                    "recorded_failure_evidence_complete": row.get("failure_evidence_complete"),
                    "failures": failures,
                    **({'proof_artifacts': row['proof_artifacts']} if row.get('proof_artifacts') else {})})
    return attempts


def candidate_diagnostics(state_root, candidate, *, repository_identity):
    """Read fixed candidate artifacts only; an observation never grants authority.

    Old receipts can prove their own summary, but cannot bind an adjacent
    verdict. In that case the missing association is reported explicitly.
    """
    if not isinstance(candidate, str) or not _SHA_RE.fullmatch(candidate):
        raise ValueError("candidate_sha_required")
    root = Path(state_root).absolute()
    directory = Path("verification-evidence/deploy")
    observed = {"schema": "agentos.brain-gate-diagnostics.v1", "candidate": candidate,
                "complete": False, "failures": []}
    try:
        receipt = _fixed_json(root, directory / f"{candidate}.json")
        binding = receipt.get("binding") or {}
        result = receipt.get("result") or {}
        association = receipt.get("diagnostics_binding")
        if receipt.get("schema") != "agentos.deploy-gate-receipt.v1" or binding.get("head_commit") != candidate:
            raise ValueError("receipt_candidate_mismatch")
        if association is None:
            if not _legacy_repository_matches(root, repository_identity):
                raise ValueError("repository_mismatch")
            reason = "legacy_receipt_has_no_verdict_binding"
        else:
            if association.get("repository_identity") != repository_identity:
                raise ValueError("repository_mismatch")
            verdict = _fixed_json(root, directory / f"{candidate}.verdict.json")
            if association != receipt_diagnostics_binding(repository_identity, candidate, verdict):
                raise ValueError("verdict_binding_mismatch")
            projection = project_verdict(verdict, evidence_root=root / directory)
            observed.update(projection)
            if (verdict.get("passed") is True and verdict.get("complete") is True
                    and result.get("passed") is True and result.get("exit_code") == 0
                    and not verdict.get("failed_modules") and not verdict.get("wedged_modules")
                    and not verdict.get("failures") and not verdict.get("failing_tests")):
                observed["complete"] = True
            reason = "failure_details_not_recorded_or_incomplete"
            observed["sources"] = {"receipt_digest": content_digest(receipt),
                                   "verdict_digest": content_digest(verdict)}
            observed["attempts"] = _attempt_diagnostics(verdict)
        observed["gate_result"] = {key: result.get(key) for key in (
            "passed", "exit_code", "failed_modules", "wedged_modules", "failing_tests",
            "shard_execution_sources", "infrastructure_blockers")}
        if not observed["complete"]:
            observed["unavailable_reason"] = reason
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        # No artifact contents or paths escape a failed binding check.
        return {"schema": observed["schema"], "candidate": candidate,
                "complete": False, "failures": [],
                "unavailable_reason": "artifacts_unavailable_or_binding_invalid"}
    return redact_diagnostics(observed)


def project_verdict(
    verdict: dict[str, Any] | None, *, evidence_root: Path | None = None,
) -> dict[str, Any] | None:
    """Validate and project one exact-main red verdict for Brain sensing."""
    if not isinstance(verdict, dict):
        return None
    failures = verdict.get("failures")
    modules = verdict.get("failed_modules")
    tests = verdict.get("failing_tests")
    wedged = verdict.get("wedged_modules")
    rows_valid = bool(
        _valid_failure_rows(failures)
        and isinstance(modules, list) and modules
        and isinstance(tests, list) and tests
        and isinstance(wedged, list)
        and all(isinstance(value, str) and value
                for value in [*modules, *tests, *wedged])
        and not any(row["evidence"] in _UNAVAILABLE_EVIDENCE for row in failures)
        and set(tests) == {row["test"] for row in failures}
        and set(modules) == {row["module"] for row in failures}
        and not wedged)
    complete = bool(
        verdict.get("schema") == "agentos.gate-verdict.v1"
        and verdict.get("passed") is False and rows_valid
        # An explicit writer marker of incompleteness (inline evidence
        # overflow) always wins: the retained subset can look internally
        # consistent and still be a truncated view of the real failure set.
        and verdict.get("complete", True) is not False
        and verdict.get("failure_evidence_complete", True) is not False)
    projected = {
        "digest": content_digest(verdict),
        "complete": complete,
        "failed_modules": list(modules or []),
        "failing_tests": list(tests or []),
        "wedged_modules": list(wedged or []),
        "failures": list(failures or []) if complete else [],
    }
    diagnostics_artifact = verdict.get("diagnostics_artifact")
    if isinstance(diagnostics_artifact, str) and diagnostics_artifact:
        projected["diagnostics_artifact"] = diagnostics_artifact
        diagnostics_digest = verdict.get("diagnostics_sha256")
        if isinstance(diagnostics_digest, str) and diagnostics_digest:
            projected["diagnostics_sha256"] = diagnostics_digest
        if verdict.get("complete") is False or any(
                isinstance(row, dict) and row.get("evidence") == "See diagnostics_artifact"
                for row in failures or []):
            projected["complete"], projected["failures"] = False, []
            projected["diagnostics_resolved"] = False
            try:
                rows = _diagnostics_failures(verdict, evidence_root)
                resolved = project_verdict({
                    **verdict, "complete": True, "failures": rows,
                    "failed_modules": sorted({row["module"] for row in rows}),
                    "failing_tests": list(dict.fromkeys(row["test"] for row in rows)),
                })
                if not resolved["complete"]:
                    raise ValueError("invalid red verdict")
                for key in ("complete", "failures", "failed_modules", "failing_tests"):
                    projected[key] = resolved[key]
                projected["diagnostics_resolved"] = True
            except (OSError, ValueError, RuntimeError) as exc:
                # Keep errors short and avoid exposing full filesystem paths.
                projected["diagnostics_error"] = (
                    str(exc)[:80] if type(exc) is ValueError
                    else "diagnostics unreadable or malformed")
    return projected


def deploy_receipt_passed(
    receipt: dict[str, Any] | None, candidate_sha: str | None,
) -> bool:
    """Return whether a deploy receipt proves the exact candidate passed."""
    if not isinstance(receipt, dict):
        return False
    result = receipt.get("result")
    binding = receipt.get("binding")
    return bool(
        receipt.get("schema") == "agentos.deploy-gate-receipt.v1"
        and isinstance(result, dict) and result.get("passed") is True
        and result.get("exit_code") == 0
        and isinstance(binding, dict)
        and binding.get("head_commit") == candidate_sha)


def project_deploy_evidence(
    receipt: dict[str, Any] | None,
    verdict: dict[str, Any] | None,
    candidate_sha: str | None,
    *, evidence_root: Path | None = None,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
    """Return the three deploy fields consumed by the Operator board."""
    result = receipt.get("result") if isinstance(receipt, dict) else None
    return (
        deploy_receipt_passed(receipt, candidate_sha),
        result if isinstance(result, dict) else None,
        project_verdict(verdict, evidence_root=evidence_root),
    )


def _module_from_failure(line: str) -> str | None:
    match = _TESTS_MODULE_RE.search(line)
    if match:
        return match.group(1)
    match = _PLAIN_MODULE_RE.search(line)
    return match.group(1) if match else None


def _failure_records(output: str, lane: int | None) -> list[dict[str, Any]]:
    records = []
    matches = list(_FAILURE_RE.finditer(output))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(output)
        boundary = re.search(r"^(?:={5,}|Ran\s+\d+\s+tests?\b)",
                             output[match.end():end], re.MULTILINE)
        if boundary:
            end = match.end() + boundary.start()
        evidence = output[match.start():end].strip()
        module = _module_from_failure(match.group(1))
        records.append({
            "lane": lane,
            "module": module,
            "test": match.group(1).strip(),
            "evidence": evidence,
        })
    return records


def parse_gate_log(text: str) -> dict[str, Any]:
    """Enumerate evidenced red lanes/modules and expose censorship plainly.

    A censored result never claims completeness.  Its ``red_modules`` are the
    failures observed before interruption, and ``red_list_is_floor`` tells a
    caller that more reds may exist in work the sharded gate did not finish.
    """
    transcript = str(text)
    lanes: dict[int, dict[str, Any]] = {}
    reasons: list[str] = []

    status_match = _STATUS_LINE_RE.search(transcript)
    if status_match:
        for match in _STATUS_ITEM_RE.finditer(status_match.group(1)):
            lane = int(match.group(1))
            status = match.group(2).strip()
            modules = [] if match.group(3) == "(empty)" else [
                item for item in match.group(3).split(",") if item
            ]
            if status == "exit=0":
                verdict = "green"
                exit_code: int | None = 0
            elif status.startswith("exit="):
                verdict = "red"
                code_match = re.match(r"exit=(-?\d+)", status)
                exit_code = int(code_match.group(1)) if code_match else None
            else:
                verdict = "incomplete"
                exit_code = None
            lanes[lane] = {
                "lane": lane, "verdict": verdict, "status": status,
                "exit_code": exit_code, "modules": modules,
                "red_modules": [],
            }
            lowered = status.lower()
            if status in {"STOPPED_AFTER_FAILURE", "NOT_STARTED"}:
                reasons.append(f"shard_{lane}_{status.lower()}")
            elif exit_code is not None and exit_code < 0:
                reasons.append(f"shard_{lane}_killed_exit_{exit_code}")
            elif any(marker in lowered for marker in ("wedged", "hung", "killed")):
                reasons.append(f"shard_{lane}_interrupted")

    sections = list(_OUTPUT_SECTION_RE.finditer(transcript))
    failures: list[dict[str, Any]] = []
    for index, section in enumerate(sections):
        lane = int(section.group(1))
        end = sections[index + 1].start() if index + 1 < len(sections) else len(transcript)
        records = _failure_records(transcript[section.end():end], lane)
        failures.extend(records)
        if lane not in lanes:
            lanes[lane] = {
                "lane": lane, "verdict": "red", "status": "failure_output",
                "exit_code": None, "modules": [], "red_modules": [],
            }
        lanes[lane]["red_modules"] = sorted({
            record["module"] for record in records if record["module"]
        })

    if not sections:
        failures = _failure_records(transcript, None)

    for match in _PASS_LANE_RE.finditer(transcript):
        lane = int(match.group(1))
        lanes.setdefault(lane, {
            "lane": lane, "verdict": "green", "status": "PASS",
            "exit_code": 0, "modules": [], "red_modules": [],
        })

    lowered = transcript.lower()
    interruption_markers = {
        "cause=wedged_shard": "wedged_shard",
        "hung shard": "hung_shard",
        "killed shard": "killed_shard",
        "shard launch/crash error": "shard_launch_or_crash",
        "not all 10 shards launched": "not_all_shards_launched",
    }
    for marker, reason in interruption_markers.items():
        if marker in lowered:
            reasons.append(reason)
    if re.search(r"\b(?:shard\b[^\n]*(?:hung|killed|wedged)|"
                 r"(?:hung|killed|wedged)[^\n]*\bshard)\b", lowered):
        reasons.append("interrupted_shard")
    if re.search(r"not all \d+ shards launched", lowered):
        reasons.append("not_all_shards_launched")
    started = bool(re.search(r"^gate:\s+\d+\s+shards\b", transcript, re.MULTILINE))
    terminal = bool(re.search(
        r"^(?:gate: PASS\b|test gate failed:)", transcript, re.MULTILINE))
    if started and not terminal:
        reasons.append("log_ended_mid_run")

    red_lanes = sorted({
        lane for lane, item in lanes.items() if item["verdict"] == "red"
    } | {record["lane"] for record in failures if record["lane"] is not None})
    red_modules = sorted({
        record["module"] for record in failures if record["module"]
    })
    censored = bool(reasons)
    if red_lanes or failures or "test gate failed:" in transcript:
        verdict = "red"
    elif re.search(r"^gate: PASS\b", transcript, re.MULTILINE):
        verdict = "green"
    else:
        verdict = "unknown"
    return {
        "verdict": verdict,
        "lanes": [lanes[key] for key in sorted(lanes)],
        "red_lanes": red_lanes,
        "red_modules": red_modules,
        "reds": failures,
        "truncated": censored,
        "censored": censored,
        "red_list_is_floor": censored,
        "red_list_complete": not censored,
        "truncation_reasons": sorted(set(reasons)),
    }


def reproduction_plan(
    candidate_sha: str,
    gate_result: dict[str, Any],
    *,
    scratch_clone: str,
    live_deploy_checkout: str,
    canonical_checkout: str,
    clone_source: str | None = None,
) -> dict[str, Any]:
    """Return inert argv data for exact-SHA reproduction in a fresh clone."""
    sha = str(candidate_sha).strip()
    locations = [
        posixpath.normpath(str(location))
        for location in (scratch_clone, live_deploy_checkout, canonical_checkout)
    ]
    if not sha:
        raise ValueError("candidate_sha is required")
    if any(not location.strip() for location in locations) or len(set(locations)) != 3:
        raise ValueError(
            "scratch clone, live deploy checkout, and canonical checkout "
            "must be three distinct locations")
    source = str(clone_source or locations[2])
    commands = [["python3", "tools/test_gate.py"]]
    if bool(gate_result.get("truncated") or gate_result.get("censored")):
        commands.append(["python3", "-m", "unittest", "discover"])
    return {
        "candidate_sha": sha,
        "fresh_scratch_clone": True,
        "scratch_clone": locations[0],
        "excluded_checkouts": locations[1:],
        "isolation": {
            "distinct_from_live_deploy_checkout": True,
            "distinct_from_canonical_checkout": True,
        },
        "preparation": [
            {"operation": "fresh_clone", "argv": [
                "git", "clone", "--no-local", source, locations[0],
            ]},
            {"operation": "detach_exact_candidate", "argv": [
                "git", "-C", locations[0], "checkout", "--detach", sha,
            ]},
        ],
        "verification_commands": commands,
        "unsharded_discover_escalation": bool(
            gate_result.get("truncated") or gate_result.get("censored")),
        "executes": False,
    }


def _red_fields(red: dict[str, Any] | str) -> tuple[str, str, str]:
    if isinstance(red, str):
        evidence = red
        module = _module_from_failure(red) or ""
        return module, red.strip(), evidence
    evidence = str(red.get("evidence") or red.get("gate_evidence") or "")
    module = str(red.get("module") or red.get("suite") or "")
    test = str(red.get("test") or red.get("test_id") or evidence)
    return module.removeprefix("tests."), test, evidence


def _is_green_reobservation(
    observation: dict[str, Any], *, sha: str, module: str, test: str,
) -> bool:
    observed_sha = str(observation.get("candidate_sha") or observation.get("sha") or "")
    observed_module = str(observation.get("module") or observation.get("suite") or "")
    observed_test = str(observation.get("test") or observation.get("test_id") or "")
    green = observation.get("green") is True or observation.get("passed") is True \
        or str(observation.get("verdict") or observation.get("status") or "").lower() \
        in {"green", "pass", "passed"}
    return bool(
        sha and observed_sha == sha and green
        and observed_module.removeprefix("tests.") == module
        and observed_test == test
    )


def classify_red(
    red: dict[str, Any] | str,
    observation_facts: dict[str, Any] | None = None,
    *,
    candidate_sha: str | None = None,
    green_reobservations: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Return exactly one conservative classification for one evidenced red."""
    facts = dict(observation_facts or {})
    sha = str(candidate_sha or facts.get("candidate_sha") or "")
    module, test, evidence = _red_fields(red)
    marker: str
    classification: str
    pinning_file: str | None = None
    green_evidence: dict[str, Any] | None = None
    movement = _RATCHET_MEASURE_RE.search(evidence)
    moved_facts = facts.get("moved_measures")

    if movement or (moved_facts and (
            "LiveBaselinesTest" in evidence
            or module == "test_structure_ratchet")):
        classification = "unpaid_toll"
        marker = movement.group(0) if movement else (
            "LiveBaselinesTest" if "LiveBaselinesTest" in evidence
            else "test_structure_ratchet")
        pinning_file = SLOPCHECK_BASELINES
    elif "NativeProofFreshnessTest" in evidence:
        classification = "stale_pin"
        marker = "NativeProofFreshnessTest"
        pinning_file = str(facts.get("pinning_file") or PROOF_MANIFEST)
    elif module in DRIFT_GATES:
        classification = "stale_pin"
        marker = module
        pinning_file = str(
            facts.get("pinning_file") or f"tests/{module}.py")
    else:
        observations = list(green_reobservations)
        observations.extend(facts.get("green_reobservations") or [])
        single = facts.get("green_reobservation")
        if isinstance(single, dict):
            observations.append(single)
        green = next((item for item in observations if _is_green_reobservation(
            item, sha=sha, module=module, test=test)), None)
        if green is not None:
            classification = "flake"
            marker = "same_test_same_sha_green_reobservation"
            green_evidence = dict(green)
        else:
            classification = "real_defect"
            marker = "conservative_default"

    assert classification in CLASSIFICATIONS
    result = {
        "classification": classification,
        "suite": module,
        "test": test,
        "candidate_sha": sha,
        "matched_marker": marker,
        "gate_evidence": evidence,
        "pinning_file": pinning_file,
        "evidence": {
            "failing_suite": module,
            "matched_marker": marker,
            "gate_evidence": evidence,
            "green_reobservation": green_evidence,
        },
    }
    if movement:
        result["moved_measure"] = {
            "subject": movement.group(1), "measure": movement.group(2),
            "movement": movement.group(3).lower(),
        }
    return result


def diagnose_gate(gate: dict[str, Any]) -> dict[str, Any] | None:
    """Return one candidate-bound repair episode from the projected verdict."""
    if not isinstance(gate, dict) or gate.get("status") != "failed":
        return None
    candidate = str(gate.get("commit") or "")
    verdict = gate.get("verdict")
    if not _SHA_RE.fullmatch(candidate) or not isinstance(verdict, dict):
        return None
    verdict_digest = str(verdict.get("digest") or "")
    if not _DIGEST_RE.fullmatch(verdict_digest):
        return None
    failures = verdict.get("failures")
    complete = verdict.get("complete") is True
    if not complete or not isinstance(failures, list) or not failures:
        return {
            "candidate_sha": candidate,
            "verdict_digest": verdict_digest,
            "complete": False,
            "disposition": "reobserve_complete_gate",
            "summary": (
                "The exact-main gate is red, but its failure evidence is "
                "incomplete; no repair Work may be created."),
            "diagnoses": [],
            "proposed_action": None,
        }
    diagnoses = [
        classify_red(row, {"candidate_sha": candidate})
        for row in failures if isinstance(row, dict)
    ]
    if len(diagnoses) != len(failures):
        return None
    return {
        "candidate_sha": candidate,
        "verdict_digest": verdict_digest,
        "complete": True,
        "disposition": "queue_repair_work",
        "summary": (
            f"The exact-main gate has {len(diagnoses)} complete, "
            "candidate-bound failure record(s)."),
        "diagnoses": diagnoses,
        "proposed_action": {
            "action": "queue_gate_repair",
            "target": {
                "candidate_sha": candidate,
                "verdict_digest": verdict_digest,
            },
            "rationale": (
                "Create one repair Work item from the complete exact-main "
                "gate verdict, then plan it through the normal Oracle path."),
        },
    }


def repair_idea_text(diagnosis: dict[str, Any]) -> str:
    """Render the exact gate evidence as one focused, model-neutral Work item."""
    if (diagnosis.get("complete") is not True
            or diagnosis.get("disposition") != "queue_repair_work"):
        raise ValueError("complete gate diagnosis required")
    candidate = str(diagnosis.get("candidate_sha") or "")
    verdict_digest = str(diagnosis.get("verdict_digest") or "")
    rows = diagnosis.get("diagnoses")
    if (not _SHA_RE.fullmatch(candidate)
            or not _DIGEST_RE.fullmatch(verdict_digest)
            or not isinstance(rows, list) or not rows):
        raise ValueError("candidate-bound gate evidence required")
    evidence_blocks = []
    suites = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("gate diagnosis row invalid")
        suite = str(row.get("suite") or "")
        test = str(row.get("test") or "")
        evidence = str(row.get("gate_evidence") or "")
        classification = str(row.get("classification") or "")
        if not suite or not test or not evidence or classification not in CLASSIFICATIONS:
            raise ValueError("gate diagnosis row incomplete")
        suites.append(suite)
        evidence_blocks.append(
            f"- Suite: {suite}\n  Test: {test}\n"
            f"  Classification: {classification}\n"
            f"  Evidence:\n{evidence}")
    commands = " ".join(f"tests.{suite.removeprefix('tests.')}" for suite in sorted(set(suites)))
    return (
        f"Repair exact-main gate failure at {candidate}\n\n"
        "What we’re working on\n\n"
        f"Outcome: fix every failure in exact-main verdict {verdict_digest} "
        f"for candidate {candidate}. Preserve unrelated behavior.\n\n"
        "Observed gate evidence:\n" + "\n\n".join(evidence_blocks) + "\n\n"
        "Constraints: treat this verdict as the complete red list. Do not "
        "add unrelated cleanup, change product behavior to satisfy a stale "
        "expectation, or weaken a test. If an expectation or generated proof "
        "is stale, update only the authority it pins and preserve the observed "
        "behavior. There is no file-count, diff-line, token, or elapsed-time "
        "ceiling.\n\n"
        "Acceptance: every observed failing test passes, the candidate-bound "
        "failure is resolved, and focused verification includes: "
        f"python3 -m unittest {commands}."
    )


def _ask_first(action: str) -> dict[str, Any]:
    return {
        "action": action,
        "ask_first": True,
        "authorization": {"mode": "ask_first", "required": True},
        "autonomous": False,
    }


def toll_rerecord_proposal(
    moved_measures: Iterable[dict[str, Any] | str],
    composed_tree_sha: str,
    *,
    update_rule: str,
) -> dict[str, Any]:
    """Build an ask-first baseline re-record proposal; apply nothing."""
    measures = [dict(item) if isinstance(item, dict) else {"measure": str(item)}
                for item in moved_measures]
    if not measures:
        raise ValueError("at least one moved measure is required")
    if not str(composed_tree_sha).strip() or not str(update_rule).strip():
        raise ValueError("composed_tree_sha and update_rule are required")
    return {
        **_ask_first("propose_toll_rerecord"),
        "baseline_file": SLOPCHECK_BASELINES,
        "writable_paths": [SLOPCHECK_BASELINES],
        "composed_tree_sha": str(composed_tree_sha),
        "measure_tree": str(composed_tree_sha),
        "moved_measures": measures,
        "update_rule": str(update_rule),
        "proposal": (
            f"Measure composed tree {composed_tree_sha} and re-record each "
            f"moved measure in {SLOPCHECK_BASELINES} under that file's "
            f"update_rule: {update_rule}"
        ),
        "executes": False,
    }


def fix_forward_spec(
    diagnosis: dict[str, Any],
) -> dict[str, Any]:
    """Build a one-file, ask-first stale-pin fix-forward spec as pure data."""
    if diagnosis.get("classification") != "stale_pin":
        raise ValueError("fix_forward_spec requires a stale_pin diagnosis")
    pinning_file = str(diagnosis.get("pinning_file") or "").strip()
    evidence = str(diagnosis.get("gate_evidence") or "")
    suite = str(diagnosis.get("suite") or "").removeprefix("tests.")
    if not pinning_file or not evidence or not suite:
        raise ValueError("stale-pin diagnosis lacks pinning file, evidence, or suite")
    command_module = suite if suite.startswith("tests.") else f"tests.{suite}"
    return {
        **_ask_first("propose_fix_forward_spec"),
        "goal": f"Fix the stale {suite} gate pin at the red candidate SHA",
        "outcome": (
            f"Update only {pinning_file} so {suite} reflects the composed "
            "tree and the exact red gate evidence is resolved."
        ),
        "why": "The deploy gate produced deterministic stale-pin evidence.",
        "included_scope": [
            f"Update the stale pin in {pinning_file}.",
            f"Preserve this gate evidence verbatim:\n{evidence}",
        ],
        "excluded_scope": [
            "No product-source changes, execution, submission, landing, or unrelated cleanup.",
        ],
        "success_criteria": [
            f"{suite} passes against the same composed behavior.",
            "The verbatim red evidence is addressed by the one-file pin update.",
        ],
        "writable_paths": [pinning_file],
        "verification_commands": [["python3", "-m", "unittest", command_module]],
        "gate_evidence": evidence,
        "candidate_sha": diagnosis.get("candidate_sha"),
        "executes": False,
    }
