# vendored: agent-os agent_os/operator_delivery.py GitHubDraftRemote — the
# proven idempotent create-or-recover flow, exact-head/exact-base checks,
# private-repo requirement, and the gh credential-helper git transport are
# preserved; the digest-reconciliation outcome wall is gone (the overseer gate
# and the service state machine own those decisions now).
"""Private draft-PR delivery over the authenticated gh CLI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Callable

from ..access_broker import (
    MERGE_GITHUB_PR, AccessGrant, AccessReceipt, AccessRequest, Observation, grant_revoked,
)
from ..ids import content_digest
from .. import merge_attestation
from . import verify
from .github_git import (
    GITHUB_CREDENTIAL_CONFIG,
    github_credential_environment,
)
from ..mission import (
    structure_growth_budget_entries, structure_growth_budget_problems,
)

_GIT_ENV = {
    "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "LC_ALL": "C",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
    # DEVELOPER_DIR keeps nested /usr/bin/git shims on the receipt-bound
    # toolchain selection; sandboxed verification denies the Xcode.app
    # fallback that the bare xcode-select default would trigger.
    **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
       if os.environ.get("DEVELOPER_DIR") else {}),
}

_SLOPCHECK_MODULE = None


#: Gate blockers the environment causes, never the candidate: a Fly shard,
#: census or cleanup that could not run, an invalid Fly setup, or no Mac.
#: A gate red only for these keeps its exit code and blockers but is
#: ``infrastructure_blocked``, which the timed re-arm retries; anything else,
#: including an unconfirmed shard verdict a crashing candidate can cause,
#: stays a test verdict (2026-10-30: such reds spent the delivery attempt).
ENVIRONMENT_BLOCKERS = frozenset({
    "fly_configuration_invalid", "fly_shard_unavailable", "fly_census_unavailable",
    "fly_cleanup_unavailable", "fly_running_machine_after_gate", "mac_gate_unavailable"})


def _environment_blocked(failed_modules, blockers, wedged_modules=()):
    """A wedged module counts only when a blocker names it: a Mac outage
    wedges every macOS-parity module by name (2026-11-13: such gates were
    test verdicts, so the Build was never re-armed)."""
    if failed_modules or not blockers or not all(
            isinstance(item, dict) and item.get("reason") in ENVIRONMENT_BLOCKERS
            and item.get("retryable") is True for item in blockers):
        return False
    named = {str(name) for item in blockers for key in ("modules", "checks")
             for name in item.get(key) or ()}
    return {str(name) for name in wedged_modules} <= named


def _protected_gate(evidence,verifier,root,head):
    if verifier is None:return True
    receipt=evidence.get('gate_receipt')
    protected=verifier(root,head) if receipt is None else verifier(root,head,gate_receipt=receipt)
    evidence['protected_acceptance']=protected
    if protected.get('passed') is True:return True
    evidence.update(disposition='protected_acceptance_failed',exit_code=1)
    return False


def _load_slopcheck():
    """Import tools/slopcheck.py by path — it is not a package module."""
    global _SLOPCHECK_MODULE
    if _SLOPCHECK_MODULE is not None:
        return _SLOPCHECK_MODULE
    path = Path(__file__).resolve().parents[2] / "tools" / "slopcheck.py"
    spec = importlib.util.spec_from_file_location(
        "agentos_runner_deliver_slopcheck", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load slopcheck from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SLOPCHECK_MODULE = module
    return module


def _load_slopcheck_at(root: Path):
    """Load the candidate/composed tree's generator when it is present."""
    path = root / "tools" / "slopcheck.py"
    if not path.is_file():
        return _load_slopcheck()
    spec = importlib.util.spec_from_file_location(
        f"agentos_composed_slopcheck_{hashlib.sha256(str(root).encode()).hexdigest()}",
        path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load slopcheck from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The one file the merge-time structure-ratchet reconciliation is allowed to
# auto-resolve. Any conflict touching another path (or this one alongside
# another) falls back to today's manual textual_conflicts remedy unchanged.
RATCHET_BASELINES_PATH = "tools/slopcheck_baselines.json"


def _growth(before, after):
    delta = after - before
    if isinstance(delta, float):
        delta = round(delta, 4)
        if delta == 0:
            delta = 0.0
    return delta


def measure_structure_growth_budget(
    repository_root: Path, structure_growth_budget: object, *,
    base: str, candidate: str, slop=None,
) -> dict:
    """Measure each budgeted delta from ``base`` to ``candidate``.

    Delivery and verification share this one measurement, so an overrun that
    verification reports is the same overrun delivery would refuse. Without
    ``slop`` it uses the service's own slopcheck, never candidate code.
    """
    slop = slop or _load_slopcheck()
    measurements = []
    for entry in structure_growth_budget_entries(structure_growth_budget):
        subject = str(entry["subject"])
        measure = str(entry["measure"])
        live_at_approved_base = slop.measure_ratchet_subject(
            repository_root, subject, measure, revision=base)
        live_at_candidate = slop.measure_ratchet_subject(
            repository_root, subject, measure, revision=candidate)
        measurements.append({
            **entry,
            "live_at_approved_base": live_at_approved_base,
            "live_at_candidate": live_at_candidate,
            "observed_delta": _growth(
                live_at_approved_base, live_at_candidate),
        })
    excess = [item for item in measurements
              if item["observed_delta"] > item["approved_delta"]]
    return {"measurements": measurements, "excess": excess}


def recent_structure_growth(
    repository_root: Path, path: str, *, revision: str, limit: int = 8,
    slop=None,
) -> list[dict]:
    """Per-commit loc and high_cc_mass change of one file's recent commits.

    Each entry compares a non-merge commit that touched ``path`` (at or
    before ``revision``) with its first parent. The planner uses these
    measured changes to judge whether a proposed budget is realistic.
    """
    slop = slop or _load_slopcheck()
    listing = subprocess.run(
        ["/usr/bin/git", "-C", str(repository_root), "log", "--no-merges",
         "--format=%H %P", f"-n{int(limit)}", revision, "--", path],
        env=_GIT_ENV, capture_output=True, text=True, check=True, timeout=30)
    changes = []
    for commit, *parents in map(str.split, listing.stdout.splitlines()):
        if not parents:
            continue
        before = slop.measure_hotspot(
            repository_root, path, revision=parents[0])
        after = slop.measure_hotspot(repository_root, path, revision=commit)
        changes.append({"commit": commit, **{
            measure: _growth(before[measure], after[measure])
            for measure in ("loc", "high_cc_mass")}})
    return changes


def _apply_structure_growth_budget(
    repository_root: Path, scratch: Path, *, slop, baselines: dict,
    ledger: dict, candidate: str, structure_growth_budget: object,
    mission_id: str | None, mission_digest: str | None,
    approved_base_commit: str | None,
) -> dict:
    """Measure one digest-bound budget and append only needed exact grants."""
    problems = structure_growth_budget_problems(structure_growth_budget)
    if (problems or not all(isinstance(value, str) and value for value in (
            mission_id, mission_digest, approved_base_commit))):
        return {
            "ok": False, "disposition": "structure_growth_budget_invalid",
            "problems": problems or ["missing mission budget binding"],
        }
    measured = measure_structure_growth_budget(
        repository_root, structure_growth_budget, slop=slop,
        base=str(approved_base_commit), candidate=candidate)
    measurements, excess = measured["measurements"], measured["excess"]
    if excess:
        return {
            "ok": False,
            "disposition": "structure_growth_budget_exceeded",
            "measurements": measurements, "excess": excess,
        }

    authorizations = []
    for item in measurements:
        if item["observed_delta"] <= 0:
            continue
        subject = str(item["subject"])
        measure = str(item["measure"])
        ceiling = slop.get_ratchet_value(baselines, subject, measure)
        composed_live = slop.measure_ratchet_subject(
            scratch, subject, measure)
        item["live_at_prospective"] = composed_live
        if ceiling is None or composed_live <= ceiling:
            continue
        owner_decision = (
            f"Mission {mission_id} structure_growth_budget authorization: "
            f"mission_digest={mission_digest}; "
            f"approved_base={approved_base_commit}; subject={subject}; "
            f"measure={measure}; approved_delta={item['approved_delta']}; "
            f"observed_delta={item['observed_delta']}."
        )
        record = {
            "kind": "ceiling_authorization",
            "owner_decision": owner_decision,
            "subject": subject, "measure": measure, "ceiling": composed_live,
        }
        if record not in ledger["records"]:
            ledger["records"].append(record)
            authorizations.append({
                **item, "ceiling": composed_live,
                "owner_decision": owner_decision,
            })
    if authorizations:
        ledger_path = scratch / slop.RATCHET_LEDGER
        ledger_path.write_text(slop.canonical_json(ledger), encoding="utf-8")
    return {
        "ok": True, "measurements": measurements,
        "authorizations": authorizations,
        "ledger_changed": bool(authorizations),
    }


def _git_show(root: Path, revision: str, path: str) -> str | None:
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(root), "show", f"{revision}:{path}"],
        env=_GIT_ENV, capture_output=True, text=True, check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _git_merge_base(root: Path, a: str, b: str) -> str | None:
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(root), "merge-base", a, b],
        env=_GIT_ENV, capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _json_safe_union(ours: dict, theirs: dict, *, protected: set) -> dict | None:
    """Union two flat JSON dicts. A key present in both with different
    values is only safe to resolve when it's in ``protected`` (handled by
    the ratchet-measure prediction instead, not here) — any other same-key
    collision is a genuine, unrelated conflict this mechanism must never
    silently resolve."""
    merged = dict(theirs)
    for key, value in ours.items():
        if key in protected:
            continue
        if key in theirs and theirs[key] != value:
            return None
        merged[key] = value
    return merged


def reconcile_ratchet_conflict(
    repository_root: Path, scratch: Path, *, candidate: str, base: str,
) -> dict | None:
    """Auto-resolve a tools/slopcheck_baselines.json merge conflict when it
    is fully explained by this mission's own approved ratchet delta landing
    on top of a concurrent sibling mission's already-merged, already-
    approved change to the SAME measure.

    Returns ``None`` — do nothing; the caller keeps today's manual
    ``textual_conflicts`` remedy unchanged — unless every ratchet measure
    the two sides recorded differently is exactly explained by
    ``slopcheck.predict_ratchet_measure`` against the real composed tree
    already checked out at ``scratch``. On success, returns
    ``{"content": <new file text>, "reconciled": [...]}``; the caller
    stages and commits it as part of the same pre-push composition, with no
    operator involvement.
    """
    slop = _load_slopcheck_at(scratch)
    approved_base = _git_merge_base(repository_root, candidate, base)
    if not approved_base:
        return None
    ours_raw = _git_show(repository_root, candidate, RATCHET_BASELINES_PATH)
    theirs_raw = _git_show(repository_root, base, RATCHET_BASELINES_PATH)
    if ours_raw is None or theirs_raw is None:
        return None
    try:
        ours = json.loads(ours_raw)
        theirs = json.loads(theirs_raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(ours, dict) or not isinstance(theirs, dict):
        return None

    canonical = "ceilings" in ours or "ceilings" in theirs
    ours_values = slop.ratchet_values(ours)
    theirs_values = slop.ratchet_values(theirs)

    merged = _json_safe_union(
        {k: v for k, v in ours_values.items() if k != "hotspots"},
        {k: v for k, v in theirs_values.items() if k != "hotspots"},
        protected=set(slop.RATCHET_REPO_MEASURES),
    )
    if merged is None:
        return None

    hotspot_paths = sorted(
        set(ours_values.get("hotspots") or {})
        | set(theirs_values.get("hotspots") or {}))
    merged_hotspots = {}
    for path in hotspot_paths:
        entry = _json_safe_union(
            (ours_values.get("hotspots") or {}).get(path) or {},
            (theirs_values.get("hotspots") or {}).get(path) or {},
            protected=set(slop.RATCHET_HOTSPOT_MEASURES),
        )
        if entry is None:
            return None
        merged_hotspots[path] = entry
    merged["hotspots"] = merged_hotspots
    if canonical:
        metadata = _json_safe_union(
            {k: v for k, v in ours.items()
             if k not in {"ceilings", "observations", "reconciliation"}},
            {k: v for k, v in theirs.items()
             if k not in {"ceilings", "observations", "reconciliation"}},
            protected=set(),
        )
        if metadata is None:
            return None
        merged = {**metadata, "ceilings": merged}

    subjects = [("repo", measure) for measure in slop.RATCHET_REPO_MEASURES]
    subjects.extend(
        (path, measure) for path in hotspot_paths
        for measure in slop.RATCHET_HOTSPOT_MEASURES)

    reconciled = []
    for subject, measure in subjects:
        recorded_ours = slop.get_ratchet_value(ours, subject, measure)
        recorded_theirs = slop.get_ratchet_value(theirs, subject, measure)
        if recorded_ours is None and recorded_theirs is None:
            continue
        if recorded_ours is None:
            slop.set_ratchet_value(merged, subject, measure, recorded_theirs)
            continue
        if recorded_theirs is None or recorded_ours == recorded_theirs:
            slop.set_ratchet_value(merged, subject, measure, recorded_ours)
            continue
        try:
            prediction = slop.predict_ratchet_measure(
                repository_root, subject, measure,
                recorded_candidate=recorded_ours,
                approved_base=approved_base, main_tip=base)
            composed_live = slop.measure_ratchet_subject(
                scratch, subject, measure)
        except Exception:
            return None
        if composed_live != prediction["expected_composed"]:
            return None
        slop.set_ratchet_value(merged, subject, measure, composed_live)
        reconciled.append({
            "subject": subject, "measure": measure,
            "recorded_candidate": recorded_ours,
            "measured_composed": composed_live, **prediction,
        })
    if not reconciled:
        return None
    reconciliation = {
            "kind": "structure_ratchet_merge_reconciliation",
            "approved_base": approved_base, "main_tip": base,
            "candidate": candidate, "measures": reconciled,
        }
    if canonical:
        merged.pop("observations", None)
        merged["reconciliation"] = reconciliation
        content = slop.canonical_json(merged)
    else:
        merged["_merge_reconciliations"] = merged.get(
            "_merge_reconciliations", []) + [reconciliation]
        content = json.dumps(merged, indent=1, sort_keys=True) + "\n"
    return {
        "content": content,
        "reconciled": reconciled,
    }


def regenerate_ratchet_baselines(
    repository_root: Path, scratch: Path, *, candidate: str, base: str,
) -> dict | None:
    """Unconditional fallback for a tools/slopcheck_baselines.json-only
    merge conflict that ``reconcile_ratchet_conflict`` declined (the
    composed drift is not fully explained by the two sides' own recorded
    deltas, or the conflict is an unrelated same-key collision). Rather
    than falling through to the manual ``textual_conflicts`` remedy, record
    the baseline mechanically: every ratchet measure re-measured live on
    the composed tree already checked out at ``scratch`` (every other
    conflicted-free path is already merged there), so a baseline-only
    conflict never needs an operator.

    Returns ``{"content": <new file text>, "regenerated": [...]}`` with one
    ``{"subject", "measure", "recorded_candidate", "recorded_base",
    "regenerated"}`` entry per ratchet measure -- the before (each side's
    own recorded value) and after (the live composed value actually
    written) that distinguishes this from a hand edit. Returns ``None``
    only when either side's own committed baseline file fails to parse as
    a JSON object, which the caller treats identically to a declined
    ``reconcile_ratchet_conflict`` (falls back to ``textual_conflicts``).
    """
    slop = _load_slopcheck_at(scratch)
    ours_raw = _git_show(repository_root, candidate, RATCHET_BASELINES_PATH)
    theirs_raw = _git_show(repository_root, base, RATCHET_BASELINES_PATH)
    if ours_raw is None or theirs_raw is None:
        return None
    try:
        ours = json.loads(ours_raw)
        theirs = json.loads(theirs_raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(ours, dict) or not isinstance(theirs, dict):
        return None

    canonical = "ceilings" in ours or "ceilings" in theirs
    ours_values = slop.ratchet_values(ours)
    theirs_values = slop.ratchet_values(theirs)

    # Non-measure metadata (free-text *_raised_by/*_lowered_by notes,
    # update_rule, slopcheck_version, ...) never gates anything; candidate
    # wins ties, everything either side carries alone survives.
    merged = ({**theirs_values, **ours_values}
              if canonical else {**theirs, **ours})

    hotspot_paths = sorted(
        set(ours_values.get("hotspots") or {})
        | set(theirs_values.get("hotspots") or {}))
    regenerated = []
    merged_hotspots = {}
    for path in hotspot_paths:
        live = slop.measure_hotspot(scratch, path)
        recorded_ours = (ours_values.get("hotspots") or {}).get(path) or {}
        recorded_theirs = (theirs_values.get("hotspots") or {}).get(path) or {}
        entry = {**recorded_theirs, **recorded_ours}
        for measure in slop.RATCHET_HOTSPOT_MEASURES:
            regenerated.append({
                "subject": path, "measure": measure,
                "recorded_candidate": recorded_ours.get(measure),
                "recorded_base": recorded_theirs.get(measure),
                "regenerated": live[measure],
            })
            entry[measure] = live[measure]
        merged_hotspots[path] = entry
    merged["hotspots"] = merged_hotspots

    live_near = slop.measure_near_clone_lines(scratch)
    regenerated.append({
        "subject": "repo", "measure": "near_clone_lines",
        "recorded_candidate": ours_values.get("near_clone_lines"),
        "recorded_base": theirs_values.get("near_clone_lines"),
        "regenerated": live_near,
    })
    merged["near_clone_lines"] = live_near

    for measure, live in slop.measure_deletion_counters(scratch).items():
        regenerated.append({
            "subject": "repo", "measure": measure,
            "recorded_candidate": ours_values.get(measure),
            "recorded_base": theirs_values.get(measure),
            "regenerated": live,
        })
        merged[measure] = live

    history = list(theirs.get("_merge_reconciliations") or [])
    for entry in ours.get("_merge_reconciliations") or []:
        if entry not in history:
            history.append(entry)
    reconciliation = {
        "kind": "structure_ratchet_baseline_regeneration",
        "base": base, "candidate": candidate, "measures": regenerated,
    }
    if canonical:
        metadata = {
            **{k: v for k, v in theirs.items()
               if k not in {"ceilings", "observations", "reconciliation"}},
            **{k: v for k, v in ours.items()
               if k not in {"ceilings", "observations", "reconciliation"}},
        }
        merged = {
            **metadata,
            "ceilings": merged,
            "reconciliation": reconciliation,
        }
        content = slop.canonical_json(merged)
    else:
        merged["_merge_reconciliations"] = history + [reconciliation]
        content = json.dumps(merged, indent=1, sort_keys=True) + "\n"
    return {
        "content": content,
        "regenerated": regenerated,
    }


class DeliveryError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


class DeliveryPreflightRefused(DeliveryError):
    """The trusted push adapter failed before invoking any ref mutation."""

    def __init__(self, error, *, record, prospective, expected_base):
        super().__init__(error.code, error.detail)
        self.record, self.prospective, self.expected_base = record, prospective, expected_base


def derive_commit_subject(
    goal: object, *, prefix: str = "agentos: ", limit: int = 72,
) -> str:
    """Sentence-cased subject capped at `limit` chars (prefix included),
    truncated only at a word boundary so it never trails off mid-word."""
    text = " ".join(str(goal or "mission").split())
    if text:
        text = text[0].upper() + text[1:]
    budget = max(limit - len(prefix), 0)
    if len(text) > budget:
        cut = text[:budget]
        boundary = cut.rfind(" ")
        text = (cut[:boundary] if boundary > 0 else cut).rstrip()
    return f"{prefix}{text}"


@dataclass(frozen=True)
class PullRequestPlan:
    repository: str          # owner/name
    base_branch: str
    base_commit: str
    head_branch: str
    head_commit: str
    title: str
    body: str


@dataclass(frozen=True)
class PullRequestRecord:
    number: int
    url: str
    repository: str
    base_branch: str
    head_branch: str
    head_commit: str
    is_draft: bool


class PullRequestOutcome(str, Enum):
    OPEN = "open"
    CLOSED_UNMERGED = "closed_unmerged"
    MERGED = "merged"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class PullRequestObservation:
    """One repository/number/reviewed-head-bound GitHub PR read."""

    repository: str
    number: int
    reviewed_head: str
    outcome: PullRequestOutcome
    state: str | None
    head_commit: str | None
    closed_at: str | None
    merged_at: str | None
    mergeable: str | None
    merge_state_status: str | None
    merge_commit: str | None
    base_branch: str | None = None


def _observe_merge(remote, record):
    """Only an exact merged head proves success; unknown state stays uncertain."""
    try:
        value = remote.observe_pull_request_completion(record)
    except Exception:
        return Observation.INCONCLUSIVE, None
    if (value.repository != record.repository or value.number != record.number
            or value.head_commit != record.head_commit
            or value.base_branch != record.base_branch):
        return Observation.INCONCLUSIVE, None
    if value.outcome == PullRequestOutcome.OPEN:
        return Observation.ABSENT, None
    if value.outcome == PullRequestOutcome.MERGED:
        return Observation.FOUND, {
            "number": record.number, "head_commit": record.head_commit,
            "repository": record.repository, "base_branch": record.base_branch,
            "merged": True, "sha": value.merge_commit, "reason": "observed_merged",
        }
    return Observation.INCONCLUSIVE, None


def _explicit_merge_identity(delegated_by: str, mission_id: str, reviewed_head: str) -> str:
    return content_digest({"source": "explicit_merge", "delegated_by": delegated_by,
                           "mission_id": mission_id, "reviewed_head": reviewed_head})


def _automatic_merge_approval(merge_grants, repository, approving_answer_id, *, read_grant=None):
    current = (read_grant or merge_grants.current)()
    if (not current or not current.get("active")
            or content_digest(current) != approving_answer_id
            or not merge_grants.covers(current, repository)):
        return "access.approval_revoked"
    return None


def brokered_merge_exact_head(
    remote, record: PullRequestRecord, *, broker, mission_id: str, run_id: str,
    merge_grants, reviewed_candidate_digest: str, expected_base: str | None = None,
    delegated_by: str | None = None, reviewed_head: str | None = None,
):
    """Journal one exact merge under the authority that requested it.

    An automatic merge (``delegated_by`` None) is approved by the digest of
    the active MergeGrantAuthority record (granted_at included, so a re-grant
    is a new identity). An explicit owner-delegated merge is approved by the
    explicit request itself: the delegating principal, the Mission and the
    reviewed head ``require_landing`` accepted. It never needs a merge grant.
    A provider error other than a timeout is re-raised unchanged after its
    receipt is journaled, so callers keep their existing merge error handling;
    a timeout stays an unresolved receipt that the next call observes.
    A failure journaled for the same pull request, head, repository and base
    is final: every later call is refused before any grant is built.
    """
    target = {"number": record.number, "head_commit": record.head_commit}
    destination = {"repository": record.repository, "base_branch": record.base_branch}
    failed = broker.binding_failure(MERGE_GITHUB_PR, target, destination)
    if failed is not None:
        return AccessReceipt("refused", "access.binding_failed", failed.grant_id, run_id,
                             diagnostics=failed.diagnostics)
    reviewed_head = reviewed_head or record.head_commit
    if delegated_by is None:
        merge_grant = merge_grants.current()
        approving = content_digest(merge_grant) if merge_grant else ""
    else:
        approving = _explicit_merge_identity(delegated_by, mission_id, reviewed_head)
    binding = {
        "workspace": Path(remote.repository_root).resolve().as_posix(),
        "repository": record.repository, "mission_id": mission_id, "run_id": run_id,
        "principal": "agentos", "operation": MERGE_GITHUB_PR,
        "target": target, "destination": destination,
        "reviewed_candidate_digest": reviewed_candidate_digest, "use_limit": 1,
        "approving_answer_id": approving,
    }
    grant = broker.prior_grant(binding)
    if grant is None:
        grant = AccessGrant.derive(
            **binding, expires_at=(broker.clock() + timedelta(minutes=5)).isoformat())
    request = AccessRequest(**{key: value for key, value in binding.items() if key != "use_limit"})

    def approval_check(value):
        if grant_revoked(broker.graph, value.approving_answer_id):
            return "access.grant_revoked"
        if value.target.get("head_commit") != reviewed_head:
            # The head moved after the merge was requested or reviewed.
            return "access.target_mismatch"
        if delegated_by is not None:
            if _explicit_merge_identity(
                    delegated_by, mission_id, reviewed_head) != value.approving_answer_id:
                return "access.approval_revoked"
            return None
        return _automatic_merge_approval(merge_grants, record.repository, value.approving_answer_id)

    raised: list[Exception] = []

    def mutate():
        try:
            result = (remote.merge_exact_head(record) if expected_base is None
                      else remote.merge_exact_head(record, expected_base=expected_base))
        except TimeoutError:
            raise
        except Exception as exc:
            raised.append(exc)
            raise
        return {**result, "number": record.number, "head_commit": record.head_commit,
                "repository": record.repository, "base_branch": record.base_branch}

    receipt = broker.execute(grant=grant, request=request, approval_check=approval_check,
                             mutate=mutate, observe=lambda: _observe_merge(remote, record))
    if raised:
        raise raised[-1]
    return receipt


def brokered_push_delivery_head(
    remote, record: PullRequestRecord, expected_head: str, *, broker,
    mission_id: str, run_id: str, merge_grants, reviewed_candidate_digest: str,
):
    """Push one exact delivery head; reconcile an uncertain push before retrying."""
    merge_grant = merge_grants.current()
    ref = f"refs/heads/{record.head_branch}"
    binding = dict(
        workspace=Path(remote.repository_root).resolve().as_posix(),
        repository=record.repository, mission_id=mission_id, run_id=run_id,
        principal="agentos", operation="git.push.delivery_head",
        target={"head_branch": record.head_branch, "head_commit": expected_head},
        destination={"repository": record.repository, "ref": ref},
        reviewed_candidate_digest=reviewed_candidate_digest, use_limit=1,
        approving_answer_id=content_digest(merge_grant) if merge_grant else "",
    )
    prior = broker.prior_grant(binding)
    expires = broker.clock() + timedelta(minutes=5)
    grant = prior or AccessGrant.derive(**binding, expires_at=expires.isoformat())
    request = AccessRequest(**{key: value for key, value in binding.items() if key != "use_limit"})

    def approval_check(value):
        if grant_revoked(broker.graph, value.approving_answer_id):
            return "access.grant_revoked"
        return _automatic_merge_approval(merge_grants, record.repository, value.approving_answer_id)

    # The broker's sanitized result contract accepts these PR identity fields;
    # repository authority lives in the destination, not the push target.
    result = {"number": record.number, "url": record.url,
              "head_branch": record.head_branch, "head_commit": expected_head}

    def mutate():
        remote.push_delivery_head(record, expected_head)
        return result

    observed = []

    def observe():
        try:
            head = remote._remote_ref(ref, required=True)
        except Exception:
            state = Observation.INCONCLUSIVE
        else:
            state = (Observation.FOUND if head == expected_head else
                     Observation.ABSENT if head == record.head_commit else Observation.INCONCLUSIVE)
        observed.append(state)
        return state, result if state is Observation.FOUND else None

    kwargs = dict(request=request, approval_check=approval_check, observe=observe)
    receipt = broker.execute(grant=grant, mutate=mutate, **kwargs)
    if prior is None or receipt.status != "unresolved":
        return receipt
    receipt = broker.observe_only(grant=grant, **kwargs)
    if receipt.status != "unresolved" or observed != [Observation.ABSENT]:
        return receipt
    # execute preserves terminal timeout receipts for this operation. Only a
    # conclusive absence permits a new grant; never reuse that uncertain use.
    expires = max(expires, datetime.fromisoformat(grant.expires_at) + timedelta(microseconds=1))
    fresh = AccessGrant.derive(**binding, expires_at=expires.isoformat())
    return broker.execute(grant=fresh, mutate=mutate, **kwargs)


def brokered_push_gated_main(
    remote, record: PullRequestRecord, gate: dict, *, broker, workspace,
    mission_id: str, run_id: str, merge_grants, merge_grant,
):
    """Bind a prospective-main push to its gate and grant; observe before retrying.

    Return the broker receipt and provider result. Replay and reconciliation
    reconstruct the merged result from the bound commit, never from PR status.
    """
    commit, base = gate["prospective"], gate["base"]
    binding = {
        "workspace": Path(workspace).resolve().as_posix(),
        "repository": record.repository, "mission_id": mission_id, "run_id": run_id,
        "principal": "agentos", "operation": "git.push.gated_main",
        "target": {"commit": commit, "base": base},
        "destination": {"repository": record.repository, "ref": "refs/heads/main"},
        "approving_answer_id": content_digest(merge_grant), "use_limit": 1,
        "reviewed_candidate_digest": content_digest(gate),
    }
    prior = broker.prior_grant(binding)
    expiry = broker.clock() + timedelta(minutes=5)
    grant = prior or AccessGrant.derive(**binding, expires_at=expiry.isoformat())
    request = AccessRequest(**{key: value for key, value in binding.items() if key != "use_limit"})

    def approval_check(value):
        if grant_revoked(broker.graph, value.approving_answer_id):
            return "access.grant_revoked"
        # Re-read the same authority API that admitted this prospective push.
        # automatic() includes current(), repository scope and the kill switch.
        refusal = _automatic_merge_approval(
            merge_grants, record.repository, value.approving_answer_id,
            read_grant=lambda: merge_grants.automatic(record.repository))
        if refusal:
            return refusal
        if gate.get("disposition") != "green":
            return "access.gate_not_green"
        if {"commit": gate.get("prospective"), "base": gate.get("base")} != dict(value.target):
            return "access.target_mismatch"
        if content_digest(gate) != value.reviewed_candidate_digest:
            return "access.reviewed_candidate_stale"
        return None

    # AccessBroker's non-merge success contract accepts only this PR identity.
    # The helper itself validates the provider's main-push result below.
    identity = {"number": record.number, "url": record.url}
    results, raised, observed = [], [], []

    def mutate():
        try:
            result = remote.push_gated_main(record, commit, expected_base=base)
        except TimeoutError:
            raise
        except Exception as exc:
            raised.append(exc)
            raise
        if not isinstance(result, dict) or result.get("merged") is not True or result.get("sha") != commit:
            raise TimeoutError("delivery.provider_outcome_unsettled")
        results.append(result)
        return identity

    def observe():
        # A raised definite refusal must reach the caller unchanged. It is
        # not evidence of a successful mutation, even if main already moved.
        if raised:
            return Observation.INCONCLUSIVE, None
        try:
            head = remote._remote_ref("refs/heads/main", required=True)
        except Exception:
            state = Observation.INCONCLUSIVE
        else:
            state = (Observation.FOUND if head == commit else
                     Observation.ABSENT if head == base else Observation.INCONCLUSIVE)
        observed.append(state)
        return state, identity if state is Observation.FOUND else None

    checks = dict(request=request, approval_check=approval_check, observe=observe)
    if prior is None:
        receipt = broker.execute(grant=grant, mutate=mutate, **checks)
    else:
        # observe_only also covers an intent whose terminal write was lost:
        # execute could otherwise retry that old single-use grant on absence.
        receipt = broker.observe_only(grant=grant, **checks)
        if receipt.status == "unresolved" and observed == [Observation.ABSENT]:
            expiry = max(expiry, datetime.fromisoformat(grant.expires_at) + timedelta(microseconds=1))
            fresh = AccessGrant.derive(**binding, expires_at=expiry.isoformat())
            receipt = broker.execute(grant=fresh, mutate=mutate, **checks)
    if raised:
        error = raised[-1]
        if isinstance(error, DeliveryPreflightRefused):
            # A retry's refusal cannot disprove the original issued push.
            error.gated_main_refusal_safe = (
                prior is None and receipt.code != "access.result_not_recorded"
                and error.record == record and error.prospective == commit and error.expected_base == base)
        raise error
    if not receipt.ok:
        error = (TimeoutError(str(DeliveryError(receipt.code, receipt.error_detail))) if receipt.status == "unresolved"
                 else DeliveryError(receipt.code, receipt.error_detail))
        error.receipt = receipt
        raise error
    return receipt, results[-1] if results else {"merged": True, "sha": commit}


class GitHubDraftRemote:
    """Exact-head private draft PRs; retrying never duplicates a PR."""

    def __init__(self, repository_root: Path) -> None:
        self.repository_root = repository_root

    def create_or_recover(self, plan: PullRequestPlan) -> PullRequestRecord:
        visibility = self._gh_json(
            ["repo", "view", plan.repository, "--json", "visibility"],
        )
        if visibility.get("visibility") != "PRIVATE":
            raise DeliveryError("github.private_repository_required")
        origin = self._git("remote", "get-url", "origin").strip()
        accepted = {
            f"https://github.com/{plan.repository}",
            f"https://github.com/{plan.repository}.git",
            f"git@github.com:{plan.repository}.git",
            f"git@github.com:{plan.repository}",
        }
        if origin not in accepted:
            raise DeliveryError("github.origin_mismatch", origin)
        base_ref = f"refs/heads/{plan.base_branch}"
        remote_base = self._remote_ref(base_ref, required=True)
        if remote_base != plan.base_commit:
            # The base branch moving FORWARD is normal PR flow; what must
            # never happen is delivering against a rewritten history. The
            # approved base must be an ancestor of the remote tip.
            self._git("fetch", "--quiet", "origin", plan.base_branch)
            ancestor = subprocess.run(
                ["/usr/bin/git", "merge-base", "--is-ancestor",
                 plan.base_commit, remote_base],
                cwd=self.repository_root, env=_GIT_ENV,
                capture_output=True,
            )
            if ancestor.returncode != 0:
                raise DeliveryError(
                    "github.base_ref_changed",
                    {"expected_ancestor": plan.base_commit,
                     "observed": remote_base},
                )
        existing = self._prior_pull_requests(plan)
        remote_head = self._remote_ref(f"refs/heads/{plan.head_branch}")
        value = self._classify_prior_target(
            plan, existing=existing, remote_head=remote_head,
        )
        if value is None:
            if remote_head is None:
                self._git(
                    "push", "-u", "origin",
                    f"{plan.head_commit}:refs/heads/{plan.head_branch}",
                )
                pushed = self._remote_ref(f"refs/heads/{plan.head_branch}")
                if pushed != plan.head_commit:
                    raise DeliveryError("github.remote_head_mismatch", pushed)
            existing = self._prior_pull_requests(plan)
            value = self._classify_prior_target(
                plan, existing=existing,
                remote_head=self._remote_ref(f"refs/heads/{plan.head_branch}"),
            )
        if value is None:
            url = self._gh(
                ["pr", "create", "--repo", plan.repository, "--draft",
                 "--base", plan.base_branch, "--head", plan.head_branch,
                 "--title", plan.title, "--body", plan.body],
            ).strip()
            number = url.rstrip("/").split("/")[-1]
            value = self._gh_json(
                ["pr", "view", number, "--repo", plan.repository, "--json",
                 "number,url,isDraft,headRefOid,baseRefName,state"],
            )
        if (
            value.get("state") not in {None, "OPEN"}
            or value.get("isDraft") is not True
            or value.get("headRefOid") != plan.head_commit
            or value.get("baseRefName") != plan.base_branch
        ):
            raise DeliveryError("github.pr_target_mismatch", value)
        return PullRequestRecord(
            number=int(value["number"]), url=str(value["url"]),
            repository=plan.repository, base_branch=plan.base_branch,
            head_branch=plan.head_branch, head_commit=plan.head_commit,
            is_draft=True,
        )

    def resolve_merge_inputs(self, record: PullRequestRecord) -> dict:
        """Resolve the two remote commits which a delegated merge would join."""
        base_ref = f"refs/heads/{record.base_branch}"
        head_ref = f"refs/heads/{record.head_branch}"
        base = self._remote_ref(base_ref, required=True)
        head = self._remote_ref(head_ref, required=True)
        if head != record.head_commit:
            raise DeliveryError(
                "merge.head_changed",
                {"expected": record.head_commit, "observed": head},
            )
        return {"base": base, "candidate": head}

    def observe_repository_identity(self, record: PullRequestRecord) -> dict:
        """Read the stable GitHub ID after checking every fetch/push target."""
        slug = record.repository
        if (not isinstance(slug, str) or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug) is None
                or any(part in {".", ".."} for part in slug.split("/"))
                or type(record.number) is not int or record.number <= 0
                or record.url != f"https://github.com/{slug}/pull/{record.number}"):
            raise DeliveryError("github.repository_identity_invalid")
        accepted = {f"https://github.com/{slug}", f"https://github.com/{slug}.git",
                    f"git@github.com:{slug}", f"git@github.com:{slug}.git"}
        for options in (("--all",), ("--all", "--push")):
            urls = self._git("remote", "get-url", *options, "origin").splitlines()
            if not urls or any(url not in accepted for url in urls):
                raise DeliveryError("github.origin_mismatch")
        value = self._gh_json(["api", f"repos/{slug}"])
        if (not isinstance(value, dict) or type(value.get("id")) is not int or value["id"] <= 0
                or value.get("full_name") != slug):
            raise DeliveryError("github.repository_identity_mismatch")
        return {"provider": "github", "provider_repository_id": str(value["id"]), "repository": slug}

    def _textual_conflict(
        self, evidence: dict, merge: subprocess.CompletedProcess,
        conflicts: list[str],
    ) -> dict:
        evidence.update(
            disposition="textual_conflicts", exit_code=merge.returncode,
            output=self._bounded(merge.stdout + merge.stderr),
            conflicts=conflicts)
        return evidence

    def _cleanup_merge_scratch(
        self, scratch_parent: Path, scratch: Path, registered: bool,
    ) -> list[str]:
        errors = []
        if registered:
            try:
                self._git("worktree", "remove", "--force", scratch.as_posix())
            except DeliveryError as exc:
                errors.append(str(exc.detail or exc))
        operations = (
            (self._git, ("worktree", "prune")),
            (shutil.rmtree, (scratch_parent,)),
            (self._git, ("worktree", "prune")),
        )
        for operation, args in operations:
            try:
                operation(*args)
            except (DeliveryError, OSError) as exc:
                errors.append(str(getattr(exc, "detail", None) or exc))
        return errors

    def _finish_merge_cleanup(
        self, evidence: dict, scratch_parent: Path, scratch: Path,
        registered: bool,
    ) -> None:
        errors = self._cleanup_merge_scratch(
            scratch_parent, scratch, registered)
        if errors:
            evidence.update(
                disposition="operational_failure",
                error_code="merge_gate.cleanup_failed",
                output=self._bounded(
                    str(evidence.get("output") or "") + " " + " ".join(errors)))

    def _refresh_composed_baselines(
        self, scratch: Path, evidence: dict, *, candidate: str,
        structure_growth_budget: object = None,
        mission_id: str | None = None, mission_digest: str | None = None,
        approved_base_commit: str | None = None,
    ) -> bool:
        """Apply an explicit growth grant; ordinary merges do not rewrite ceilings."""
        if structure_growth_budget is None:
            return True
        baseline_path = scratch / RATCHET_BASELINES_PATH
        try:
            baselines = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            baselines = None
        if (structure_growth_budget is not None
                and (not isinstance(baselines, dict)
                     or "ceilings" not in baselines)):
            evidence.update(
                disposition="structure_growth_budget_measurement_failed",
                output="canonical structure-ratchet baselines unavailable")
            return False
        if not isinstance(baselines, dict) or "ceilings" not in baselines:
            return True

        slop = _load_slopcheck_at(scratch)
        ledger_path = scratch / slop.RATCHET_LEDGER
        ledger = (slop.load_debt_ledger(ledger_path)
                  if ledger_path.is_file() else
                  {"schema": "agentos.slopcheck-debt-ledger.v1", "records": []})
        budget_result = None
        if structure_growth_budget is not None:
            try:
                budget_result = _apply_structure_growth_budget(
                    self.repository_root, scratch, slop=slop,
                    baselines=baselines, ledger=ledger, candidate=candidate,
                    structure_growth_budget=structure_growth_budget,
                    mission_id=mission_id, mission_digest=mission_digest,
                    approved_base_commit=approved_base_commit)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                evidence.update(
                    disposition="structure_growth_budget_measurement_failed",
                    output=self._bounded(str(exc)))
                return False
            evidence["structure_growth_budget"] = {
                key: value for key, value in budget_result.items()
                if key not in {"ok", "ledger_changed"}}
            if not budget_result["ok"]:
                evidence.update(
                    disposition=budget_result["disposition"],
                    output=self._bounded(json.dumps(
                        evidence["structure_growth_budget"], sort_keys=True)))
                return False
        try:
            refreshed, changes = slop.generate_ratchet_baselines(
                scratch, baselines=baselines, ledger=ledger,
                validate_previous=False)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            evidence.update(
                disposition="baseline_regeneration_failed",
                output=self._bounded(str(exc)))
            return False
        refreshed_content = slop.canonical_json(refreshed)
        baseline_changed = (
            baseline_path.read_text(encoding="utf-8") != refreshed_content)
        ledger_changed = bool(
            budget_result and budget_result.get("ledger_changed"))
        if not baseline_changed and not ledger_changed:
            return True
        if baseline_changed:
            baseline_path.write_text(refreshed_content, encoding="utf-8")
        staged = [RATCHET_BASELINES_PATH]
        if ledger_changed:
            staged.append(str(slop.RATCHET_LEDGER))
        self._run_git_at(scratch, "add", *staged, timeout=30)
        amend = self._run_git_at(
            scratch, "-c", "user.name=Agent OS",
            "-c", "user.email=agentos@localhost", "commit",
            "--amend", "--no-edit", timeout=30)
        if amend.returncode:
            evidence.update(
                disposition="baseline_regeneration_failed",
                output=self._bounded(amend.stdout + amend.stderr))
            return False
        if changes:
            evidence["composed_baseline_refresh"] = [
                {"measure": name, "old": old, "new": new}
                for name, old, new in changes]
        return True

    def _reverify_reuse(self, scratch: Path, verified: dict, *, base: str,
                        commands: list[list[str]]) -> dict:
        """Whether replaying the mission's commands would only repeat verification."""
        from ..test_impact import select_change_checks
        from ..verdict_reuse import command_checks, decide
        facts = verified.get("facts")
        change = command_checks(commands)

        def git_ok(*args):
            try:
                return self._git(*args).strip() or True
            except DeliveryError:
                return None
        candidate_tree = git_ok("rev-parse", f"{verified['candidate']}^{{tree}}")
        verified_tree = git_ok("rev-parse", f"{facts['head_commit']}^{{tree}}") if facts else None
        base_checks = None
        if change is not None and facts and candidate_tree and candidate_tree == verified_tree:
            if facts["base_commit"] == base:
                base_checks = []
            elif git_ok("merge-base", "--is-ancestor", facts["base_commit"], base):
                scope = select_change_checks(scratch, facts["base_commit"], base)
                base_checks = list(scope["modules"]) if scope.get("kind") == "focused" else None
        # Verification ran every authored command when it passed.
        facts = {**facts, "covered": [*facts.get("covered", ()), *(change or ())]} if facts else None
        if (change is None and facts and facts["base_commit"] == base and candidate_tree
                and candidate_tree == verified_tree == self._composed_tree(scratch)):
            # The gate would test the very tree verification tested, on the
            # same base. A command of any shape can only repeat its verdict
            # (jq trial 2026-11-29: ten merges repeated 41 minutes of tests).
            return {**decide(candidate=verified["candidate"], candidate_tree=candidate_tree,
                             verified=facts, verified_tree=verified_tree, current_base=base,
                             change_checks=[], base_checks=[]),
                    "reason": "composed_tree_verified"}
        return decide(candidate=verified["candidate"], candidate_tree=candidate_tree, verified=facts,
                      verified_tree=verified_tree, current_base=base, change_checks=change or [],
                      base_checks=base_checks if change is not None else None)

    def _composed_tree(self, scratch: Path) -> str | None:
        """The tree the gate composed in ``scratch``, or None when unreadable."""
        try:
            return self._run_git_at(scratch, "rev-parse", "HEAD^{tree}", timeout=30).stdout.strip() or None
        except DeliveryError:
            return None  # an unreadable tree reuses nothing

    def prospective_merge_gate(
        self, record: PullRequestRecord, *, base: str, candidate: str,
        canonical_argv: list[str] | None = None,
        verification_commands: list[list[str]] | None = None,
        timeout: int = 300,
        protected_verifier=None,
        verified=None,
    ) -> dict:
        """Prove exact inputs compose without touching the source worktree.

        The one canonical release proof runs against the exact merged-main
        commit in continuous deployment.  Re-running the full suite here
        proved a different pre-merge commit and duplicated that release proof.

        ``verification_commands`` is a different story: callers pass it only
        for guarded-lane missions, and a clean textual merge is not proof
        those mission-declared commands still pass composed onto the CURRENT
        origin/main. When present, each is run in the scratch worktree after
        a clean textual merge and before the gate reports green; the first
        failure sets ``disposition="verification_failed"`` and records which
        command failed and its exit code alongside the base already on
        ``evidence``. With ``verified`` (``{"candidate", "facts"}``) the
        replay is skipped when it would only repeat verification: the
        candidate tree is the verified one and main's move selects none of
        the commands' checks (agentos.verdict_reuse). A command whose reach
        is unknown is skipped only when the composed tree is the verified
        tree on the verified base. The decision is recorded.
        """
        del canonical_argv
        command = "prospective merge conflict and stale-input check"
        evidence = {
            "command": command, "base": base, "candidate": candidate,
            "prospective": None, "exit_code": None, "output": "",
            "disposition": "operational_failure",
        }
        scratch_parent = Path(tempfile.mkdtemp(prefix="agentos-merge-gate-"))
        scratch = scratch_parent / "worktree"
        registered = False
        try:
            # Fetch by branch so servers which disallow raw-SHA wants still work,
            # then prove the fetched refs contain the exact observed objects.
            self._git("fetch", "--quiet", "origin", record.base_branch,
                      record.head_branch)
            for commit in (base, candidate):
                self._git("cat-file", "-e", f"{commit}^{{commit}}")
            self._git("worktree", "add", "--quiet", "--detach",
                      scratch.as_posix(), candidate)
            registered = True
            merge = self._run_git_at(
                scratch, "-c", "user.name=Agent OS",
                "-c", "user.email=agentos@localhost", "merge", "--no-edit", base,
                timeout=60,
            )
            if merge.returncode:
                conflicts = sorted(filter(None, self._run_git_at(
                    scratch, "diff", "--name-only", "--diff-filter=U",
                    timeout=30,
                ).stdout.splitlines()))
                # The one shape this reconciles automatically: a conflict
                # confined to the ratchet baselines file. When it's fully
                # explained by this mission's own approved delta landing on
                # top of a concurrent sibling mission's already-merged move
                # of the SAME measure, reconcile_ratchet_conflict resolves
                # it with rich delta provenance. Any other baselines-only
                # conflict (unexplained composed drift, an unrelated
                # same-key collision) still composes mechanically —
                # regenerate_ratchet_baselines records the real measured
                # composed-tree value with before/after provenance instead.
                # Only a conflict touching any OTHER path falls through to
                # the existing manual textual_conflicts remedy.
                resolution = None
                regeneration = False
                if conflicts == [RATCHET_BASELINES_PATH]:
                    resolution = reconcile_ratchet_conflict(
                        self.repository_root, scratch,
                        candidate=candidate, base=base)
                    if resolution is None:
                        resolution = regenerate_ratchet_baselines(
                            self.repository_root, scratch,
                            candidate=candidate, base=base)
                        regeneration = resolution is not None
                if resolution is None:
                    return self._textual_conflict(evidence, merge, conflicts)
                (scratch / RATCHET_BASELINES_PATH).write_text(
                    resolution["content"], encoding="utf-8")
                self._run_git_at(
                    scratch, "add", RATCHET_BASELINES_PATH, timeout=30)
                self._run_git_at(
                    scratch, "-c", "user.name=Agent OS",
                    "-c", "user.email=agentos@localhost", "commit",
                    "--no-edit", timeout=30,
                )
                if regeneration:
                    evidence["baseline_regeneration"] = resolution["regenerated"]
                else:
                    evidence["ratchet_reconciliation"] = resolution["reconciled"]
            # Refresh observations from the exact prospective tree so the
            # release gate evaluates the commit's own ratchet measurements.
            if not self._refresh_composed_baselines(
                    scratch, evidence, candidate=candidate):
                return evidence
            prospective = self._run_git_at(
                scratch, "rev-parse", "HEAD", timeout=30,
            ).stdout.strip()
            evidence["prospective"] = prospective
            if verification_commands and verified is not None:
                evidence["verdict_reuse"] = self._reverify_reuse(
                    scratch, verified, base=base, commands=verification_commands)
            if verification_commands and (evidence.get("verdict_reuse") or {}).get("decision") != "reuse":
                # The candidate and base worktrees each carry tool-cache
                # droppings from whatever ran them last; a merge composing
                # their trees can inherit a __pycache__ that never existed on
                # either commit's own contained-verification run. Sweep it
                # before lanes run so a stale bytecode cache can never turn a
                # green candidate into a false RECOMPOSE_BLOCKED red.
                verify.sweep_tool_cache_droppings(scratch)
                reverify_home = scratch_parent / "reverify-home"
                (reverify_home / "cache").mkdir(parents=True, exist_ok=True)
                failure, observations = self._run_verification_commands(
                    scratch, verification_commands, base=base, timeout=timeout,
                    home=reverify_home,
                )
                evidence["verification_observations"] = observations
                if failure is not None:
                    evidence.update(failure)
                    return evidence
            if not _protected_gate(evidence,protected_verifier,scratch,prospective):return evidence
            evidence.update(
                exit_code=0,
                output=(
                    "composition conflict-free; the single canonical Mac "
                    "release proof runs against exact merged main before deploy"
                ),
                disposition="green",
                release_proof="continuous_deploy_exact_main",
            )
            live = self.resolve_merge_inputs(record)
            if live != {"base": base, "candidate": candidate}:
                evidence.update(disposition="stale_inputs", live=live)
            return evidence
        except DeliveryError as exc:
            if exc.code == "github.graphql_quota_exhausted":
                raise
            evidence.update(
                disposition="operational_failure", error_code=exc.code,
                output=self._bounded(str(exc.detail or exc)),
            )
            return evidence
        except Exception as exc:
            evidence.update(
                disposition="operational_failure", error_code=type(exc).__name__,
                output=self._bounded(str(exc)),
            )
            return evidence
        finally:
            self._finish_merge_cleanup(
                evidence, scratch_parent, scratch, registered)

    def prospective_deploy_gate(
        self, record: PullRequestRecord, *, base: str, candidate: str,
        gate_candidate: Callable[[str], dict[str, object]],
        structure_growth_budget: object = None,
        mission_id: str | None = None,
        mission_digest: str | None = None,
        approved_base_commit: str | None = None,
        protected_verifier=None,
    ) -> dict:
        """Compose and fully gate the one commit eligible to become main.

        The disposable worktree starts at current main, so the prospective
        commit's first parent is the lease-bound base. ``--no-ff`` ensures
        composition creates exactly one stable commit even when the delivery
        branch could fast-forward. The supplied deploy driver gates that SHA;
        this method never rebuilds it after the verdict.
        """
        evidence: dict[str, object] = {
            "command": "python3 tools/release_gate.py",
            "base": base,
            "candidate": candidate,
            "prospective": None,
            "tree": None,
            "parents": [],
            "exit_code": None,
            "elapsed_seconds": 0.0,
            "failed_modules": [],
            "wedged_modules": [],
            "shard_execution_sources": [],
            "shard_counts": {"fly": 0, "mac_local": 0, "fallback": 0},
            "disposition": "operational_failure",
        }
        scratch_parent = Path(tempfile.mkdtemp(prefix="agentos-prospective-"))
        scratch = scratch_parent / "worktree"
        registered = False
        started = time.monotonic()
        try:
            self._git("fetch", "--quiet", "origin", record.base_branch,
                      record.head_branch)
            for commit in (base, candidate):
                self._git("cat-file", "-e", f"{commit}^{{commit}}")
            self._git("worktree", "add", "--quiet", "--detach",
                      scratch.as_posix(), base)
            registered = True
            merge = self._run_git_at(
                scratch, "-c", "user.name=Agent OS",
                "-c", "user.email=agentos@localhost", "merge", "--no-ff",
                "--no-edit", candidate, timeout=60)
            if merge.returncode:
                conflicts = sorted(filter(None, self._run_git_at(
                    scratch, "diff", "--name-only", "--diff-filter=U",
                    timeout=30).stdout.splitlines()))
                return self._textual_conflict(evidence, merge, conflicts)
            if not self._refresh_composed_baselines(
                    scratch, evidence, candidate=candidate,
                    structure_growth_budget=structure_growth_budget,
                    mission_id=mission_id, mission_digest=mission_digest,
                    approved_base_commit=approved_base_commit):
                return evidence
            prospective = self._run_git_at(
                scratch, "rev-parse", "HEAD", timeout=30).stdout.strip()
            tree = self._run_git_at(
                scratch, "show", "-s", "--format=%T", "HEAD",
                timeout=30).stdout.strip()
            parents = self._run_git_at(
                scratch, "show", "-s", "--format=%P", "HEAD",
                timeout=30).stdout.split()
            evidence.update(
                prospective=prospective, tree=tree, parents=parents)
            if not parents or parents[0] != base:
                evidence.update(
                    disposition="operational_failure",
                    error_code="merge.prospective_first_parent_invalid")
                return evidence

            gate_receipt = gate_candidate(prospective)
            binding = gate_receipt.get("binding") or {}
            result = gate_receipt.get("result") or {}
            if (binding.get("head_commit") != prospective
                    or binding.get("tree") != tree):
                evidence.update(
                    disposition="operational_failure",
                    error_code="merge.gate_binding_invalid")
                return evidence
            evidence.update(
                command=" ".join(binding.get("command") or []),
                gate_receipt=gate_receipt,
                exit_code=result.get("exit_code"),
                elapsed_seconds=result.get("duration_seconds", 0.0),
                failed_modules=list(result.get("failed_modules") or []),
                wedged_modules=list(result.get("wedged_modules") or []),
                shard_execution_sources=list(
                    result.get("shard_execution_sources") or []),
                shard_counts=dict(result.get("shard_counts") or {}),
            )
            if gate_receipt.get("verdict_reuse") is not None:
                # Audit: what verification proved and what this gate still ran.
                evidence["verdict_reuse"] = gate_receipt["verdict_reuse"]
            if result.get("passed") is not True:
                blockers = list(result.get("infrastructure_blockers") or [])
                evidence["infrastructure_blockers"] = blockers
                evidence["disposition"] = (
                    "infrastructure_blocked"
                    if _environment_blocked(evidence["failed_modules"], blockers,
                                            evidence["wedged_modules"]) else
                    "canonical_gate_wedged"
                    if evidence["wedged_modules"] else
                    "canonical_gate_failed")
                return evidence
            if not _protected_gate(evidence,protected_verifier,scratch,prospective):return evidence
            live = self.resolve_merge_inputs(record)
            if live != {"base": base, "candidate": candidate}:
                evidence.update(disposition="stale_inputs", live=live)
                return evidence
            evidence.update(disposition="green", release_proof="full_deploy_gate")
            return evidence
        except DeliveryError as exc:
            if exc.code == "github.graphql_quota_exhausted":
                raise
            evidence.update(
                disposition="operational_failure", error_code=exc.code,
                output=self._bounded(str(exc.detail or exc)))
            return evidence
        except Exception as exc:
            evidence.update(
                disposition="operational_failure",
                error_code=type(exc).__name__, output=self._bounded(str(exc)))
            return evidence
        finally:
            evidence["elapsed_seconds"] = max(
                float(evidence.get("elapsed_seconds") or 0.0),
                round(time.monotonic() - started, 3))
            self._finish_merge_cleanup(
                evidence, scratch_parent, scratch, registered)

    def push_gated_main(
        self, record: PullRequestRecord, prospective: str, *, expected_base: str,
    ) -> dict:
        """Lease-push the already-gated prospective commit to main."""
        try:
            if record.base_branch != "main":
                raise DeliveryError("merge.branch_not_supported", record.base_branch)
            live = self.resolve_merge_inputs(record)
            if live != {"base": expected_base, "candidate": record.head_commit}:
                raise DeliveryError("merge.inputs_changed", live)
            resolved = self._git(
                "rev-parse", "--verify", f"{prospective}^{{commit}}").strip()
            if resolved != prospective:
                raise DeliveryError(
                    "merge.invalid_prospective", {"expected": prospective,
                                                   "resolved": resolved})
        except DeliveryError as exc:
            raise DeliveryPreflightRefused(exc, record=record, prospective=prospective, expected_base=expected_base) from exc
        ref = "refs/heads/main"
        self._git(
            "push", "origin", f"--force-with-lease={ref}:{expected_base}",
            f"{prospective}:{ref}")
        observed = self._remote_ref(ref, required=True)
        if observed != prospective:
            raise DeliveryError(
                "merge.main_push_mismatch",
                {"expected": prospective, "observed": observed})
        return {"merged": True, "reason": "ok", "sha": prospective,
                "base": expected_base, "mechanical": True}

    @staticmethod
    def _bounded(value: str) -> str:
        return " ".join(value.split())[-2000:]

    @staticmethod
    def _tail(value: str | bytes | None) -> str:
        """Byte-bounded tail, matching contained verification's
        ``LaneObservation`` tail semantics exactly: the last
        ``verify.MAX_TAIL_BYTES`` encoded bytes, decoded with
        ``errors="replace"``. Serves both stdout and stderr so the bound
        has a single source of truth."""
        if value is None:
            data = b""
        elif isinstance(value, bytes):
            data = value
        else:
            data = value.encode("utf-8")
        return data[-verify.MAX_TAIL_BYTES:].decode("utf-8", errors="replace")

    def _run_verification_commands(
        self, scratch: Path, verification_commands: list[list[str]], *,
        base: str, timeout: int, home: Path,
    ) -> tuple[dict | None, list[dict]]:
        """Replay the mission's own commands against the composed worktree.

        The child environment is assembled through the exact same
        scrub-and-passthrough contract contained verification's ``_child_env``
        uses (HOME/git identity bound to a throwaway scratch tree, DEVELOPER_DIR
        passed through, PYTHONPATH resolved through the same lane-env
        contract) — reverify conforms to that contract, not a copy of it.

        Returns ``(None, observations)`` when every command exits zero;
        otherwise ``(evidence_update, observations)`` where the update names
        the first failing command, its exit code, and the base it was checked
        against (``base`` is already on the caller's evidence dict, but is
        echoed here too so this dict is self-describing on its own).
        ``observations`` carries one ``{argv, exit_code, stdout_tail,
        stderr_tail}`` entry per command actually run, in order, matching
        normal verification's per-command observation shape.
        """
        environment = verify.scrub_and_passthrough_env(home, worktree=scratch)
        observations: list[dict] = []
        for argv in verification_commands:
            try:
                result = subprocess.run(
                    list(argv), cwd=scratch, env=environment, text=True,
                    capture_output=True, timeout=timeout, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                # A timed-out run's own captured streams — never str(exc) —
                # carry whatever the lane actually produced before it was
                # killed; text=True still leaves these as bytes on this path.
                stdout_tail = self._tail(exc.stdout)
                stderr_tail = self._tail(exc.stderr)
                observations.append({
                    "argv": list(argv), "exit_code": None,
                    "stdout_tail": stdout_tail, "stderr_tail": stderr_tail,
                })
                return {
                    "disposition": "verification_failed", "exit_code": None,
                    "output": self._bounded(str(exc)),
                    "verification_command": list(argv),
                    "verification_exit_code": None, "verification_base": base,
                    "verification_stdout_tail": stdout_tail,
                    "verification_stderr_tail": stderr_tail,
                }, observations
            except OSError as exc:
                observations.append({
                    "argv": list(argv), "exit_code": None,
                    "stdout_tail": "", "stderr_tail": "",
                })
                return {
                    "disposition": "verification_failed", "exit_code": None,
                    "output": self._bounded(str(exc)),
                    "verification_command": list(argv),
                    "verification_exit_code": None, "verification_base": base,
                    "verification_stdout_tail": "", "verification_stderr_tail": "",
                }, observations
            stdout_tail = self._tail(result.stdout)
            stderr_tail = self._tail(result.stderr)
            observations.append({
                "argv": list(argv), "exit_code": result.returncode,
                "stdout_tail": stdout_tail, "stderr_tail": stderr_tail,
            })
            if result.returncode:
                return {
                    "disposition": "verification_failed",
                    "exit_code": result.returncode,
                    "output": self._bounded(result.stdout + result.stderr),
                    "verification_command": list(argv),
                    "verification_exit_code": result.returncode,
                    "verification_base": base,
                    "verification_stdout_tail": stdout_tail,
                    "verification_stderr_tail": stderr_tail,
                }, observations
        return None, observations

    def _run_git_at(
        self, cwd: Path, *args: str, timeout: int,
    ) -> subprocess.CompletedProcess[str]:
        # ``timeout`` is expected-duration compatibility only. Delivery waits
        # for Git's actual exit while the mission watchdog observes liveness.
        result = subprocess.run(
            ["/usr/bin/git", *args], cwd=cwd, env=_GIT_ENV, text=True,
            capture_output=True, shell=False, check=False,
        )
        if result.returncode and "merge" not in args and "diff" not in args:
            raise DeliveryError("git.command_failed", {
                "argv": list(args), "stderr": self._bounded(result.stderr),
            })
        return result

    def merge_exact_head(
        self, record: PullRequestRecord, *, expected_base: str | None = None,
        allow_rest_fallback: bool = True,
        expected_base_branch: str | None = None,
    ) -> dict:
        """Squash-merge bound to the EXACT reviewed head; refuses conflicts.
        Returns {merged: bool, reason, sha}."""
        state = self._gh_json(
            ["pr", "view", str(record.number), "--repo", record.repository,
             "--json", "mergeable,mergeStateStatus,headRefOid,state,title,body,baseRefName"],
        )
        if state.get("state") != "OPEN":
            raise DeliveryError("merge.pr_not_open", state.get("state"))
        if state.get("headRefOid") != record.head_commit:
            raise DeliveryError(
                "merge.head_changed",
                {"expected": record.head_commit, "observed": state.get("headRefOid")},
            )
        if expected_base_branch is not None and state.get("baseRefName") != expected_base_branch:
            raise DeliveryError("merge.base_branch_changed", state.get("baseRefName"))
        if expected_base is not None:
            observed_base = self._remote_ref(
                f"refs/heads/{record.base_branch}", required=True,
            )
            if observed_base != expected_base:
                raise DeliveryError(
                    "merge.base_changed",
                    {"expected": expected_base, "observed": observed_base},
                )
        if state.get("mergeable") == "CONFLICTING":
            return {"merged": False, "reason": "conflicting", "sha": None}
        # The PR's own title/body already carry the clean, word-boundary-
        # truncated subject and the full mission goal (set at draft-creation
        # time from the same derivation) — forward them explicitly so
        # GitHub's default of concatenating every commit message never
        # decides the squash-commit text.
        subject = str(state.get("title") or "").strip()
        observed_body = str(state.get("body") or "").strip()
        body = merge_attestation.squash_body(observed_body, record.url)
        try:
            self._gh(
                ["pr", "merge", str(record.number), "--repo", record.repository,
                 "--squash", "--delete-branch",
                 "--match-head-commit", record.head_commit,
                 "--subject", subject, "--body", body],
            )
        except DeliveryError as exc:
            if not allow_rest_fallback:
                raise
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            diagnostic = str(detail.get("stderr") or "").lower()
            rate_limited = exc.code == "github.graphql_quota_exhausted" or (
                exc.code == "gh.command_failed" and any(marker in diagnostic for marker in (
                    "rate limit", "rate-limit", "secondary rate", "graphql rate")))
            if not rate_limited:
                raise
            try:
                raw = self._gh([
                    "api", "-X", "PUT",
                    f"repos/{record.repository}/pulls/{record.number}/merge",
                    "-f", "merge_method=squash", "-f", f"sha={record.head_commit}",
                    "-f", f"subject={subject}", "-f", f"body={body}",
                ])
            except DeliveryError as fallback_error:
                raise DeliveryError(
                    "merge.rest_fallback_failed",
                    {"code": fallback_error.code,
                     "detail": fallback_error.detail},
                ) from fallback_error
            try:
                fallback = json.loads(raw)
            except json.JSONDecodeError as invalid:
                raise DeliveryError("merge.rest_fallback_invalid", raw[:500]) from invalid
            sha = fallback.get("sha") if isinstance(fallback, dict) else None
            if not (isinstance(fallback, dict) and fallback.get("merged") is True
                    and isinstance(sha, str) and sha.strip()):
                raise DeliveryError("merge.rest_fallback_failed", fallback)
            return {"merged": True, "reason": "ok", "sha": sha}
        merged = self._gh_json(
            ["pr", "view", str(record.number), "--repo", record.repository,
             "--json", "state,mergeCommit"],
        )
        if merged.get("state") != "MERGED":
            raise DeliveryError("merge.not_merged", merged.get("state"))
        sha = (merged.get("mergeCommit") or {}).get("oid")
        return {"merged": True, "reason": "ok", "sha": sha}

    def merge_exact_head_once(self, record: PullRequestRecord, *, expected_base: str) -> dict:
        """One merge request under an external intent; errors require observation."""
        if re.fullmatch(r"[0-9a-fA-F]{40}", str(expected_base)) is None:
            raise DeliveryError("merge.expected_base_required")
        return self.merge_exact_head(record, expected_base=expected_base, allow_rest_fallback=False,
                                     expected_base_branch=record.base_branch)

    def observe_main_contains_commit(self, record: PullRequestRecord, main: str, commit: str) -> bool:
        """Compare an exact observed main against a prospective commit, read-only."""
        if any(re.fullmatch(r"[0-9a-fA-F]{40}", str(value)) is None for value in (main, commit)):
            raise DeliveryError("merge.commit_reference_invalid")
        try:
            comparison = self._gh_json([
                "api", f"repos/{record.repository}/compare/{main}...{commit}"])
        except DeliveryError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if exc.code == "gh.command_failed" and "(HTTP 404)" in str(detail.get("stderr") or ""):
                return False
            raise
        status = comparison.get("status") if isinstance(comparison, dict) else None
        if status in ("identical", "behind"):
            return True
        if status in ("ahead", "diverged"):
            return False
        raise DeliveryError("merge.commit_comparison_invalid", comparison)

    def observe_default_branch_commit(self, record: PullRequestRecord, commit: str) -> dict:
        """Read whether an exact commit is contained in the current default head."""
        if re.fullmatch(r"[0-9a-fA-F]{40}", commit) is None:
            raise DeliveryError("supersession.reference_invalid", commit)
        branch = self._gh_json([
            "api", f"repos/{record.repository}/branches/{record.base_branch}"])
        head = branch["commit"]["sha"]
        if not isinstance(head, str) or re.fullmatch(r"[0-9a-fA-F]{40}", head) is None:
            raise DeliveryError("supersession.commit_unverifiable")
        comparison = self._gh_json([
            "api", f"repos/{record.repository}/compare/{commit}...{head}"])
        return {"commit": commit, "default_branch": record.base_branch, "head": head,
                "ancestor": comparison["status"] in {"ahead", "identical"}}

    def observe_pull_request_completion(
        self, record: PullRequestRecord,
    ) -> PullRequestObservation:
        """Classify one exact, read-only PR observation before merge work."""
        value = self._gh_json(
            ["pr", "view", str(record.number), "--repo", record.repository,
             "--json", ("state,closedAt,mergedAt,headRefOid,mergeable,"
                        "mergeStateStatus,mergeCommit,baseRefName")],
        )
        state = str(value.get("state") or "").upper() or None
        head_commit = str(value.get("headRefOid") or "").strip() or None
        closed_at = str(value.get("closedAt") or "").strip() or None
        merged_at = str(value.get("mergedAt") or "").strip() or None
        exact_head = head_commit == record.head_commit
        if exact_head and state == "OPEN" and not closed_at and not merged_at:
            outcome = PullRequestOutcome.OPEN
        elif (exact_head and state == "CLOSED" and closed_at
              and not merged_at):
            outcome = PullRequestOutcome.CLOSED_UNMERGED
        elif exact_head and state == "MERGED" and merged_at:
            outcome = PullRequestOutcome.MERGED
        else:
            outcome = PullRequestOutcome.AMBIGUOUS
        return PullRequestObservation(
            repository=record.repository,
            number=record.number,
            reviewed_head=record.head_commit,
            outcome=outcome,
            state=state,
            head_commit=head_commit,
            closed_at=closed_at,
            merged_at=merged_at,
            mergeable=value.get("mergeable"),
            merge_state_status=value.get("mergeStateStatus"),
            merge_commit=(value.get("mergeCommit") or {}).get("oid"),
            base_branch=value.get("baseRefName"),
        )

    def observe_pull_request(self, record: PullRequestRecord) -> dict:
        """Return the live state through the canonical completion read."""
        observed = self.observe_pull_request_completion(record)
        return {
            "state": observed.state, "head_commit": observed.head_commit,
            "closed_at": observed.closed_at, "merged_at": observed.merged_at,
            "mergeable": observed.mergeable,
            "merge_state_status": observed.merge_state_status,
            "merge_commit": observed.merge_commit,
        }

    def observe_historical_review_gap(
        self, record: PullRequestRecord, *, reviewed_base: str,
        reviewed_head: str, observed_head: str, actions_run_id: int,
        actions_job_id: int,
    ) -> dict:
        """Read exact GitHub and local-Git evidence for a historical review gap.

        This is deliberately observation-only. It cannot update a branch,
        rerun a check, merge a pull request, or relax the ordinary exact-head
        merge contract.
        """
        repository = record.repository
        pull = self._gh_json([
            "api", f"repos/{repository}/pulls/{record.number}",
        ])
        run = self._gh_json([
            "api", f"repos/{repository}/actions/runs/{actions_run_id}",
        ])
        job = self._gh_json([
            "api", f"repos/{repository}/actions/jobs/{actions_job_id}",
        ])
        expected_check_run_url = (
            f"https://api.github.com/repos/{repository}/check-runs/"
            f"{actions_job_id}")
        if (not all(isinstance(value, dict) for value in (pull, run, job))
                or job.get("check_run_url") != expected_check_run_url):
            raise DeliveryError("github.review_gap_evidence_invalid")
        check_run = self._gh_json([
            "api", f"repos/{repository}/check-runs/{actions_job_id}",
        ])
        if not isinstance(check_run, dict):
            raise DeliveryError("github.review_gap_evidence_invalid")

        parents = self._git(
            "show", "-s", "--format=%P", observed_head).strip().split()
        before = self._historical_contribution_digest(
            reviewed_base, reviewed_head)
        after = self._historical_contribution_digest(
            str((pull.get("base") or {}).get("sha") or ""), observed_head)
        return {
            "pull_request": {
                "number": pull.get("number"),
                "url": pull.get("html_url"),
                "state": pull.get("state"),
                "merged": pull.get("merged"),
                "head_commit": (pull.get("head") or {}).get("sha"),
                "head_branch": (pull.get("head") or {}).get("ref"),
                "head_repository":
                    ((pull.get("head") or {}).get("repo") or {}).get(
                        "full_name"),
                "base_commit": (pull.get("base") or {}).get("sha"),
                "base_branch": (pull.get("base") or {}).get("ref"),
                "base_repository":
                    ((pull.get("base") or {}).get("repo") or {}).get(
                        "full_name"),
                "merge_commit": pull.get("merge_commit_sha"),
                "merged_at": pull.get("merged_at"),
            },
            "actions_run": {
                "id": run.get("id"), "name": run.get("name"),
                "path": run.get("path"), "event": run.get("event"),
                "status": run.get("status"),
                "conclusion": run.get("conclusion"),
                "head_commit": run.get("head_sha"),
                "head_branch": run.get("head_branch"),
                "repository": (run.get("repository") or {}).get("full_name"),
                "head_repository":
                    (run.get("head_repository") or {}).get("full_name"),
                "check_suite_id": run.get("check_suite_id"),
                "check_suite_url": run.get("check_suite_url"),
                "attempt": run.get("run_attempt"),
                "created_at": run.get("created_at"),
                "completed_at": run.get("updated_at"),
                "url": run.get("html_url"),
                "pull_numbers": [
                    value.get("number")
                    for value in run.get("pull_requests") or []
                    if isinstance(value, dict)
                ],
            },
            "actions_job": {
                "id": job.get("id"), "run_id": job.get("run_id"),
                "name": job.get("name"), "status": job.get("status"),
                "conclusion": job.get("conclusion"),
                "started_at": job.get("started_at"),
                "completed_at": job.get("completed_at"),
                "url": job.get("html_url"),
                "check_run_url": job.get("check_run_url"),
            },
            "check_run": {
                "id": check_run.get("id"), "name": check_run.get("name"),
                "status": check_run.get("status"),
                "conclusion": check_run.get("conclusion"),
                "head_commit": check_run.get("head_sha"),
                "check_suite_id":
                    (check_run.get("check_suite") or {}).get("id"),
                "app": (check_run.get("app") or {}).get("slug"),
                "details_url": check_run.get("details_url"),
                "external_id": check_run.get("external_id"),
                "pull_numbers": [
                    value.get("number")
                    for value in check_run.get("pull_requests") or []
                    if isinstance(value, dict)
                ],
            },
            "git": {
                "parents": parents,
                "reviewed_contribution_digest": before,
                "integrated_contribution_digest": after,
                "equivalent": before == after,
            },
        }

    def _historical_contribution_digest(
        self, base: str, head: str,
    ) -> str:
        environment = dict(_GIT_ENV)
        environment["GIT_NO_REPLACE_OBJECTS"] = "1"
        result = subprocess.run(
            ["/usr/bin/git", "diff", "--no-ext-diff", "--no-color",
             "--binary", "--full-index", base, head],
            cwd=self.repository_root, env=environment,
            capture_output=True, shell=False, check=False,
        )
        if result.returncode:
            raise DeliveryError("git.command_failed", {
                "argv": ["diff", base, head],
                "stderr": " ".join(
                    result.stderr.decode("utf-8", errors="replace").split()
                )[:500],
            })
        return hashlib.sha256(result.stdout).hexdigest()

    def close_superseded_pull_request(
        self, record: PullRequestRecord, *, comment: str, marker: str,
    ) -> None:
        """Comment on and close an OPEN superseded PR, retry-idempotently."""
        comments = self._gh_json([
            "api", f"repos/{record.repository}/issues/{record.number}/comments",
            "--paginate",
        ])
        if not isinstance(comments, list):
            raise DeliveryError("github.pr_comments_invalid")
        if not any(marker in str(item.get("body") or "")
                   for item in comments if isinstance(item, dict)):
            self._gh([
                "pr", "comment", str(record.number), "--repo", record.repository,
                "--body", f"{comment}\n\n{marker}",
            ])
        self._gh(["pr", "close", str(record.number), "--repo", record.repository])

    def merge_origin_main(self, expected_head: str) -> dict:
        """Merge origin/main in a disposable worktree, leaving this one alone."""
        self._git("fetch", "--quiet", "origin", "main")
        resolved = self._git(
            "rev-parse", "--verify", f"{expected_head}^{{commit}}",
        ).strip()
        if resolved != expected_head:
            raise DeliveryError(
                "merge.invalid_delivery_head",
                {"expected": expected_head, "resolved": resolved},
            )
        scratch_parent = Path(tempfile.mkdtemp(prefix="agentos-reconcile-"))
        scratch = scratch_parent / "worktree"
        registered = False
        try:
            self._git("worktree", "add", "--quiet", "--detach",
                      scratch.as_posix(), expected_head)
            registered = True
            merge = self._run_git_at(
                scratch, "-c", "user.name=Agent OS",
                "-c", "user.email=agentos@localhost", "merge", "--no-edit",
                "origin/main", timeout=60,
            )
            if merge.returncode:
                conflicts = self._run_git_at(
                    scratch, "diff", "--name-only", "--diff-filter=U", timeout=30,
                ).stdout.splitlines()
                return {"merged": False, "conflicts": sorted(filter(None, conflicts)),
                        "head": expected_head}
            return {"merged": True, "conflicts": [], "head": self._run_git_at(
                scratch, "rev-parse", "HEAD", timeout=30,
            ).stdout.strip()}
        finally:
            cleanup_error = None
            if registered:
                try:
                    self._git("worktree", "remove", "--force", scratch.as_posix())
                except DeliveryError as exc:
                    cleanup_error = exc
            try:
                self._git("worktree", "prune")
                shutil.rmtree(scratch_parent)
                self._git("worktree", "prune")
            except (DeliveryError, OSError) as exc:
                cleanup_error = cleanup_error or exc
            if cleanup_error is not None:
                raise DeliveryError("reconciliation.cleanup_failed", str(cleanup_error))

    def unmerged_paths(self) -> list[str]:
        output = self._git("diff", "--name-only", "--diff-filter=U", "-z")
        return sorted(path for path in output.split("\0") if path)

    def push_delivery_head(
        self, record: PullRequestRecord, expected_head: str,
    ) -> None:
        # Reconciliation creates its commit in a detached scratch worktree and
        # deliberately leaves the mission worktree at the reviewed candidate.
        # Bind the push to the requested commit object, not this checkout's HEAD.
        resolved = self._git(
            "rev-parse", "--verify", f"{expected_head}^{{commit}}",
        ).strip()
        if resolved != expected_head:
            raise DeliveryError(
                "merge.invalid_delivery_head",
                {"expected": expected_head, "resolved": resolved},
            )
        self._git("push", "origin",
                  f"{expected_head}:refs/heads/{record.head_branch}")
        remote_head = self._remote_ref(f"refs/heads/{record.head_branch}", required=True)
        if remote_head != expected_head:
            raise DeliveryError(
                "github.remote_head_mismatch",
                {"expected": expected_head, "observed": remote_head},
            )

    def push_mechanical_descendant(
        self, record: PullRequestRecord, new_head: str, *, expected_base: str,
    ) -> dict:
        """Lease-bound update of an existing PR after local redelivery proof."""
        live = self.resolve_merge_inputs(record)
        if live["base"] != expected_base:
            raise DeliveryError(
                "merge.base_changed",
                {"expected": expected_base, "observed": live["base"]})
        resolved = self._git(
            "rev-parse", "--verify", f"{new_head}^{{commit}}").strip()
        if resolved != new_head:
            raise DeliveryError(
                "merge.invalid_delivery_head",
                {"expected": new_head, "resolved": resolved})
        ref = f"refs/heads/{record.head_branch}"
        base_ref = f"refs/heads/{record.base_branch}"
        self._git(
            "push", "--atomic", "origin",
            f"--force-with-lease={ref}:{record.head_commit}",
            f"--force-with-lease={base_ref}:{expected_base}",
            f"{new_head}:{ref}", f"{expected_base}:{base_ref}")
        observed = self._remote_ref(ref, required=True)
        if observed != new_head:
            raise DeliveryError(
                "github.remote_head_mismatch",
                {"expected": new_head, "observed": observed})
        return {"pushed": True, "old_head": record.head_commit,
                "new_head": new_head, "base": expected_base}

    def restore_mechanical_head(
        self, record: PullRequestRecord, pushed_head: str, *, expected_base: str,
    ) -> dict:
        """Lease-bound rollback when post-push delegated merge does not occur."""
        current = PullRequestRecord(
            number=record.number, url=record.url, repository=record.repository,
            base_branch=record.base_branch, head_branch=record.head_branch,
            head_commit=pushed_head, is_draft=record.is_draft)
        live = self.resolve_merge_inputs(current)
        if live["base"] != expected_base:
            raise DeliveryError("merge.base_changed", live)
        ref = f"refs/heads/{record.head_branch}"
        base_ref = f"refs/heads/{record.base_branch}"
        self._git(
            "push", "--atomic", "origin",
            f"--force-with-lease={ref}:{pushed_head}",
            f"--force-with-lease={base_ref}:{expected_base}",
            f"{record.head_commit}:{ref}", f"{expected_base}:{base_ref}")
        return {"restored": True, "head": record.head_commit}

    # -- prior-target classification (donor logic, preserved) --------------
    def _prior_pull_requests(self, plan: PullRequestPlan) -> list[dict[str, object]]:
        existing = self._gh_json(
            ["pr", "list", "--repo", plan.repository, "--state", "all",
             "--head", plan.head_branch, "--limit", "100", "--json",
             "number,url,isDraft,headRefOid,baseRefName,state,closedAt,mergedAt"],
        )
        if not isinstance(existing, list) or any(
            not isinstance(item, dict) for item in existing
        ):
            raise DeliveryError("github.pr_list_invalid")
        if len(existing) > 1:
            raise DeliveryError("github.pr_history_conflict")
        return existing

    @staticmethod
    def _classify_prior_target(
        plan: PullRequestPlan, *, existing: list[dict[str, object]],
        remote_head: str | None,
    ) -> dict[str, object] | None:
        if not existing:
            if remote_head not in {None, plan.head_commit}:
                raise DeliveryError(
                    "github.remote_head_changed",
                    {"expected": plan.head_commit, "observed": remote_head},
                )
            return None
        value = existing[0]
        if value.get("state") != "OPEN":
            raise DeliveryError(
                "github.pr_completed_or_closed",
                {"number": value.get("number"), "state": value.get("state")},
            )
        if value.get("baseRefName") != plan.base_branch:
            raise DeliveryError("github.pr_retargeted", value.get("baseRefName"))
        if value.get("headRefOid") != plan.head_commit:
            raise DeliveryError(
                "github.pr_head_changed",
                {"expected": plan.head_commit, "observed": value.get("headRefOid")},
            )
        if value.get("isDraft") is not True:
            raise DeliveryError("github.pr_not_draft", value.get("number"))
        if remote_head != plan.head_commit:
            raise DeliveryError(
                "github.remote_head_changed",
                {"expected": plan.head_commit, "observed": remote_head},
            )
        return value

    # -- transports --------------------------------------------------------
    def _remote_ref(self, ref: str, *, required: bool = False) -> str | None:
        fields = self._git("ls-remote", "--heads", "origin", ref).split()
        if not fields:
            if required:
                raise DeliveryError("github.remote_ref_missing", ref)
            return None
        if len(fields) != 2 or fields[1] != ref:
            raise DeliveryError("github.remote_ref_invalid", ref)
        return fields[0]

    def _git(self, *args: str) -> str:
        environment = github_credential_environment(_GIT_ENV)
        argv = [
            "/usr/bin/git",
            "-c", "protocol.https.allow=always",
            *GITHUB_CREDENTIAL_CONFIG,
            *args,
        ]
        result = subprocess.run(
            argv, cwd=self.repository_root, env=environment, text=True,
            capture_output=True, shell=False, check=False,
        )
        if result.returncode:
            raise DeliveryError(
                "git.command_failed",
                {"argv": list(args), "stderr": " ".join(result.stderr.split())[:500]},
            )
        return result.stdout

    def _gh(self, args: list[str]) -> str:
        environment = github_credential_environment(_GIT_ENV)
        try:
            result = subprocess.run(
                ["gh", *args], cwd=self.repository_root, env=environment,
                text=True, capture_output=True, shell=False, check=False,
            )
        except FileNotFoundError as exc:
            raise DeliveryError("gh.executable_missing") from exc
        if result.returncode:
            quota = self._probe_rate_limit()
            graphql = quota.get("graphql") if quota else None
            if (isinstance(graphql, dict)
                    and graphql.get("remaining") == 0
                    and isinstance(graphql.get("reset"), (int, float))
                    and not isinstance(graphql.get("reset"), bool)):
                raise DeliveryError(
                    "github.graphql_quota_exhausted",
                    {"failed_command": "gh." + (args[0] if args else "unknown"),
                     "quota": quota, "reset_epoch": int(graphql["reset"]),
                     "original_code": "gh.command_failed"},
                )
            raise DeliveryError(
                "gh.command_failed",
                {"argv": args, "stderr": " ".join(result.stderr.split())[:500]},
            )
        return result.stdout

    def _probe_rate_limit(self) -> dict | None:
        """One best-effort, secret-free probe after a failed gh command."""
        environment = dict(_GIT_ENV)
        environment["HOME"] = Path.home().as_posix()
        try:
            result = subprocess.run(
                ["gh", "api", "rate_limit"], cwd=self.repository_root,
                env=environment, text=True, capture_output=True, shell=False,
                check=False,
            )
            if result.returncode:
                return None
            value = json.loads(result.stdout)
            resources = value.get("resources")
            if not isinstance(resources, dict):
                return None
            pools = {}
            for source, target in (("graphql", "graphql"), ("core", "core")):
                raw = resources.get(source)
                if not isinstance(raw, dict):
                    return None
                values = {key: raw.get(key) for key in ("limit", "remaining", "reset")}
                if any(not isinstance(item, (int, float)) or isinstance(item, bool)
                       for item in values.values()):
                    return None
                pools[target] = {key: int(item) for key, item in values.items()}
            observed = int(time.time())
            return {**pools, "observed_at": observed,
                    "exhausted": pools["graphql"]["remaining"] == 0}
        except (OSError, json.JSONDecodeError, TypeError):
            return None

    def _gh_json(self, args: list[str]) -> dict | list:
        raw = self._gh(args)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DeliveryError("gh.output_invalid_json", args) from exc
