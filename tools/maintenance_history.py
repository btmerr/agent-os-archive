"""Read native deployment receipts without exporting the operational graph.

The bounded window uses artifact modification time, not a fabricated run time.
Only the retained attempts are observable. Runner consumption is unknown.
"""
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re

from agentos.brain_gate import _fixed_json, receipt_diagnostics_binding
from agentos.ids import content_digest
from agentos.maintenance_ci import classify_test_failures, rank_ci_opportunities


def _seconds(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def collect(state_root, *, repository_identity, days=7, limit=200, as_of=None):
    """Project fixed, digest-associated receipts; invalid sources stay missing."""
    if type(days) not in (int, float) or not math.isfinite(days) or not 0 < days <= 365:
        raise ValueError("maintenance.invalid_window")
    if type(limit) is not int or not 1 <= limit <= 2000:
        raise ValueError("maintenance.invalid_limit")
    now = datetime.now(timezone.utc).timestamp() if as_of is None else as_of
    if _seconds(now) is None or not repository_identity:
        raise ValueError("maintenance.invalid_identity_or_time")
    root = Path(state_root).absolute()
    directory = Path("verification-evidence/deploy")
    if not (root / directory).is_dir():
        raise ValueError("maintenance.native_evidence_directory_unavailable")
    paths = []
    for index, path in enumerate((root / directory).glob("*.json")):
        if index >= 20_000:
            raise ValueError("maintenance.artifact_inventory_exceeds_limit")
        if re.fullmatch(r"[0-9a-f]{40,64}\.json", path.name):
            modified = path.lstat().st_mtime
            if now - days * 86400 <= modified <= now:
                paths.append((modified, path.name))
    paths.sort(reverse=True)
    runs, records, sources, unavailable, findings = [], [], [], [], []
    for modified, name in paths[:limit]:
        candidate = name.removesuffix(".json")
        try:
            receipt = _fixed_json(root, directory / name)
            binding = receipt["binding"]
            if (receipt.get("schema") != "agentos.deploy-gate-receipt.v1"
                    or binding.get("head_commit") != candidate
                    or not re.fullmatch(r"[0-9a-f]{40,64}", str(binding.get("tree", "")))
                    or not re.fullmatch(r"[0-9a-f]{64}", str(binding.get("environment", "")))):
                raise ValueError("receipt_identity_missing")
            verdict = _fixed_json(root, directory / (candidate + ".verdict.json"))
            if receipt.get("diagnostics_binding") != receipt_diagnostics_binding(
                    repository_identity, candidate, verdict):
                raise ValueError("verdict_association_invalid")
            ref = str(directory / name) + "#" + content_digest(receipt)
            verdict_ref = str(directory / (candidate + ".verdict.json")) + "#" + content_digest(verdict)
            sources.append({"candidate": candidate, "receipt": ref, "verdict": verdict_ref,
                            "artifact_modified_at": modified})
            runs.append({"run_id": candidate + ":retained-gate", "workflow_id": "native-deploy-gate",
                         "source_ref": ref, "runner_seconds": None,
                         "wall_seconds": _seconds(receipt.get("result", {}).get("duration_seconds"))})
            records.extend(_records(candidate, binding, verdict, verdict_ref))
            try:
                release = _fixed_json(root, directory / (candidate + ".release.json"))
                timing = receipt.get("deployment_timing") or {}
                if (release.get("commit") == candidate and release.get("status") == "deployed"
                        and timing.get("outcome") == "releasing"):
                    findings.append({"kind": "completed_release_has_pending_timing", "candidate": candidate,
                        "source_refs": [ref, str(directory / (candidate + ".release.json")) + "#" + content_digest(release)],
                        "measured_duration_seconds": None,
                        "reason": "the restart separates the two process clocks"})
            except (OSError, ValueError):
                pass  # An absent release observation is not a failed release.
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unavailable.append({"candidate": candidate, "reason": "artifacts_unavailable_or_binding_invalid"})
        if len(records) > 10_000:
            raise ValueError("maintenance.observation_budget_exceeded_reduce_window_or_limit")
    report = {"schema": "agentos.maintenance-native-history.v1", "as_of": now, "window_days": days,
        "window_basis": "retained_artifact_mtime", "truncated": len(paths) > limit,
        "history_complete": False, "opportunities": [],
        "retained_candidates_in_window": len(paths), "sources": sources,
        "coverage": {"valid_candidates": len(sources), "selected_candidates": min(limit, len(paths))},
        "unavailable": unavailable, "runs": runs, "records": records, "findings": findings,
        "ci": rank_ci_opportunities(runs, [], window_days=days),
        "flakes": classify_test_failures(records), "automatic_execution": False,
        "limitations": ["Earlier overwritten gate receipts are unavailable.",
            "Module results do not establish individual passing test results.",
            "Parallel worker consumption and monetary cost remain unknown."]}
    if len(json.dumps(report, indent=2, sort_keys=True, allow_nan=False).encode()) > 8 * 1024 * 1024:
        raise ValueError("maintenance.report_budget_exceeded_reduce_window_or_limit")
    return report


def _records(candidate, binding, verdict, ref):
    rows = []
    attempts = [("initial", verdict.get("checks", [])),
                ("rerun", (verdict.get("rerun") or {}).get("checks", []))]
    for attempt, checks in attempts:
        for index, check in enumerate(checks):
            if not isinstance(check, dict):
                continue
            routes = {module: shard.get("status", "unknown").split(":", 1)[-1]
                      for shard in check.get("shard_status", []) for module in shard.get("modules", [])}
            for result in check.get("module_results", []):
                passed = result.get("passed")
                code = result.get("exit_code")
                if type(passed) is not bool or type(code) is not int or passed != (code == 0):
                    continue
                module = result.get("check")
                if not isinstance(module, str) or not module or len(module) > 512:
                    continue
                # Retry group ids are execution ids, not different environments.
                environment = content_digest({"environment": binding["environment"],
                    "image": verdict.get("proof_artifact"), "route": routes.get(module, "unobserved")})
                rows.append({"run_id": f"{candidate}:{attempt}:{index}",
                    "source_tree": binding["tree"], "environment": environment,
                    "test_id": module, "source_ref": f"{ref}/{attempt}/checks/{index}",
                    "outcome": "pass" if passed else "fail", "failure_kind": "unknown"})
    return rows
