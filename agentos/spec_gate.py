"""Read-only, deterministic readiness checks for SPEC_READY missions.

The approval preflight remains authoritative in ``verification_preflight``.
This module consumes its findings unchanged and adds the planning-time facts
the Operator Brain previously had to reconstruct by hand.
"""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import fnmatch
import json
import posixpath
import re
from pathlib import Path
import subprocess
from threading import Lock
from time import monotonic
from typing import Callable
import weakref

from . import static_facts
from . import planning_consistency
from .mission import Scout
from .mission_contract import MissionContract, mission_contract

PROOF_MANIFEST = static_facts.PROOF_MANIFEST
SLOPCHECK_BASELINES = static_facts.SLOPCHECK_BASELINES
GATE_REGISTRY = static_facts.GATE_REGISTRY
GATE_MANIFEST = static_facts.GATE_MANIFEST
BASE_FRESHNESS_IGNORED_PATHS = frozenset({
    "tools/slopcheck_baselines.json",
    "tools/slopcheck_debt_ledger.json",
})


def _covers(writable: str, path: str) -> bool:
    return static_facts.covers(writable, path)


#: Native recapture needs the iOS Simulator, which Fly workers do not have, and
#: tests.test_ios_theme reds the release gate on stale proof. So the executor
#: advances only the manifest digest; the operator recaptures provenance-bound
#: captures on a qualified Mac before landing (PR #1248, change 1b).
NATIVE_PROOF_HOST_CHECK = ["python3", "-m", "unittest", "tests.test_ios_theme"]
NATIVE_RECAPTURE_CLAUSE = (
    "Before landing, the operator recaptures the provenance-bound simulator captures on a qualified Mac "
    "and the pre-landing host check `python3 -m unittest tests.test_ios_theme` passes on the exact candidate. "
    "The executor does not edit capture files under docs/design/ios-proof/current/.")


def _native_host_check_bound(payload) -> bool:
    from .proof_stages import requirements
    return any(row.get("stage") == "pre_landing" and row.get("environment") == "host"
               and row.get("command") == NATIVE_PROOF_HOST_CHECK and row.get("required", True) is not False
               for row in requirements(payload))


def _writable(paths: list[str], target: str) -> bool:
    return any(_covers(path, target) for path in paths)


def _contract(value: dict | MissionContract) -> MissionContract:
    return value if isinstance(value, MissionContract) else mission_contract(value)


def _canonical_findings(payload: dict | MissionContract) -> list[dict]:
    from .verification_preflight import preflight_verification
    mission = _contract(payload)
    return preflight_verification(
        [list(argv) for argv in mission.verification_commands],
        writable_paths=list(mission.writable_paths),
        repo_root=mission.repository.root or None,
        payload=mission.to_payload(),
    )


def board_projection(payload: dict, row: dict, graph) -> dict:
    """Narrow MissionService seam for one active-board summary row."""
    from .brain_planning import conversation_projection
    conversation = conversation_projection(graph, row)
    if row.get("state") != "SPEC_READY":
        return conversation
    mission = mission_contract(payload)
    from .verification_preflight import hazard_evaluation_scope
    with hazard_evaluation_scope():
        findings = _canonical_findings(mission)
        readiness = evaluate(
            mission, mission_id=str(row["mission_id"]), graph=graph,
            preflight_findings=findings)
    return {
        **conversation,
        "spec_readiness": readiness,
    }


def _check(
    check_id: str, status: str, evidence: object, *, severity: str,
    remedy: str | None = None, priority: int,
) -> dict:
    return {
        "id": check_id, "status": status, "severity": severity,
        "evidence": evidence, "remedy": remedy, "priority": priority,
    }


def policy_models(policy: dict) -> dict[str, set[str]]:
    """Only structured routing entries authorize planning model requests."""
    models = {engine: set(entry.get("models", {})) for engine, entry in
              policy.get("capability_tiers", {}).get("engines", {}).items()}
    for entry in policy.get("classes", {}).values():
        for row in (entry, entry.get("fallback") or {}):
            if row.get("model") is not None:
                models.setdefault(row["engine"], set()).add(row["model"])
    return models


def _execution_conflict(field, requested, reason, configured=None) -> dict:
    message = f"{field} requested {requested!r}; executable value {configured!r}: {reason}"
    return _check("execution_request", "blocked", {
        "field": field, "requested": requested, "configured": configured,
        "reason": reason}, severity="blocking", remedy=message, priority=8)


def delivery_request_findings(delivery, *, authorized=True) -> list[dict]:
    value = (delivery or {}).get("integrate_upstream")
    if value is None:
        return []
    reason = None
    if type(value) is not bool:
        reason = "requires a boolean"
    elif value and not authorized:
        reason = "missing authenticated owner authority for upstream integration"
    elif value and (not delivery.get("title") or delivery.get("endpoint", "pull_request")
                    not in {"pull_request", "merged", "live"}):
        reason = "delivery does not support upstream integration"
    return [_execution_conflict("delivery.integrate_upstream", value, reason)] if reason else []


def execution_request_findings(payload: dict, *, engine: str, policy: dict,
                               owner_settings=None) -> list[dict]:
    """Pure pre-canonicalization checks; rejected claims must not be defaulted."""
    from .routing_ledger import EXECUTION_EFFORTS, UNSUPPORTED_EFFORT_ENGINES
    findings = []
    model = payload.get("execution_model")
    if model is not None and (not isinstance(model, str)
                             or model not in policy_models(policy).get(engine, set())):
        findings.append(_execution_conflict("execution_model", model,
            f"model is absent from the routing policy for selected engine {engine}"))
    effort = payload.get("execution_effort")
    if effort is not None and effort not in EXECUTION_EFFORTS:
        findings.append(_execution_conflict("execution_effort", effort,
            f"requires one of {EXECUTION_EFFORTS}"))
    elif effort is not None and engine in UNSUPPORTED_EFFORT_ENGINES:
        findings.append(_execution_conflict("execution_effort", effort,
            f"selected engine {engine} does not support execution effort"))
    if owner_settings is not None:
        findings.extend(delivery_request_findings(payload.get("delivery"),
            authorized=owner_settings.get("integrate_upstream") is True))
    return findings


def execution_prose_findings(payload: dict, *, policy: dict, text="") -> list[dict]:
    """Prose can expose a conflict, but cannot grant execution authority."""
    prose = "\n".join(str(payload.get(key) or "") for key in ("goal", "outcome")) + "\n" + text
    findings = []
    models = set().union(*policy_models(policy).values())
    for model in sorted(models, key=len, reverse=True):
        if re.search(r"(?<![\w./-])" + re.escape(model) + r"(?![\w./-])", prose) and model != payload.get("model"):
            findings.append(_execution_conflict("execution_model", model,
                "prose names a different routing-policy model", payload.get("model")))
    from .routing_ledger import EXECUTION_EFFORTS
    levels = "|".join(map(re.escape, EXECUTION_EFFORTS))
    efforts = re.findall(
        rf"\b(?:execution[_ -]effort\s*(?:is|of|[:=])?|effort\s*[:=])\s*[`\"']?({levels})\b"
        rf"|\b({levels})[`\"']?[ -]+(?:execution[ -]+)?effort\b", prose, re.I)
    for left, right in efforts:
        effort = (left or right).lower()
        if effort != payload.get("execution_effort"):
            findings.append(_execution_conflict("execution_effort", effort,
                "prose names a different execution effort", payload.get("execution_effort")))
    return findings


def restore_execution_requests(original: dict, proposal: dict) -> list[dict]:
    """Restore explicit choices before a readiness reply is canonicalized."""
    requested = {"execution_model": original.get("engine_mix", {}).get("requested_model")}
    decision = original.get("routing_decision") or {}
    if decision.get("reasons", {}).get("execution_effort") == "owner-directive":
        requested["execution_effort"] = original.get("execution_effort")
    restored = []
    for field, value in requested.items():
        if value is not None and proposal.get(field) != value:
            restored.append({"field": field, "from": proposal.get(field), "to": value})
            proposal[field] = value
    delivery = dict(proposal.get("delivery") or {})
    value = (original.get("delivery") or {}).get("integrate_upstream")
    if value is not None and delivery.get("integrate_upstream") != value:
        restored.append({"field": "delivery.integrate_upstream",
                         "from": delivery.get("integrate_upstream"), "to": value})
        delivery["integrate_upstream"] = value
        proposal["delivery"] = delivery
    return restored


def excluded_harness_clauses(payload: dict, paths: list[str]) -> list[str]:
    """The plan's excluded_scope clauses that name a file the harness requires.

    The requirement wins; the clauses are reported on the repair record so the
    owner sees what the plan said."""
    clauses = []
    for clause in [*(payload.get("excluded_scope") or []), *(payload.get("included_scope") or [])]:
        # Recognize directory exclusions as well as literal file names.
        tokens = [token.rstrip(".") for token in re.findall(
            r"[\w.*?-]+(?:/[\w.*?-]+)*/?", str(clause)) if "/" in token]
        named = any(_covers(token, path) or _covers(path, token) for token in tokens for path in paths)
        prose = SLOPCHECK_BASELINES in paths and re.search(
            r"\bbaseline\s+(?:write access|edits|changes)\b", str(clause), re.IGNORECASE)
        if (named and clause in (payload.get("excluded_scope") or [])) or prose:
            clauses.append(str(clause))
    return clauses


def _execution_readiness(payload: dict) -> list[dict]:
    from .routing_ledger import load_routing_policy
    policy = load_routing_policy()
    requested = (payload.get("engine_mix") or {}).get("requested_model")
    claims = {**payload, "execution_model": requested}
    return (execution_request_findings(claims, engine=payload.get("engine"), policy=policy)
            + delivery_request_findings(payload.get("delivery"))
            + execution_prose_findings(payload, policy=policy))


def _unobservable(check_id: str, source: str, exc: Exception, evidence: dict,
                  *, priority: int) -> dict:
    """A repository fact file that exists but cannot be read is a blocking
    ``unobservable`` check, never ``not_applicable``: only an absent file
    says the check does not apply (a foreign repository)."""
    evidence = {**evidence, "source": source,
                "observation": f"{type(exc).__name__}: {str(exc)[:300]}"}
    return _check(
        check_id, "unobservable", evidence, severity="blocking",
        remedy=(f"repair {source} so it parses; the spec gate cannot "
                "confirm this check against an unreadable file"),
        priority=priority)


def _run_git(repo_root: str, argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *argv], cwd=repo_root, text=True, capture_output=True,
        stdin=subprocess.DEVNULL,
    )


def _base_freshness(
    payload: dict | MissionContract, repo_root: str, git_runner: Callable | None,
) -> dict:
    mission = _contract(payload)
    base = mission.repository.base_commit
    paths = list(mission.writable_paths)
    run = git_runner or _run_git
    evidence: dict = {"base_commit": base, "observed_ref": "origin/main",
                      "overlap": [], "ignored_overlap": []}
    remedy = (
        "replan the mission so repository.base_commit names the locally "
        "observed origin/main, keeping every other mission field unchanged"
    )
    try:
        observed = run(repo_root, ["rev-parse", "--verify", "origin/main^{commit}"])
        if observed.returncode:
            raise OSError(observed.stderr.strip() or "origin/main is unavailable")
        origin = observed.stdout.strip()
        evidence["observed_commit"] = origin
        base_object = run(repo_root, ["cat-file", "-e", f"{base}^{{commit}}"])
        if not base or base_object.returncode:
            raise OSError(base_object.stderr.strip() or "base commit is unavailable")
        if base == origin:
            return _check("base_freshness", "current", evidence,
                          severity="none", priority=20)
        ancestor = run(repo_root, ["merge-base", "--is-ancestor", base, origin])
        if ancestor.returncode:
            raise OSError(ancestor.stderr.strip() or
                          "base is not an observable ancestor of origin/main")
        changed = run(repo_root, ["diff", "--name-only", "-z", base, origin, "--"])
        if changed.returncode:
            raise OSError(changed.stderr.strip() or "base diff observation failed")
        changed_paths = sorted(filter(None, changed.stdout.split("\0")))
        overlapping_paths = {
            changed_path for changed_path in changed_paths for writable in paths
            if _covers(writable, changed_path) or _covers(changed_path, writable)
        }
        overlap = sorted(overlapping_paths - BASE_FRESHNESS_IGNORED_PATHS)
        ignored_overlap = sorted(overlapping_paths & BASE_FRESHNESS_IGNORED_PATHS)
        evidence.update({"changed_paths": changed_paths, "overlap": overlap,
                         "ignored_overlap": ignored_overlap})
        if overlap:
            return _check(
                "base_freshness", "stale-with-writable-path-overlap", evidence,
                severity="blocking", remedy=remedy, priority=20)
        return _check("base_freshness", "stale-but-disjoint", evidence,
                      severity="warning", priority=20)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        evidence["error"] = str(exc)[:400]
        return _check(
            "base_freshness", "unobservable", evidence,
            severity="blocking",
            remedy=("repair the local Git observation for origin/main and "
                    "repository.base_commit; do not fetch or claim freshness"),
            priority=20)


def _hermetic_verification(
    payload: dict | MissionContract, canonical: list[dict],
) -> dict:
    commands = [list(command) for command in _contract(payload).verification_commands]
    defects: list[dict] = []
    hazardous = {
        "supervisor_spawning_module", "candidate_mutating_module",
        "non_hermetic_module", "native_module",
    }
    for finding in canonical:
        if finding.get("code") in hazardous:
            defects.append(dict(finding))
    for index, command in enumerate(commands):
        text = " ".join(str(token) for token in command)
        normalized = text.replace("\\", "/")
        is_unittest = any(str(token) == "unittest" for token in command)
        if ((is_unittest and ("discover" in command or len(command) <= 3))
                or "unittest discover" in normalized):
            defects.append({
                "code": "broad_unittest_discovery", "command_index": index,
                "command": text,
            })
        if "tools/test_gate.py" in normalized:
            defects.append({
                "code": "canonical_gate_command", "command_index": index,
                "command": text,
            })
    if not commands:
        defects.append({"code": "verification_commands_missing"})
    if defects:
        first = defects[0]
        return _check(
            "hermetic_verification", "blocked", defects,
            severity="blocking",
            remedy=("replace mission.verification_commands entry "
                    f"#{int(first.get('command_index', 0)) + 1} with focused, "
                    "hermetic test modules that do not run discovery, "
                    "tools/test_gate.py, a supervisor, a nested gate, or a "
                    "candidate-mutating suite"), priority=30)
    return _check("hermetic_verification", "passed", {"commands": commands},
                  severity="none", priority=30)


def _successful(node, graph) -> bool:
    return any(
        related.type == "Event"
        and related.payload.get("kind") == "workflow.transition"
        and related.payload.get("state") in {"MERGED", "ALREADY_SATISFIED"}
        for _, related in graph.neighbors(
            node.id, edge_type="produced", direction="out")
    )


def _observed_envelope(payload: dict) -> tuple[int | None, int | None]:
    stats = payload.get("stats") or payload.get("observed_stats")
    if isinstance(stats, dict):
        files = stats.get("files")
        observed_files = len(files) if isinstance(files, list) else stats.get("max_files")
        added, removed = stats.get("lines_added"), stats.get("lines_removed")
        observed_lines = (
            int(added or 0) + int(removed or 0)
            if added is not None or removed is not None else stats.get("max_diff_lines")
        )
        return (_integer(observed_files), _integer(observed_lines))
    envelope = payload.get("effective_envelope") or payload.get("envelope")
    if isinstance(envelope, dict):
        files = envelope.get("files") or {}
        lines = envelope.get("diff_lines") or {}
        return (_integer(files.get("observed")), _integer(lines.get("observed")))
    manifest = payload.get("manifest") or {}
    entries = manifest.get("entries") if isinstance(manifest, dict) else None
    return (len(entries) if isinstance(entries, list) else None, None)


def _integer(value: object) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _paths_overlap(left: list[str], right: list[str]) -> bool:
    return any(
        _covers(a, b) or _covers(b, a)
        for a in left for b in right
    )


def _convergence_scope_paths(paths: list[str]) -> list[str]:
    """Exclude harness-maintenance paths that would make all plans related."""
    excluded = (SLOPCHECK_BASELINES, GATE_REGISTRY, GATE_MANIFEST,
                PROOF_MANIFEST, "docs/design/ios-proof/current")
    return [path for path in paths if not any(
        _covers(prefix, path) or _covers(path, prefix) for prefix in excluded)]


#: Newest approved or successful overlapping missions consulted for the
#: observed envelope.
CONVERGENCE_SAMPLES = 20


def _convergence_samples(
    graph, mission_id: str, repo_root: str, writable_paths: list[str],
) -> list[dict]:
    samples = []
    if graph is None:
        return samples
    from .storage.project_graph import ProjectGraph
    from .storage.maintenance import iter_missions_newest_first
    # Newest first in both stores, and only the newest CONVERGENCE_SAMPLES
    # samples survive below, so the walk stops as soon as it has them. The
    # Brain's every tick projects the board for each open mission; walking
    # all missions with three neighbor reads each exceeded the read budget
    # on a 999-mission project (2026-09-15).
    missions = (iter_missions_newest_first(graph, page_size=CONVERGENCE_SAMPLES) if isinstance(graph, ProjectGraph)
                else list(graph.iter_type("Mission")))
    for mission in missions:
        if len(samples) >= CONVERGENCE_SAMPLES:
            break
        prior = mission_contract(dict(mission.payload))
        prior_paths = _convergence_scope_paths([
            str(path) for path in prior.writable_paths])
        if (mission.id == mission_id
                or prior.repository.root != repo_root
                or not _paths_overlap(writable_paths, prior_paths)):
            continue
        candidates = []
        approved = False
        for _, run in graph.neighbors(
                mission.id, edge_type="executed_as", direction="out"):
            for edge_type in ("reviewed_by", "produced"):
                for _, artifact in graph.neighbors(
                        run.id, edge_type=edge_type, direction="out"):
                    if (artifact.type == "Review" and artifact.payload.get("approve") is True
                            or artifact.type == "Evidence"
                            and artifact.payload.get("passed") is True):
                        approved = approved or (
                            artifact.type == "Review"
                            and artifact.payload.get("approve") is True)
                        files, lines = _observed_envelope(dict(artifact.payload))
                        if files is not None or lines is not None:
                            candidates.append((artifact.id, files, lines))
        if candidates and (approved or _successful(mission, graph)):
            artifact_id, files, lines = max(candidates)
            samples.append({"mission_id": mission.id, "artifact_id": artifact_id,
                            "observed_max_files": files,
                            "observed_max_diff_lines": lines})
    return sorted(samples, key=lambda sample: sample["mission_id"])[-CONVERGENCE_SAMPLES:]


#: Seconds one graph walk answers repeated reads of the same mission at the
#: same base commit; the board and mission detail re-read it every tick.
CONVERGENCE_CACHE_SECONDS = 30.0
_CONVERGENCE_CACHE_ENTRIES = 256
_convergence_cache: OrderedDict = OrderedDict()
_convergence_cache_lock = Lock()


def _cached_convergence_samples(
    graph, mission_id: str, repo_root: str, base_commit: str | None,
    writable_paths: list[str],
) -> list[dict]:
    if graph is None:
        return _convergence_samples(graph, mission_id, repo_root, writable_paths)
    # id() alone can be reused by a later graph; the weak reference proves
    # the cached entry was read from this very graph object.
    key = (id(graph), mission_id, repo_root, base_commit, tuple(writable_paths))
    now = monotonic()
    with _convergence_cache_lock:
        entry = _convergence_cache.get(key)
        if (entry is not None and entry[0]() is graph
                and now - entry[1] < CONVERGENCE_CACHE_SECONDS):
            _convergence_cache.move_to_end(key)
            return deepcopy(entry[2])
    samples = _convergence_samples(graph, mission_id, repo_root, writable_paths)
    with _convergence_cache_lock:
        _convergence_cache[key] = (weakref.ref(graph), now, deepcopy(samples))
        _convergence_cache.move_to_end(key)
        while len(_convergence_cache) > _CONVERGENCE_CACHE_ENTRIES:
            _convergence_cache.popitem(last=False)
    return samples


def _envelope(
    payload: dict | MissionContract, graph, mission_id: str, repo_root: str,
) -> dict:
    mission = _contract(payload)
    writable_paths = _convergence_scope_paths([
        str(path) for path in mission.writable_paths])
    samples = _cached_convergence_samples(
        graph, mission_id, repo_root, mission.repository.base_commit,
        writable_paths)
    file_values = [sample["observed_max_files"] for sample in samples
                   if sample["observed_max_files"] is not None]
    line_values = [sample["observed_max_diff_lines"] for sample in samples
                   if sample["observed_max_diff_lines"] is not None]
    max_files = mission.limits.max_files or 0
    max_lines = mission.limits.max_diff_lines or 0
    basis = {
        "method": (
            "declared file ceiling covers every writable path; successful "
            "overlapping mission envelopes are advisory context"),
        "sample_count": len(samples), "samples": samples,
        "required_max_files": len(mission.writable_paths),
        "required_max_diff_lines": None,
        "observed_max_files": max(file_values) if file_values else None,
        "observed_max_diff_lines": max(line_values) if line_values else None,
        "declared": {"max_files": max_files, "max_diff_lines": max_lines},
    }
    if mission.limits.max_files != 0 and max_files < basis["required_max_files"]:
        return _check(
            "empirical_envelope", "undersized", basis, severity="blocking",
            remedy=("raise mission.limits.max_files to at least "
                    f"{basis['required_max_files']}, one for every authorized "
                    "writable path"), priority=40)
    if not samples:
        basis["missing_dimensions"] = [
            name for name, values in (("max_files", file_values),
                                      ("max_diff_lines", line_values)) if not values]
        return _check("empirical_envelope", "insufficient_evidence", basis,
                      severity="warning", priority=40)
    return _check("empirical_envelope", "passed", basis,
                  severity="none", priority=40)


_GOAL_BOUND = re.compile(
    r"\b(?:at\s+most|no\s+more\s+than)\s+(\d{1,3}(?:,\d{3})+|\d+)\s+"
    r"(?:changed\s+)?(lines?|files?)\b", re.IGNORECASE)


def goal_bounds(text: str) -> dict:
    """Parse explicit size bounds ('at most N changed lines', 'no more than
    N files') from prose; the tightest bound per dimension wins."""
    bounds: dict = {}
    for match in _GOAL_BOUND.finditer(text or ""):
        value = int(match.group(1).replace(",", ""))
        key = "lines" if match.group(2).lower().startswith("line") else "files"
        bounds[key] = min(value, bounds.get(key, value))
    return bounds


def _goal_bound(payload: dict | MissionContract) -> dict:
    mission = _contract(payload)
    bounds = goal_bounds("\n".join((mission.goal, mission.outcome, mission.why)))
    if not bounds:
        return _check("goal_bound", "not_applicable", {}, severity="none",
                      priority=41)
    problems = []
    for key, field in (("lines", "max_diff_lines"), ("files", "max_files")):
        if key not in bounds:
            continue
        declared = getattr(mission.limits, field)
        if declared is None or declared == 0 or declared > bounds[key]:
            problems.append(
                f"set mission.limits.{field} to at most {bounds[key]} to match "
                f"the stated bound of {bounds[key]} {key} (declared: "
                f"{'absent' if not declared else declared})")
    if problems:
        return _check("goal_bound", "exceeds_stated_bound", bounds,
                      severity="blocking", remedy="; ".join(problems),
                      priority=41)
    return _check("goal_bound", "passed", bounds, severity="none", priority=41)


def _baseline_toll(payload: dict | MissionContract, repo_root: str) -> dict:
    paths = list(_contract(payload).writable_paths)
    evidence: dict = {"baseline_path": SLOPCHECK_BASELINES, "surfaces": []}
    try:
        baselines = static_facts.load_slopcheck_baselines(repo_root)
    except FileNotFoundError:
        evidence["observation"] = (
            f"not applicable: {SLOPCHECK_BASELINES} is absent at {repo_root}")
        return _check("slopcheck_baseline", "not_applicable", evidence,
                      severity="none", priority=50)
    except (OSError, ValueError) as exc:
        return _unobservable("slopcheck_baseline", SLOPCHECK_BASELINES,
                             exc, evidence, priority=50)
    hotspots = (baselines.get("ceilings", {}).get("hotspots") or {}).keys()
    exposed = sorted({
        hotspot for hotspot in hotspots for path in paths
        if _covers(path, hotspot) or _covers(hotspot, path)
    })
    evidence["surfaces"] = exposed
    if exposed and not _writable(paths, SLOPCHECK_BASELINES):
        return _check(
            "slopcheck_baseline", "blocked", evidence, severity="blocking",
            remedy=(f"add {SLOPCHECK_BASELINES} to mission.writable_paths and "
                    "re-record only the ratcheted measures this change moves"),
            priority=50)
    return _check("slopcheck_baseline", "passed", evidence,
                  severity="none", priority=50)


def _ios_pins(payload: dict | MissionContract, repo_root: str) -> dict:
    mission = _contract(payload)
    paths = list(mission.writable_paths)
    try:
        facts = static_facts.proof_manifest_facts(repo_root)
    except FileNotFoundError:
        return _check("ios_proof_pins", "not_applicable", {"observation": (
            f"not applicable: {PROOF_MANIFEST} is absent at {repo_root}")},
            severity="none", priority=60)
    except (OSError, ValueError) as exc:
        return _unobservable("ios_proof_pins", PROOF_MANIFEST, exc, {},
                             priority=60)
    pinned = sorted({source for source in facts["source_files"]
                     for path in paths if _covers(path, source)})
    evidence: dict = {"manifest": PROOF_MANIFEST, "pinned_sources": pinned,
                      "recaptures": []}
    capture_paths = sorted({f"docs/design/ios-proof/current/{capture['file']}"
                            for capture in facts["captures"]})
    in_scope = [(path, capture) for path in paths for capture in capture_paths
                if _covers(path, capture)]
    if in_scope:
        scope, capture = in_scope[0]
        evidence["capture_paths_in_scope"] = sorted({capture for _, capture in in_scope})
        return _check(
            "ios_proof_pins", "recapture_in_executor_scope", evidence, severity="blocking",
            remedy=(f"narrow mission.writable_paths: {scope} covers operator-owned capture {capture}; "
                    "use explicit editable files, including the manifest when needed. Recapture is "
                    "the operator's pre-landing step on a qualified Mac"), priority=60)
    if not pinned:
        return _check("ios_proof_pins", "passed", evidence,
                      severity="none", priority=60)
    if not _writable(paths, PROOF_MANIFEST):
        return _check(
            "ios_proof_pins", "manifest_missing", evidence, severity="blocking",
            remedy=(f"add {PROOF_MANIFEST} to mission.writable_paths and plan "
                    "the complete simulator-proof pin update"), priority=60)
    mission_text = json.dumps(mission.to_payload(), sort_keys=True).lower()
    if "--advance-source-digest" not in mission_text:
        return _check(
            "ios_proof_pins", "digest_advance_missing", evidence,
            severity="blocking",
            remedy=(f"state in the mission specification that {PROOF_MANIFEST} "
                    "is advanced with `python3 tools/verify_ios_proof.py "
                    "--advance-source-digest` after the pinned-source edits"),
            priority=60)
    captures = []
    for capture in facts["captures"]:
        if any(source in pinned for source in capture["source_files"]):
            captures.append(f"docs/design/ios-proof/current/{capture['file']}")
    evidence["recaptures"] = sorted(captures)
    if captures and not _native_host_check_bound(mission.to_payload()):
        return _check(
            "ios_proof_pins", "recapture_stage_missing", evidence, severity="blocking",
            remedy=("add a required pre_landing/host criterion obligation running "
                    "`python3 -m unittest tests.test_ios_theme` and state: " + NATIVE_RECAPTURE_CLAUSE),
            priority=60)
    return _check("ios_proof_pins", "passed", evidence,
                  severity="none", priority=60)


def _test_lanes(payload: dict | MissionContract, repo_root: str) -> dict:
    from .test_impact import added_file_obligations
    contract = _contract(payload)
    paths = list(contract.writable_paths)
    added = _added_files(contract.to_payload(), paths, Path(repo_root))
    modules = sorted({posixpath.basename(path)[:-3] for path in [*paths, *added]
                      if path.startswith("tests/test_") and path.endswith(".py")})
    try:
        obligations = added_file_obligations(Path(repo_root), [f"tests/{module}.py" for module in modules])
        registered = obligations["registered"]
    except (OSError, ValueError, TypeError) as exc:
        return _unobservable("test_lane_registration", GATE_MANIFEST, exc,
                             {"modules": modules}, priority=70)
    if registered is None:
        if modules and (Path(repo_root) / GATE_MANIFEST).exists():
            # A spec that names a test module needs the registry to confirm
            # it; an unreadable registry cannot, so the check blocks.
            return _unobservable(
                "test_lane_registration", GATE_MANIFEST,
                ValueError("manifest is unreadable or has no canonical_lanes"),
                {"modules": modules}, priority=70)
        observation = (f"not applicable: {GATE_MANIFEST} is absent at {repo_root}"
                       if not (Path(repo_root) / GATE_MANIFEST).exists() else
                       f"not applicable: no test module is named in writable_paths "
                       f"({GATE_MANIFEST} is unreadable at {repo_root})")
        return _check(
            "test_lane_registration", "not_applicable",
            {"observation": observation}, severity="none", priority=70)
    unregistered = obligations["lane_registrations"]
    evidence = {"registry": GATE_MANIFEST, "modules": modules,
                "unregistered": unregistered}
    if unregistered and not _writable(paths, GATE_MANIFEST):
        module = unregistered[0]
        return _check(
            "test_lane_registration", "blocked", evidence, severity="blocking",
            remedy=(f"add {GATE_MANIFEST} to mission.writable_paths and append "
                    f'"{module}" exactly once to an existing canonical_lanes '
                    "lane"), priority=70)
    return _check("test_lane_registration", "passed", evidence,
                  severity="none", priority=70)


_TEST_MODULE_REFERENCE = re.compile(r"\btests[./]test_[A-Za-z0-9_]+")
#: The hermetic live-ceiling check missions can run inside contained
#: verification; tests/test_structure_ratchet.py spawns git and cannot.
RATCHET_LANE = "tests.test_structure_ratchet_lane"
#: The Mission field census; a plan writing agentos/ Python runs it so a
#: new payload.get read fails in verification, not after landing.
#: A policy registry key changes the response-shape snapshot of
#: policy_projection(); plans that edit the registry rarely list it, so the
#: gate went red after merge (2026-07-25, and E19 on 2026-11-14).
POLICY_REGISTRY = "agentos/policy.py"
RESPONSE_SHAPE_FIXTURE = "tests/fixtures/response_shape_contract.json"
RESPONSE_SHAPE_LANE = "tests.test_response_shape_parity"
MISSION_CENSUS = "tests.test_mission_contract"
#: The release gate runs the corpus retrieval evaluation for any tracked
#: Markdown under these roots (test_impact). A plan that edited docs/MCP.md
#: never ran it, so PX03 passed its Build and failed at the gate when its
#: new paragraphs moved a scored chunk (2026-11-14).
CORPUS_ROOTS = ("corpus/", "docs/", ".claude/skills/")
CORPUS_LANE = "tests.test_corpus"
#: The elapsed-time polling inventory. A plan writing a test module runs it
#: so an unlisted polling loop fails contained verification, not the merge gate.
LIVENESS_LANE = "tests.test_test_liveness"
#: Lanes closure adds to an Agent OS plan by rule. They exist in Agent OS
#: repositories; preflight leaves their presence to the harness.
HARNESS_LANES = frozenset({
    RATCHET_LANE, RESPONSE_SHAPE_LANE, MISSION_CENSUS, CORPUS_LANE, LIVENESS_LANE,
    "tests.test_docs_consistency", "tests.test_settings_page", NATIVE_PROOF_HOST_CHECK[-1]})
#: Closure adds this candidate whitespace check to every Agent OS plan.
DIFF_CHECK = ("git", "diff", "--check")


#: A success criterion that says a file goes away.
_REMOVAL = re.compile(r"\b(?:delete[sd]?|deleting|remove[sd]?|removing|no longer exists?)\b", re.IGNORECASE)


#: A file named after one of these words is the place a removal happens, not
#: the thing removed ("remove the helper from tests/test_x.py").
_INSIDE = re.compile(r"\b(?:from|in|inside|within)\s+[`'\"]?$", re.IGNORECASE)


#: A word that turns a removal around ("removes none of", "does not delete").
_NEGATION = re.compile(r"\b(?:no|none|not|never|nothing|without|neither|nor)\b|n't\b", re.IGNORECASE)
#: "X is deleted", "X and Y no longer exist": the removal follows the file name.
_REMOVED_AFTER = re.compile(
    r"^[`'\")]?(?:\s*(?:,|and|or)\s*[^\s,]+){0,4}[:,]?\s+"
    r"(?:(?:is|are|was|were|has been|have been|gets?|must be|will be)\s+)?"
    r"(?:deleted|removed|gone|no longer exists?)\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r"[.;:](?:\s|$)")


def _writes_corpus_markdown(path: str) -> bool:
    """A writable path that can change a tracked corpus Markdown source."""
    path = path.rstrip("/")
    if path.endswith(".md"):
        return path.startswith(CORPUS_ROOTS)
    return any(root.rstrip("/") == path or root.startswith(path + "/") for root in CORPUS_ROOTS)


def _removes(text: str, name: str) -> bool:
    """True when a removal criterion names the file itself as what goes away.

    The removal word must govern the file: it comes before the file name in
    the same clause with no negation between or just before it, or it follows
    the name ("tests/test_x.py no longer exists"). Found 2026-11-11: "touches
    only a.py and tests/test_x.py and removes none of the tests in
    tests/test_x.py" was read as a plan to take tests/test_x.py away, and the
    closure replaced its test run with a proof that the file is absent.
    """
    for match in re.finditer(re.escape(name), text):
        before = text[:match.start()]
        if _INSIDE.search(before):
            continue
        if _REMOVED_AFTER.search(text[match.end():]):
            return True
        clause = _CLAUSE_END.split(before)[-1]
        verbs = list(_REMOVAL.finditer(clause))
        if verbs and not _NEGATION.search(
                " ".join(clause[:verbs[-1].start()].split()[-3:]) + clause[verbs[-1].end():]):
            return True
    return False


def declared_deletions(mission: MissionContract) -> list[str]:
    """Writable test files a success criterion says this mission deletes.

    A deleted module cannot run, so the spec proves it is gone instead with
    `test ! -e <path>`, which the closure adds (2026-11-09: Build 01M713PGZD
    deleted its own test module and still had to run it). A criterion that
    removes something from inside a test file does not mark the file: the
    absence proof would fail on a correct candidate.
    """
    criteria = [text for text in mission.success_criteria if _REMOVAL.search(text or "")]
    return sorted(path for path in mission.writable_paths
                  if path.startswith("tests/test_") and path.endswith(".py")
                  and any(_removes(text, path) or _removes(text, path[:-3].replace("/", "."))
                          for text in criteria))


def _absence_proof(path: str) -> list[str]:
    return ["test", "!", "-e", path]


def _named_test_modules(mission: MissionContract) -> list[str]:
    """Every test module the spec itself promises: named in a criterion,
    the outcome, or included scope, or listed as a writable test file.
    A test file the spec deletes is proven absent instead."""
    named: set[str] = set()
    for text in (*mission.success_criteria, mission.outcome,
                 *mission.included_scope):
        for match in _TEST_MODULE_REFERENCE.findall(text or ""):
            module = match.replace("/", ".")
            named.add(module[:-3] if module.endswith(".py") else module)
    for path in mission.writable_paths:
        if path.startswith("tests/test_") and path.endswith(".py"):
            named.add(path[:-3].replace("/", "."))
    return sorted(named - {path[:-3].replace("/", ".") for path in declared_deletions(mission)})


def _runner_selection(argv: list[str]) -> tuple[str, list[str]] | None:
    """The test runner a command actually invokes and its arguments, or
    None when no recognized runner executes anything (inline `-c` code,
    shell echoes, or a runner name that merely appears as an argument)."""
    for index, token in enumerate(argv):
        base = token.rsplit("/", 1)[-1]
        following = argv[index + 1] if index + 1 < len(argv) else None
        if base == "pytest":
            return "pytest", argv[index + 1:]
        if token == "-m" and following in ("unittest", "pytest"):
            return following, argv[index + 2:]
        if base in ("python", "python3") and following is not None:
            if following == "-c":
                return None
            if following.endswith(".py") and not following.startswith("-"):
                return "script", argv[index + 1:]
    return None


_PYTEST_EXCLUSIONS = ("--ignore", "--ignore-glob", "--deselect")


def _pytest_selects(args: list[str], path: str, file: str) -> bool:
    if any(arg in ("--collect-only", "--co") for arg in args):
        return False
    selected: list[str] = []
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        option = next((name for name in _PYTEST_EXCLUSIONS
                       if arg == name or arg.startswith(name + "=")), None)
        if option is not None:
            value = arg.split("=", 1)[1] if "=" in arg else (
                args[index + 1] if index + 1 < len(args) else "")
            skip = "=" not in arg
            target = value.rstrip("/").split("::", 1)[0]
            if target in (path, file) or (
                    option == "--ignore-glob" and fnmatch.fnmatch(file, value)):
                return False
            continue
        if arg.startswith("-"):
            continue
        if "/" in arg or arg.endswith(".py") or arg == "tests":
            selected.append(arg.split("::", 1)[0].rstrip("/"))
    return not selected or any(
        path.startswith(target) or target == file for target in selected)


def _command_exercises(command: tuple[object, ...], module: str) -> bool:
    """True only when a recognized test runner would execute the module."""
    argv = [str(token).replace("\\", "/") for token in command]
    path = module.replace(".", "/")
    file = path + ".py"
    selection = _runner_selection(argv)
    if selection is None:
        return False
    runner, args = selection
    if runner == "unittest":
        return module in args or "discover" in args
    if runner == "pytest":
        return _pytest_selects(args, path, file)
    return args[0] == file


def mac_only_modules() -> frozenset[str]:
    """Mac-pinned test modules, when this host is not a Mac.

    They are Linux-red by design (Seatbelt containment), so planning on the
    Linux core binds them to a pre-landing host proof that the merge gate's
    Mac run proves (host_proof.gate_modules puts them in that gate), rather
    than requiring a Linux cell to run them (2026-10-30)."""
    import sys
    if sys.platform == "darwin":
        return frozenset()
    from .runner.fly_gate import MACOS_PINNED_MODULES
    return MACOS_PINNED_MODULES


def _mac_pinned_verification(payload: dict | MissionContract) -> list[dict]:
    """Whole Mac-pinned modules cannot pass in a non-Mac check cell."""
    pinned = {f"tests.{module}" for module in mac_only_modules()}
    defects = []
    for index, command in enumerate(_contract(payload).verification_commands):
        selection = _runner_selection([str(token) for token in command])
        if selection is None or selection[0] != "unittest":
            continue
        modules = sorted(pinned.intersection(selection[1]))
        if modules:
            defects.append({"command_index": index, "modules": modules})
    if not defects:
        return []
    modules = sorted({module for defect in defects for module in defect["modules"]})
    return [_check(
        "mac_pinned_verification", "blocked", defects, severity="blocking",
        remedy=(f"For {', '.join(modules)}, run only the test classes the change "
                "adds or edits in mission.verification_commands, and require "
                "each whole module as a pre-landing host proof on a Mac"),
        priority=31)]


def _criteria_test_coverage(
    payload: dict | MissionContract, repo_root: str,
) -> dict:
    """Writable test modules must run in verification unless containment
    defers them to the exact-main deploy gate. Other named modules are
    prose_only unless a required pre-landing host proof already runs them.

    The planning dry run proves commands at the base, so a planner that only
    lists pre-existing suites never runs the tests its own criteria promise
    (the 2026-09-08 trial on a friend's product: eleven new tests, none
    observed). Nothing
    named means the check does not apply."""
    from .verification_preflight import (
        CANDIDATE_MUTATING_MODULES, NON_HERMETIC_MODULES, hazardous_test_modules)
    from .proof_stages import landing_capabilities, requirements
    from .test_impact import test_module_importers
    mission = _contract(payload)
    deleted = declared_deletions(mission)
    if deleted:
        running = [path[:-3].replace("/", ".") for path in deleted
                   if any(_command_exercises(command, path[:-3].replace("/", "."))
                          and "discover" not in [str(token) for token in command]
                          for command in mission.verification_commands)]
        unproven = [path for path in deleted
                    if _absence_proof(path) not in [list(command) for command in mission.verification_commands]]
        if running or unproven:
            return _check(
                "criteria_test_coverage", "blocked",
                {"named": [], "uncovered": [], "deferred_to_deploy_gate": [], "unknown": [],
                 "prose_only": [], "deleted": deleted, "runs_deleted": running,
                 "unproven_deletions": unproven},
                severity="blocking",
                remedy="; ".join(
                    [f"drop the commands that run {', '.join(running)}: this spec deletes them"] * bool(running)
                    + [f"append {', '.join(str(_absence_proof(path)) for path in unproven)} "
                       "to prove each deleted test file is gone"] * bool(unproven)),
                priority=35)
    named = _named_test_modules(mission)
    root_known = bool(repo_root) and Path(repo_root).is_dir()
    writable = {path[:-3].replace("/", ".") for path in mission.writable_paths
                if path.startswith("tests/test_") and path.endswith(".py")} - {
                    path[:-3].replace("/", ".") for path in deleted}
    # A test module importing one the plan may change or delete runs too.
    importers = {f"tests.{module}": path for module, path in test_module_importers(
        Path(repo_root), [*mission.writable_paths, *deleted]).items()
        if f"tests/{module}.py" not in deleted} if root_known else {}
    named = list(dict.fromkeys([*named, *sorted(importers)]))
    host_commands = [row.get("command") or [] for row in requirements(mission.to_payload())
                     if row["stage"] == "pre_landing" and row["environment"] == "host"
                     and row.get("required", not row.get("advisory", False)) is True]
    host_modules = {module for module in named
                    if any(_command_exercises(command, module) for command in host_commands)}
    prose_only = [module for module in named if module not in writable | set(importers) | host_modules]
    unknown = [module for module in prose_only
               if root_known
               and not (Path(repo_root) / (module.replace(".", "/") + ".py")).is_file()]
    named = [module for module in named if module not in prose_only]
    if not named:
        return _check("criteria_test_coverage", "passed" if prose_only or deleted else "not_applicable",
                      {"named": [], "unknown": unknown, "prose_only": prose_only,
                       "uncovered": [], "deferred_to_deploy_gate": [],
                       **({"deleted": deleted} if deleted else {})}, severity="none",
                      priority=35)
    hazardous = (hazardous_test_modules(repo_root) if root_known
                 else CANDIDATE_MUTATING_MODULES | NON_HERMETIC_MODULES) | mac_only_modules()
    # A host proof replaces the contained run only for a module the Build
    # does not write, or one some landing host cannot run
    # (proof_stages.landing_capabilities). Any other writable module still
    # runs on the candidate: 2026-11-13, two SQLite test conversions named
    # their PostgreSQL modules only as host proofs, so the merge gate was
    # their first run and found the defects a contained run would have.
    # A writable gate-only module no command runs is not added either: its
    # bound whole-module host proof is its run, and one no landing host can
    # run keeps gate_only_module_proof_gap instead.
    limited = landing_capabilities() if host_modules & writable else {}
    held = _held_gate_only_modules(mission, writable, repo_root) if root_known else frozenset()
    deferred = [module for module in named if module.rsplit(".", 1)[-1] in hazardous
                or module in held
                or (module in host_modules
                    and (module not in writable or module.rsplit(".", 1)[-1] in limited))]
    uncovered = [module for module in named
                 if module not in deferred
                 and not any(_command_exercises(command, module)
                             for command in mission.verification_commands)]
    evidence = {"named": named, "uncovered": uncovered,
                "deferred_to_deploy_gate": deferred, "unknown": unknown,
                "prose_only": prose_only, **({"deleted": deleted} if deleted else {}),
                **({"importers": importers} if importers else {})}
    if uncovered:
        entries = ", ".join(
            f'["python3", "-m", "unittest", "{module}"]' for module in uncovered)
        return _check(
            "criteria_test_coverage", "blocked", evidence, severity="blocking",
            remedy=(f"append {entries} to mission.verification_commands so "
                    "every writable test module, and every test module that "
                    "imports one, is run on the candidate"),
            priority=35)
    return _check("criteria_test_coverage", "passed", evidence,
                  severity="none", priority=35)


def _prose_slop(payload: dict | MissionContract) -> dict:
    """Advisory prose findings on the owner-facing spec fields.

    Authority: docs/PROSE_STYLE.md; mechanical half agentos/prose_slop.py.
    Never blocking — the planner fixes named excerpts in the next
    revision; prose judgment stays human.
    """
    from .prose_slop import prose_slop_summary
    mission = _contract(payload)
    limits_free = {
        "goal": mission.goal,
        "outcome": mission.outcome,
        "why": mission.why,
        "delivery.title": mission.delivery.title,
        "success_criteria": "\n".join(mission.success_criteria),
    }
    lines = prose_slop_summary(limits_free)
    if not lines:
        return _check("prose_style", "passed", {}, severity="none",
                      priority=90)
    return _check(
        "prose_style", "advisory-findings", {"findings": lines},
        severity="warning",
        remedy=("rewrite the quoted excerpts per docs/PROSE_STYLE.md "
                "(lead with the point, concrete over abstract, no banned "
                "filler)"),
        priority=90)


def _spec_shape(payload: dict | MissionContract) -> dict:
    """Advisory spec-shape observation from the mined approval-time
    cohorts. Never blocking: big missions are sometimes necessary — the
    check surfaces the measured odds so splitting is a considered choice."""
    from .advisory_analytics import spec_shape_observation
    observation = spec_shape_observation(_contract(payload).to_payload())
    if not observation["low_success_shape"]:
        return _check("spec_shape", "passed", {}, severity="none",
                      priority=91)
    return _check(
        "spec_shape", "advisory-findings", observation,
        severity="warning",
        remedy=("consider splitting: specs in this shape band succeed far "
                "less often (6+ criteria 30% vs 1-2 criteria 89%; 2000+ "
                "chars 34% vs 500-1999 64% — factory report, approval-time "
                "cohorts); smaller missions with 1-5 criteria and a "
                "narrower writable set land much more reliably"),
        priority=91)


#: The most behavioral criteria and work paths one mission may carry; the
#: rest belongs in later pieces (6+ criteria merged 30% vs 89% for 1-2).
OVERSIZED_MAX_CRITERIA = 5
OVERSIZED_MAX_WORK_PATHS = 6
#: Files closure adds to a plan or the ratchet rewrites; they carry no work.
_HARNESS_PATHS = frozenset({
    SLOPCHECK_BASELINES, GATE_REGISTRY, GATE_MANIFEST, PROOF_MANIFEST,
    "tools/slopcheck_debt_ledger.json",
})
_RATCHET_MODULES = frozenset({RATCHET_LANE, "tests.test_structure_ratchet"})
_RATCHET_TEXT = re.compile(r"\bstructure[- ]ratchet\b", re.IGNORECASE)


#: A document a rule requires beside the work; closure adds it, so it is not a piece of work.
_COMPANION_PATHS = frozenset({"docs/AGENT_API.md"})


def _work_paths(paths) -> list[str]:
    return [path for path in (str(item).strip() for item in paths)
            if path and path not in _HARNESS_PATHS and path not in _COMPANION_PATHS
            and not path.startswith("docs/design/ios-proof/")]


def _host_proof_modules(mission: MissionContract) -> frozenset[str]:
    from .proof_stages import host_checks, requirements
    return frozenset(
        f"tests.{name}" for row in requirements(mission.to_payload())
        if row["stage"] == "pre_landing" and row["environment"] == "host"
        and row.get("required", True) is not False
        for name in host_checks(row.get("command")) if not name.endswith(".py"))


def _mechanical_criterion(text: str, host_modules: frozenset[str]) -> bool:
    """A criterion that only cites the structure ratchet, git diff --check,
    or a test module the spec proves as a pre-landing host check."""
    allowed = _RATCHET_MODULES | host_modules
    modules = {match.replace("/", ".").removesuffix(".py")
               for match in _TEST_MODULE_REFERENCE.findall(text)}
    files = {match.group(1) for match in _FILE_TOKEN.finditer(text)}
    cites = (bool(modules & allowed) or bool(_RATCHET_TEXT.search(text))
             or "git diff --check" in " ".join(text.split()))
    return (cites and modules <= allowed
            and all(path in _HARNESS_PATHS
                    or path.removesuffix(".py").replace("/", ".") in allowed
                    for path in files))


def _oversized(payload: dict | MissionContract) -> dict:
    """Advisory: a spec bigger than most missions that merge.

    Over 5 behavioral criteria, over 6 work paths, or work in both apps/ and
    agentos/ or tools/ is usually several pieces of work. Mechanical criteria
    and harness files carry no work; a move-only relocation is exempt.

    This blocked planning from 2026-11-06 to 2026-11-11: 36 proposals, none
    repaired, two thirds of them over by exactly one. Size predicts a lower
    merge rate; it protects nothing, so it warns and never blocks.
    """
    from .verification_preflight import MOVE_ONLY_DELIVERABLE_CLASS
    mission = _contract(payload)
    if mission.to_payload().get("deliverable_class") == MOVE_ONLY_DELIVERABLE_CLASS:
        return _check("oversized", "not_applicable", {}, severity="none", priority=15)
    host_modules = _host_proof_modules(mission)
    criteria = [str(text) for text in mission.success_criteria]
    behavioral = [text for text in criteria
                  if not _mechanical_criterion(text, host_modules) and text != AGENT_API_DOC_CLAUSE]
    work = _work_paths(mission.writable_paths)
    areas = sorted({path.split("/", 1)[0] for path in work
                    if path.split("/", 1)[0] in ("apps", "agentos", "tools")})
    reasons = []
    if len(behavioral) > OVERSIZED_MAX_CRITERIA:
        reasons.append(f"{len(behavioral)} behavioral success criteria, "
                       f"over {OVERSIZED_MAX_CRITERIA}")
    if len(work) > OVERSIZED_MAX_WORK_PATHS:
        reasons.append(f"{len(work)} work paths, over {OVERSIZED_MAX_WORK_PATHS}")
    others = [area for area in areas if area != "apps"]
    if "apps" in areas and others:
        reasons.append("work paths under both apps/ and "
                       + " and ".join(f"{area}/" for area in others))
    evidence = {"behavioral_criteria": len(behavioral),
                "mechanical_criteria": [text for text in criteria if text not in behavioral],
                "work_paths": work, "areas": areas, "reasons": reasons}
    if not reasons:
        return _check("oversized", "passed", evidence, severity="none", priority=15)
    return _check(
        "oversized", "warning", evidence, severity="warning",
        remedy=(f"this spec is large ({'; '.join(reasons)}); specs over "
                f"{OVERSIZED_MAX_CRITERIA} behavioral criteria or {OVERSIZED_MAX_WORK_PATHS} "
                "work paths merge less often. Advice only"),
        priority=15)


def repair_notices(repairs: object) -> list[dict]:
    """One informational card line for each change the host made to a plan.

    The approval card lists verification preflight findings; these travel
    with them, so an owner sees what the host added, dropped or moved before
    approving. They never block.
    """
    def shown(values) -> str:
        return ", ".join(" ".join(map(str, value)) if isinstance(value, list) else str(value)
                         for value in values)

    notices = []
    for record in repairs if isinstance(repairs, list) else []:
        if not isinstance(record, dict):
            continue
        check = str(record.get("check") or "readiness")
        parts = []
        added_paths = [*([record["added_writable_path"]] if record.get("added_writable_path") else []),
                       *(record.get("added_writable_paths") or [])]
        if added_paths:
            parts.append(f"added {shown(added_paths)} to the writable paths")
        if record.get("removed_writable_paths"):
            parts.append(f"removed {shown(record['removed_writable_paths'])} from the writable paths")
        if record.get("added_verification_commands"):
            parts.append(f"added the verification command(s) {shown(record['added_verification_commands'])}")
        if record.get("dropped_verification_commands"):
            parts.append(f"dropped the verification command(s) {shown(record['dropped_verification_commands'])}")
        if record.get("retired_deleted_test_commands"):
            parts.append("stopped running test files this plan deletes in "
                         f"{shown(record['retired_deleted_test_commands'])}")
        if record.get("deferred_to_deploy_gate"):
            parts.append("moved the command(s) "
                         f"{shown(record['deferred_to_deploy_gate'])} to a host proof before landing")
        if record.get("support_declarations"):
            parts.append("asked for a SUPPORT_CHECKS entry naming focused checks for the added file(s) "
                         f"{shown(record['support_declarations'])}")
        if isinstance(record.get("consumer_declarations"), dict) and record["consumer_declarations"]:
            parts.append("asked for the architecture declaration of each checked adapter consumer "
                         + "; ".join(f"{path}: {shown(tests)}"
                                     for path, tests in record["consumer_declarations"].items()))
        if record.get("bound_host_proofs"):
            parts.append("bound each test-pass criterion to a host proof before landing: "
                         + "; ".join(f"{json.dumps(str(row.get('criterion')))} by {shown([row.get('command')])}"
                                     for row in record["bound_host_proofs"] if isinstance(row, dict)))
        if record.get("host_proof_modules"):
            parts.append(f"required {shown(record['host_proof_modules'])} as host proof(s) before landing")
        if record.get("deferred_checks"):
            parts.append(f"left {shown(record['deferred_checks'])} with the merge gate, "
                         "since no landing host proof can run them")
        if check == GATE_IMPACT_CHECK and record.get("over_cap"):
            parts.append(f"left {shown(record['over_cap'])} with the merge gate beyond the "
                         f"{GATE_IMPACT_MAX_MODULES}-module contained cap")
        skipped = record.get("gate_impact_skipped")
        if isinstance(skipped, dict):
            parts.append(f"did not add the merge gate's impacted tests: {skipped.get('cause')}")
        if check == RETAINED_CHECK and isinstance(record.get("after"), dict):
            before, after = record.get("before") or {}, record["after"]
            parts.append(f"sized the limits for the retained candidate {record.get('head_commit')} from base "
                         f"{record.get('base_commit')}: max_files {before.get('max_files')} to "
                         f"{after.get('max_files')}, max_diff_lines {before.get('max_diff_lines')} to "
                         f"{after.get('max_diff_lines')}")
        if record.get("overrode_exclusions"):
            parts.append("the structure ratchet requires that file, so this exclusion in the plan "
                         f"does not apply to it: {shown(record['overrode_exclusions'])}")
        notices.append({
            "code": "planning.host_repair", "severity": "info", "check": check,
            "message": f"Agent OS {'; '.join(parts) if parts else 'adjusted the plan'} ({check})."})
    return notices


def _requirements_coverage(payload: dict | MissionContract) -> dict:
    """Blocking: a mission planned against requirements names the open ones it delivers."""
    from .idea_requirements import readiness
    verdict = readiness(_contract(payload).to_payload())
    if verdict is None:
        return _check("requirements_coverage", "not_applicable", {}, severity="none", priority=14)
    blocked = verdict["status"] == "blocked"
    return _check("requirements_coverage", verdict["status"], verdict["evidence"],
                  severity="blocking" if blocked else "none",
                  remedy=verdict["remedy"], priority=14)


def _scout_readonly(payload: dict | MissionContract) -> dict:
    """A Scout mission's read-only containment profile, checked structurally
    against `Scout.containment_problems` — never against the specification's
    prose. A specification whose goal or outcome mentions external research
    is not a defect here; only a non-empty writable_paths, network: true, or
    a missing/wrong containment_profile is."""
    mission = _contract(payload)
    source = mission.to_payload()
    if not Scout.is_scout(source):
        return _check("scout_readonly", "not_applicable", {},
                      severity="none", priority=90)
    evidence = {
        "writable_paths": list(mission.writable_paths),
        "network": mission.network,
        "containment_profile": mission.values.get("containment_profile"),
    }
    problems = Scout.containment_problems(source)
    if problems:
        evidence["problems"] = problems
        return _check(
            "scout_readonly", "blocked", evidence, severity="blocking",
            remedy=(
                "declare an empty writable_paths list, network: false, and "
                f'containment_profile: "{Scout.CONTAINMENT_PROFILE}" for a '
                "Scout mission"), priority=90)
    return _check("scout_readonly", "passed", evidence,
                  severity="none", priority=90)


_DELIVERED_COMMIT_TEXT_PHRASES = (
    "commit message", "commit subject", "commit text",
    "commit's message", "commit's subject", "commit's text",
    "squash commit", "merged commit", "delivered commit",
)


def _references_delivered_commit_text(criterion: str) -> bool:
    text = " ".join(str(criterion or "").lower().split())
    return any(phrase in text for phrase in _DELIVERED_COMMIT_TEXT_PHRASES)


def _delivered_commit_reference(mission: dict | MissionContract) -> dict:
    """Non-blocking: a success criterion the executor cannot satisfy.

    The delivered/merged commit's message, subject, or text is produced by
    delivery after the sandboxed executor's work is done — no
    verification_command run inside the mission can observe it. This mirrors
    the unsatisfiable criterion recorded against mission
    01M09HAXSKZX31VMKVVEGN5G76.
    """
    hits = [criterion for criterion in _contract(mission).success_criteria
            if _references_delivered_commit_text(str(criterion))]
    if not hits:
        return _check("delivered_commit_reference", "passed", hits,
                      severity="none", priority=80)
    return _check(
        "delivered_commit_reference", "warning", hits, severity="warning",
        remedy=(
            "Point this success criterion at the diff, PR body, or "
            "repository state instead of the delivered/merged commit's "
            "message, subject, or text — only delivery, not the executor, "
            "controls that final text"
        ), priority=80)


_GIT_HISTORY_TEXT_PHRASES = (
    "at the base commit", "exists at the base commit", "at commit ",
    "retained candidate", "earlier candidate", "previous candidate",
    "unchanged from", "git history", "git log", "ls-tree", "since commit",
)
_GIT_READ_SUBCOMMANDS = frozenset({
    "ls-tree", "ls-files", "show", "cat-file", "log", "diff", "rev-parse",
    "rev-list", "merge-base",
})


def _references_git_history_text(criterion: str) -> bool:
    text = " ".join(str(criterion or "").lower().split())
    return any(phrase in text for phrase in _GIT_HISTORY_TEXT_PHRASES)


def _git_history_reads(commands) -> list:
    # The whitespace check closure adds to every Agent OS plan reads no history.
    return [command for command in commands
            if len(command) > 1 and str(command[0]) == "git"
            and str(command[1]) in _GIT_READ_SUBCOMMANDS
            and tuple(str(token) for token in command) != DIFF_CHECK]


def _records_git_history(commands) -> bool:
    return bool(_git_history_reads(commands))


#: A commit id written in a criterion: hexadecimal with a digit and a letter.
_NAMED_COMMIT = re.compile(r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b")


def _named_commits(criterion: str) -> set[str]:
    return set(_NAMED_COMMIT.findall(" ".join(str(criterion or "").lower().split())))


def _history_recorded(criterion: str, reads: list) -> bool:
    """Whether a read-only git command records the history ``criterion`` names.

    A criterion that names commits needs a command that reads one of them.
    Any history read used to pass every history criterion. A listing of two
    files at the base let "the delta from retained candidate <id> changes
    only ..." through; the review has no git, could not confirm it, and
    blocked a correct Build (2026-11-29, jq trial change 05).
    """
    named = _named_commits(criterion)
    if not named:
        return bool(reads)
    return any(commit[:7] in str(token).lower()
               for command in reads for token in command for commit in named)


def _git_history_reference(mission: dict | MissionContract) -> dict:
    """Blocking: a success criterion only repository history can confirm.

    The reviewer reads a git-less file snapshot of the candidate, so a
    criterion about the base commit or an earlier candidate is unverifiable
    unless a read-only git command in verification_commands records the fact
    at candidate stage.
    """
    contract = _contract(mission)
    reads = _git_history_reads(contract.verification_commands)
    hits = [criterion for criterion in contract.success_criteria
            if _references_git_history_text(str(criterion))
            and not _history_recorded(str(criterion), reads)]
    if not hits:
        return _check("git_history_reference", "passed", [],
                      severity="none", priority=60)
    base = str(contract.repository.base_commit or "").lower()
    # A listing at the base proves nothing about another commit a criterion names.
    other = any(not base.startswith(commit) for criterion in hits
                for commit in _named_commits(str(criterion)))
    command = None if other else _git_history_proof(contract.repository.base_commit, hits)
    shown = json.dumps(command) if command else (
        '["git", "ls-tree", "-r", "--name-only", "<base_commit>", "--", "<path>"]')
    check = _check(
        "git_history_reference", "blocked", hits, severity="blocking",
        remedy=(
            f"append a candidate-stage command proof such as {shown} "
            "to mission.verification_commands, or restate the "
            "criterion against the candidate tree or the diff — the review "
            "sandbox is a file snapshot with no git, so a reviewer cannot "
            "confirm repository history"
            + ("; a criterion that names another commit needs a command that reads that "
               "commit, and a criterion about the change from an earlier candidate is "
               "best removed: the review receives the base-to-head diff only" if other else "")
        ), priority=60)
    if command:
        check["command"] = command
    return check


def _git_history_proof(base: object, hits: list) -> list[str] | None:
    """The read-only listing of every path the history criteria name, at the base.

    None unless the base is a full commit id and each criterion names a
    repository path: a criterion with no path has nothing to list, so it
    still needs a rewrite.
    """
    if not _FULL_COMMIT.fullmatch(str(base or "")):
        return None
    paths: list[str] = []
    for criterion in hits:
        named = [path for path in _FILE_TOKEN.findall(str(criterion))
                 if ".." not in path.split("/")]
        if not named:
            return None
        paths += [path for path in named if path not in paths]
    return ["git", "ls-tree", "-r", "--name-only", str(base), "--", *paths]


#: Evidence the review packet never carries: it holds the diff, the candidate
#: files and the verification results, not a test-impact plan.
_IMPACT_PLAN_PHRASES = ("test-impact plan", "test impact plan", "reference_fanout")
_JSON_PATH = re.compile(r"[\w./-]+\.json\b")
_UPDATED_KEY = re.compile(
    r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\s+(?:updated|incremented|bumped)\b"
    r"|\b(?:update|updates|updated|increment|increments|bump|bumps)\s+(?:the\s+)?"
    r"([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")


#: Words that mark brand or visual design work in a plan's goal or outcome.
_BRAND_DESIGN = re.compile(
    r"\b(brand(?:ing)?|visual identity|logos?|logotype|colou?r palettes?|typography|"
    r"visual design|design system|mock-?ups?|style guide)\b", re.IGNORECASE)


def _brand_design_parked(mission: dict | MissionContract) -> dict:
    """Blocking while the owner parks brand and design work: policy
    planning.brand_design_parked (Brian, 2026-10-31, restated 2026-11-04)."""
    from . import policy as policy_mod
    contract = _contract(mission)
    hits = sorted({match.group(0).lower() for text in (contract.goal, contract.outcome)
                   for match in _BRAND_DESIGN.finditer(str(text or ""))})
    if not hits or not policy_mod.get_bool("planning.brand_design_parked"):
        return _check("brand_design_parked", "passed", hits, severity="none", priority=62)
    return _check(
        "brand_design_parked", "blocked", hits, severity="blocking",
        remedy=("Parked by owner (Brian, 2026-10-31, restated 2026-11-04): no brand or design work "
                "until he says so. Retire the idea with this reason; requeue it only on his request."),
        priority=62)


_TEST_MODULE = re.compile(r"\btests(?:/|\.)(test_\w+)(?:\.py)?\b")
_PASS_CLAIM = re.compile(r"\bpass(?:es)?\b", re.IGNORECASE)
_GENERIC_PASS_CLAIM = re.compile(r"\btests (?:still )?pass\b", re.IGNORECASE)


def _obligation_table(value: object) -> list[dict]:
    if isinstance(value, dict):
        return [{"criterion": key, **row} for key, row in value.items() if isinstance(row, dict)]
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    return []


def _host_proof_rows(mission: dict | MissionContract) -> list[dict]:
    """Required pre-landing host obligation rows that carry a command."""
    if isinstance(mission, dict):
        rows = _obligation_table(mission.get("criterion_obligations"))
    else:
        contract = mission.obligation_contract or {}
        rows = [*_obligation_table(mission.to_payload().get("criterion_obligations")),
                *_obligation_table(contract.get("criterion_obligations")),
                *_obligation_table(contract.get("obligations"))]
    return [row for row in rows
            if row.get("stage") == "pre_landing"
            and row.get("environment", "host") == "host"
            and isinstance(row.get("command"), (list, tuple)) and row.get("command")]


def _host_only_test_claims(mission: dict | MissionContract, contract: MissionContract,
                           criterion: str, text: str) -> list[dict]:
    """A test-pass claim only a pre-landing host proof would run, not bound to it."""
    host_rows = _host_proof_rows(mission)
    own = [tuple(row["command"]) for row in host_rows
           if " ".join(str(row.get("criterion") or "").split()) == text]
    contained = [tuple(command) for command in contract.verification_commands]

    def unconfirmed(module: str) -> bool:
        return not any(_command_exercises(command, module) for command in [*contained, *own])

    named = list(dict.fromkeys(f"tests.{name}" for name in _TEST_MODULE.findall(text)))
    if named:
        if not _PASS_CLAIM.search(text):
            return []
        return [{"criterion": text, "reason": "host_only_test_claim", "module": module}
                for module in named if unconfirmed(module)]
    if not _GENERIC_PASS_CLAIM.search(text) or own:
        return []
    host_only = sorted({
        module for row in host_rows
        for module in (f"tests.{name}" for name in _TEST_MODULE.findall(
            " ".join(str(token) for token in row["command"])))
        if _command_exercises(tuple(row["command"]), module)
        and not any(_command_exercises(command, module) for command in contained)})
    if not host_only:
        return []
    return [{"criterion": text, "reason": "host_only_test_claim", "modules": host_only}]


def _unconfirmable_criteria(mission: dict | MissionContract, repo_root: str | None) -> dict:
    """Blocking: a success criterion the review packet cannot confirm.

    A criterion about the test-impact plan, or one that has a key of a named
    JSON file "updated" when the file has no such key, ends in
    criterion_unverified after a full build (2026-11-03, Build 01M6HQCK4T:
    module_count in agentos/architecture_modules.json, which has none).
    """
    contract = _contract(mission)
    hits = []
    for criterion in contract.success_criteria:
        text = " ".join(str(criterion or "").split())
        if any(phrase in text.lower() for phrase in _IMPACT_PLAN_PHRASES):
            hits.append({"criterion": text, "reason": "test_impact_plan"})
            continue
        for path in _JSON_PATH.findall(text):
            target = Path(repo_root or "") / path
            if not repo_root or path.startswith("/") or ".." in Path(path).parts or not target.is_file():
                continue
            try:
                body = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for match in _UPDATED_KEY.finditer(text):
                key = match.group(1) or match.group(2)
                hit = {"criterion": text, "reason": "missing_key", "file": path, "key": key}
                if f'"{key}"' not in body and hit not in hits:
                    hits.append(hit)
        hits.extend(_host_only_test_claims(mission, contract, criterion, text))
    if not hits:
        return _check("unconfirmable_criteria", "passed", [], severity="none", priority=61)
    return _check(
        "unconfirmable_criteria", "blocked", hits, severity="blocking",
        remedy=("; ".join(_unconfirmable_passing_form(hit) for hit in hits) + ". Then "
                "restate each listed criterion against evidence the reviewer will have: a test "
                "module or host proof the spec runs, or a file the diff changes. The review packet "
                "carries no test-impact plan, and a key that a named file does not contain cannot "
                "be updated (say added, or name the key the file has). A test-pass claim whose "
                "module only a pre-landing host proof runs: bind the criterion to a host proof row "
                "(stage pre_landing, environment host, command running the named module) or add "
                "the module to contained verification_commands"),
        priority=61)


def _unconfirmable_passing_form(hit: dict) -> str:
    """The criterion form that would pass for one unconfirmable finding."""
    criterion = json.dumps(hit["criterion"])
    if hit["reason"] == "test_impact_plan":
        return (f"criterion {criterion} passes once it drops the test-impact plan words and states "
                'what a test the spec runs checks, in the form "tests/test_<name>.py passes and '
                'asserts <behavior>", or what the diff changes in a named file')
    if hit["reason"] == "missing_key":
        return (f"criterion {criterion} passes as \"{hit['file']} gains the key {hit['key']}\" "
                f"(added, not updated), or by naming a key {hit['file']} already has")
    modules = hit.get("modules") or [hit.get("module")]
    command = json.dumps(["python3", "-m", "unittest", *modules])
    return (f"criterion {criterion} passes unchanged once mission.criterion_obligations has the row "
            f'{{"criterion": {criterion}, "required": true, "required_proof_type": "command", '
            f'"stage": "pre_landing", "environment": "host", "command": {command}}}, '
            f"or once {command} is in mission.verification_commands")


#: Targets no file change can reach: Agent OS writes its own records, so an
#: executor asked to change them ends executor_incomplete (01M4AC12NH).
_NON_FILE_TARGETS = re.compile(
    r"\b(mission metadata|owner touch(es)?|approval record|decision record|"
    r"(record|write|store|append|log)\w*\b[^.;]{0,60}\b(in|to|into) the graph)\b", re.IGNORECASE)
#: Criteria only a deployed build, a live service, or a gate outside the
#: mission's own verification can confirm (01M3Y6SEAT).
_LIVE_CRITERIA = re.compile(
    r"\b(deployed build|in production|on production|production (service|site|server|core)|"
    r"live (core|service|site|server|cockpit)|(deploy|release|merge|landing) gate "
    r"(passes(?!(?:\s+[\w.]+){1,3}\s+to\s+\w)|is green|succeeds)|"
    r"after (the )?deploy(ment)?)\b", re.IGNORECASE)
#: A sentence whose subject is a named test that asserts something states what
#: the test proves on the candidate, not a live claim (idea 01M6CNGXK3).
_NAMED_TEST_ASSERTS = re.compile(
    r"\b(?:tests/test_\w+\.py|tests\.test_\w+)\b[^.;]*?\b(?:asserts?|proves|shows)\b", re.IGNORECASE)
_FILE_TOKEN = re.compile(r"(?<![\w./-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]{1,8})(?![\w/-])")
#: A path the text places under the service's state root is a runtime file Agent OS
#: writes, not a repository path (audit ledger plan, 2026-10-30).
_RUNTIME_LOCATION = re.compile(
    r"\s*,?\s*(?:under|in|inside|within) (?:the |its |an? )?(?:core's )?"
    r"(?:state root|state directory|runtime state)\b", re.IGNORECASE)
#: A path given as an example input or as the value of a spec's writable_paths is
#: data the change handles, not a file it edits (the E29 automatic re-plan died on
#: "a docs-only change such as docs/OPERATIONS.md", 2026-10-31).
_DATA_REFERENCE = re.compile(
    r"(?:\bsuch as|\be\.g\.,?|\bfor (?:example|instance),?|"
    r"\bwritable_paths (?:omits?|includes?|covers?|names?|lists?))\s+(?:the |an? )?$", re.IGNORECASE)
#: Between list items that follow a data reference: "A or B, but not C" (2026-11-01).
_DATA_LIST_JOIN = re.compile(r"(?:\s|,|;|\bor\b|\band\b|\bnor\b|\bbut not\b|\bnot\b)*(?:the |an? )?$",
                             re.IGNORECASE)
#: A criterion that only reads or protects a file names it legitimately.
_READ_ONLY_WORDS = re.compile(
    r"\b(unchanged|untouched|not (modified|changed|edited)|never (edits?|changes?|touch(es)?)|"
    r"read-only|reads?|cites?|cited|no change|match(es)?|compared? (to|with|against)|consistent with|pass(es|ed)?)\b",
    re.IGNORECASE)


def _spec_lint(mission: dict | MissionContract) -> dict:
    """Scope or criteria the executor cannot satisfy in its sandbox.

    These failed only after a full run, verification and review (idea
    01M4ADFFVD). Blocking: a target that is not a file, a criterion only a
    deployed or live system or an outside gate can confirm, and writable
    structure baselines without the ratchet lane. Advisory: a criterion that
    names a file the mission may not write, since it may only read or run that
    file; the runner still enforces writable_paths. The check blocks, quoting
    the first blocking finding, only when a blocking finding exists.
    """
    contract = _contract(mission)
    findings = []
    for field in ("included_scope", "success_criteria"):
        for text in getattr(contract, field):
            match = _NON_FILE_TARGETS.search(str(text))
            if match:
                findings.append({"rule": "non_file_target", "field": field, "text": str(text),
                                 "severity": "blocking",
                                 "fix": f"drop '{match.group(0)}': Agent OS records it itself; "
                                        "keep only changes to files in writable_paths"})
    for text in contract.success_criteria:
        match = _LIVE_CRITERIA.search(str(text))
        if match:
            sentence_start = max(str(text).rfind(". ", 0, match.start()) + 1, 0)
            if _NAMED_TEST_ASSERTS.search(str(text)[sentence_start:match.start()]):
                match = None
        if match:
            findings.append({"rule": "live_behavior_criterion", "field": "success_criteria",
                             "text": str(text), "severity": "blocking",
                             "fix": f"replace '{match.group(0)}' with behavior a focused test in "
                                    "verification_commands proves on the candidate"})
        if _READ_ONLY_WORDS.search(str(text)):
            continue
        data_end = None
        for match in _FILE_TOKEN.finditer(str(text)):
            path = match.group(1)
            if (_DATA_REFERENCE.search(str(text)[:match.start()])
                    or (data_end is not None
                        and _DATA_LIST_JOIN.fullmatch(str(text)[data_end:match.start()]))):
                data_end = match.end()
                continue
            data_end = None
            if _RUNTIME_LOCATION.match(str(text), match.end()):
                continue
            if not any(_covers(writable, path) for writable in contract.writable_paths):
                findings.append({"rule": "file_outside_writable_paths", "field": "success_criteria",
                                 "text": str(text), "path": path, "severity": "advisory",
                                 "fix": f"add {path} to writable_paths or drop the criterion"})
    if (any(_covers(writable, SLOPCHECK_BASELINES) for writable in contract.writable_paths)
            and not any(_command_exercises(command, RATCHET_LANE)
                        for command in contract.verification_commands)):
        findings.append({"rule": "structure_baselines_without_ratchet_lane",
                         "field": "verification_commands",
                         "text": f"writable_paths covers {SLOPCHECK_BASELINES} without running {RATCHET_LANE}",
                         "severity": "blocking",
                         "fix": f'add ["python3", "-m", "unittest", "{RATCHET_LANE}"] to verification_commands'})
    if not findings:
        return _check("spec_lint", "passed", [], severity="none", priority=35)
    blocking = [finding for finding in findings if finding["severity"] == "blocking"]
    if not blocking:
        return _check("spec_lint", "advisory", findings, severity="warning", priority=35)
    first = blocking[0]
    return _check("spec_lint", "blocked", findings, severity="blocking",
                  remedy=f"{first['rule']}: \"{first['text'][:160]}\" - {first['fix']}",
                  priority=35)


_ENTRY_POINT_PHRASES = ("subcommand", "sub-command", "cli command", "command-line",
                        "command line", "console script", "console-script", "entry point")
_MODULE_TARGET = re.compile(r"python3? -m ([A-Za-z_][\w.]*)")
_COMMAND_MENTION = re.compile(r"`([a-z][\w-]*) ([a-z][\w-]*)(?: [^`]*)?`")


def _console_scripts(repo_root: str) -> dict[str, str]:
    """Console script name -> module, from the repository's pyproject."""
    try:
        import tomllib
        data = tomllib.loads((Path(repo_root) / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    scripts = (data.get("project") or {}).get("scripts") or {}
    return {str(name): str(target).split(":")[0] for name, target in scripts.items()
            if isinstance(name, str) and isinstance(target, str)}


def _module_writable(mission: MissionContract, module: str) -> bool:
    """Whether the plan may write the module that implements an entry point."""
    base = module.split(":")[0].replace(".", "/")
    return any(_covers(path, candidate) for path in mission.writable_paths
               for candidate in (base + ".py", base + "/__main__.py", base + "/cli.py", base + "/"))


def _named_entry_points(mission: MissionContract, repo_root: str) -> list[str]:
    """Command-line entry points the plan adds or changes.

    A ``python3 -m package`` target anywhere in the prose, or a backticked
    ``tool subcommand`` whose tool is one of the repository's console scripts
    or a package the plan may write, when the prose speaks of a subcommand,
    CLI command, console script or entry point. Either counts only when the
    plan may write the module behind it: a plan that merely names a command
    (a regeneration step, a remedy in a message) changes nothing to smoke-test
    (refused 4 times in two weeks, 2026-11-01)."""
    scripts = _console_scripts(repo_root) if repo_root else {}
    text = "\n".join(part or "" for part in (
        mission.goal, mission.outcome, *mission.success_criteria, *mission.included_scope))
    lowered = text.lower()
    tools = {tool for tool, module in scripts.items() if _module_writable(mission, module)}
    tools.update(path.split("/")[0] for path in mission.writable_paths if "/" in path)
    found: set[str] = set()
    for match in _MODULE_TARGET.finditer(text):
        if _module_writable(mission, match.group(1)):
            found.add(f"python3 -m {match.group(1)}")
    if any(phrase in lowered for phrase in _ENTRY_POINT_PHRASES):
        for match in _COMMAND_MENTION.finditer(text):
            tool, sub = match.group(1), match.group(2)
            if tool in tools and tool not in ("python3", "python", "git", "pip"):
                found.add(f"{tool} {sub}")
    return sorted(found)


def _command_invokes(command: tuple[object, ...], entry: str, scripts: dict[str, str]) -> bool:
    text = " ".join(str(token) for token in command)
    if entry.startswith("python3 -m "):
        module = entry[len("python3 -m "):]
        return re.search(rf"-m {re.escape(module)}(\s|$)", text) is not None
    tool, sub = entry.split(" ", 1)
    if re.search(rf"(^|\s){re.escape(tool)}\s+{re.escape(sub)}(\s|$)", text):
        return True
    module = scripts.get(tool)
    return bool(module) and re.search(
        rf"-m {re.escape(module.rsplit('.', 1)[0] if module.endswith('.cli') else module)}"
        rf"(\.cli)?\s+{re.escape(sub)}(\s|$)", text) is not None


def _cli_smoke_coverage(payload: dict | MissionContract, repo_root: str) -> dict:
    """An entry point the plan adds or changes must be run once by a
    verification command on synthetic input (the 2026-09-08 trial on a
    friend's product:
    eleven new unit tests passed while the new `recall enrich` command
    failed three ways on its first real input). Nothing named means the
    check does not apply."""
    mission = _contract(payload)
    entries = _named_entry_points(mission, repo_root)
    if not entries:
        return _check("cli_smoke_coverage", "not_applicable",
                      {"entry_points": [], "uncovered": []}, severity="none", priority=36)
    scripts = _console_scripts(repo_root) if repo_root else {}
    uncovered = [entry for entry in entries
                 if not any(_command_invokes(command, entry, scripts)
                            for command in mission.verification_commands)]
    evidence = {"entry_points": entries, "uncovered": uncovered}
    if uncovered:
        named = ", ".join(f"`{entry}`" for entry in uncovered)
        return _check(
            "cli_smoke_coverage", "blocked", evidence, severity="blocking",
            remedy=(f"add a verification command that runs {named} once end-to-end "
                    "on synthetic input (a temporary directory or fixture file, replayed "
                    "responses, no network) so a green unit suite cannot hide a command "
                    "that fails on first real use. Temporary directories in verification "
                    "commands must come from Python's tempfile, never mktemp"),
            priority=36)
    return _check("cli_smoke_coverage", "passed", evidence, severity="none", priority=36)


#: Text of the criteria and scope lines readiness binds itself. harness_clause
#: recognizes them from these same values.
HOST_PROOF_CLAUSE = "Required host proof passes on the exact candidate: "
RATCHET_CLAUSE = f"{RATCHET_LANE} passes on the candidate"
DIGEST_ADVANCE_CLAUSE = (
    f"After the pinned-source edits, advance the source digest in {PROOF_MANIFEST} with "
    "`python3 tools/verify_ios_proof.py --advance-source-digest`.")
LANE_REGISTRATION_CLAUSE = (
    "Append the new focused test modules exactly once each to an "
    f"existing lane in {GATE_MANIFEST} canonical_lanes: ")
CLI_SMOKE_CLAUSE = "runs as a contained verification command and exits 0."
AGENT_API_DOC_CLAUSE = (
    "docs/AGENT_API.md describes every /api/agent/v1 route this change adds, removes or "
    "changes, and tests.test_docs_consistency passes on the candidate.")
ENTRY_POINT_CLAUSE = "Run each command-line entry point this plan adds or changes ("
SUPPORT_REGISTRY = "agentos/release_checks.py"
SUPPORT_DECLARATION_CLAUSE = f"Declare focused checks in {SUPPORT_REGISTRY} SUPPORT_CHECKS under the exact key "


ARCHITECTURE_MAP = "agentos/architecture_modules.json"
CONSUMER_DECLARATION_CLAUSE = f"Declare the checked adapter consumer in {ARCHITECTURE_MAP}: add "
GENERATED_DOCUMENT_CLAUSE = "Keep generated document "
CITATION_REGISTRY_CLAUSE = "Keep test citations in "


def support_declaration_clause(path: str) -> str:
    return (f"{SUPPORT_DECLARATION_CLAUSE}`{path}`, naming test modules that exercise it; "
            "the merge gate refuses an added file no focused check covers.")


def consumer_declaration_clause(path: str, test: str) -> str:
    return (f"{CONSUMER_DECLARATION_CLAUSE}`{test}` to focused_test_modules of the `{path}` row; "
            "the architecture contract refuses an adapter class import its row does not declare.")


def harness_clause(text: object) -> bool:
    """Whether readiness, not the planner, wrote this criterion or scope line.

    The live spec-shape flag leaves these out: on 2026-11-04 they pushed
    every focused spec over its 6-criteria or 2000-character line."""
    if not isinstance(text, str):
        return False
    return (text.startswith((HOST_PROOF_CLAUSE, RATCHET_CLAUSE, LANE_REGISTRATION_CLAUSE,
                             ENTRY_POINT_CLAUSE, SUPPORT_DECLARATION_CLAUSE,
                             CONSUMER_DECLARATION_CLAUSE, GENERATED_DOCUMENT_CLAUSE,
                             CITATION_REGISTRY_CLAUSE))
            or text in (DIGEST_ADVANCE_CLAUSE, NATIVE_RECAPTURE_CLAUSE, AGENT_API_DOC_CLAUSE)
            or (text.startswith("`python3 -m ") and text.endswith("--help` " + CLI_SMOKE_CLAUSE)))


def _bind_requirement(mission: dict, clause: str) -> None:
    for field in ("included_scope", "success_criteria"):
        values = list(mission.get(field) or [])
        if clause not in values:
            values.append(clause)
            mission[field] = values


def _bind_host_proof(mission: dict, command: list[str]) -> None:
    """Preserve deferred runtime proof as a required, explicit later stage."""
    clause = HOST_PROOF_CLAUSE + " ".join(command)
    criteria = list(mission_contract(mission).success_criteria)
    if clause not in criteria:
        mission["success_criteria"] = criteria + [clause]
    obligations = mission.get("criterion_obligations") or []
    if isinstance(obligations, dict):
        obligations = [{"criterion": criterion, **row}
                       for criterion, row in obligations.items()]
    row = {"criterion": clause, "required_proof_type": "command", "required": True,
           "stage": "pre_landing", "environment": "host", "command": command}
    if row not in obligations:
        mission["criterion_obligations"] = [
            item for item in obligations
            if not isinstance(item, dict) or item.get("criterion") != clause] + [row]


def _stage_deferred_criteria(mission: dict, evidence: dict) -> None:
    """A criterion that a deferred module must pass is proven by host proof.

    Candidate review never observes a module containment defers to the
    pre-landing host check, so it can only call such a criterion unverified
    (engine-health Build 01M64YA2XE failed review twice that way, 2026-10-29).
    The criterion moves to pre_landing/host with one command that runs every
    test module it names.
    """
    from .proof_stages import host_route
    deferred = {module for module in evidence.get("deferred_to_deploy_gate") or []
                if host_route(module.removeprefix("tests.")) is not None}
    known = set(evidence.get("named") or [])
    obligations = mission.get("criterion_obligations") or []
    if isinstance(obligations, dict):
        obligations = [{"criterion": criterion, **row}
                       for criterion, row in obligations.items()]
    rows = [row for row in obligations if isinstance(row, dict)]
    for criterion in mission_contract(mission).success_criteria:
        modules = list(dict.fromkeys(
            module for module in (match.replace("/", ".") for match in
                                  _TEST_MODULE_REFERENCE.findall(criterion))
            if module in known))
        if not deferred & set(modules) or not re.search(r"\bpass(?:es|ed)?\b", criterion, re.I):
            continue
        if any(host_route(module.removeprefix("tests.")) is None for module in modules):
            continue
        if any(row.get("criterion") == criterion and row.get("stage") not in (None, "candidate")
               for row in rows):
            continue
        rows = [row for row in rows if row.get("criterion") != criterion] + [{
            "criterion": criterion, "required_proof_type": "command", "required": True,
            "stage": "pre_landing", "environment": "host",
            "command": ["python3", "-m", "unittest", *modules]}]
        mission["criterion_obligations"] = rows


_QUALIFIED_TEST_CLASS = re.compile(
    r"\btests[./](test_[A-Za-z0-9_]+)(?:\.py)?(?:\.|::)([A-Z][A-Za-z0-9_]*)")


def _aligned_coverage(mission: dict) -> list[list[str]] | None:
    """The authored criteria_coverage rows when they align with the commands."""
    contract = mission_contract(mission)
    rows = [list(row) for row in contract.criteria_coverage]
    if ("criteria_coverage" not in contract.values
            or len(rows) != len(contract.verification_commands)):
        return None
    return rows


def _append_commands(mission: dict, commands: list[list[str]]) -> list[list[str]]:
    """Append the commands not yet present, keeping aligned coverage aligned."""
    current = [list(command) for command in mission_contract(mission).verification_commands]
    fresh = []
    for command in commands:
        if command not in current and command not in fresh:
            fresh.append(command)
    if fresh:
        rows = _aligned_coverage(mission)
        mission["verification_commands"] = current + fresh
        if rows is not None:
            mission["criteria_coverage"] = rows + [[] for _ in fresh]
    return fresh


def _drop_commands(mission: dict, indexes: list[int]) -> list[tuple[list, list[str]]]:
    """Remove commands with their coverage rows.

    Returns each removed command with the criteria no remaining command
    covers, so the caller moves that proof instead of dropping it.
    """
    commands = [list(command) for command in mission_contract(mission).verification_commands]
    rows = _aligned_coverage(mission)
    kept = [index for index in range(len(commands)) if index not in indexes]
    mission["verification_commands"] = [commands[index] for index in kept]
    if rows is None:
        return [(commands[index], []) for index in indexes if index < len(commands)]
    mission["criteria_coverage"] = [rows[index] for index in kept]
    covered = {criterion for index in kept for criterion in rows[index]}
    return [(commands[index], [criterion for criterion in rows[index] if criterion not in covered])
            for index in indexes if index < len(commands)]


def _retire_deleted_test_commands(mission: dict, mechanics: bool) -> list[list[str]]:
    """Stop running test files the plan deletes; returns the commands changed.

    Only ``python3 -m unittest <modules>`` commands are rewritten: a command
    that runs nothing else becomes the proof that the first deleted file is
    gone, in the same slot, so its coverage row stays; any other loses only
    the deleted modules. The correction turn cannot do this, because it
    restores every command it drops (2026-11-10: three plans stayed blocked).
    """
    contract = mission_contract(mission)
    deleted = {path[:-3].replace("/", "."): path for path in declared_deletions(contract)}
    commands = [list(command) for command in contract.verification_commands]
    changed, drop = [], []
    for index, command in enumerate(commands):
        argv = [str(token) for token in command]
        selection = _runner_selection(argv)
        if selection is None or selection[0] != "unittest" or "discover" in selection[1]:
            continue
        hit = [token for token in selection[1] if token in deleted]
        if not hit:
            continue
        changed.append(list(command))
        kept = [token for token in selection[1] if token not in deleted]
        if any(not token.startswith("-") for token in kept):
            commands[index] = argv[:len(argv) - len(selection[1])] + kept
            continue
        proof = _absence_proof(deleted[hit[0]])
        if proof in commands:
            drop.append(index)
        else:
            commands[index] = proof
    if not changed:
        return []
    mission["verification_commands"] = commands
    if drop and mechanics:
        _drop_commands(mission, drop)
    elif drop:
        mission["verification_commands"] = [
            command for index, command in enumerate(commands) if index not in drop]
    return changed


def _pinned_class_selections(mission: MissionContract, module: str, repo_root: str) -> list[str]:
    """tests.<module>.<Class> for each class of a Mac-pinned module the plan names.

    readiness accepts a class selection inside containment and asks for only
    the classes the change adds or edits. A qualified name may name a class
    the change adds to a writable module; a bare name counts only for a
    class the module already defines.
    """
    import ast
    text = "\n".join((mission.outcome, *mission.included_scope, *mission.success_criteria))
    try:
        tree = ast.parse((Path(repo_root) / "tests" / f"{module}.py").read_text(encoding="utf-8"))
        defined = _runnable_test_classes(tree)
    except (OSError, SyntaxError, ValueError):
        defined = set()
    named = {name for owner, name in _QUALIFIED_TEST_CLASS.findall(text) if owner == module}
    named |= {name for name in defined if re.search(rf"(?<![\w.]){re.escape(name)}\b", text)}
    added = _writable(list(mission.writable_paths), f"tests/{module}.py")
    return [f"tests.{module}.{name}" for name in sorted(named) if name in defined or added]


def _runnable_test_classes(tree) -> set[str]:
    """Module classes a unittest selection can run: a TestCase with a test.

    A stub helper the plan names (2026-11-15: MechanicalGateStubRemote in a
    risk note) is no test class; selecting it exits 1 on every candidate.
    A base counts as a TestCase when its name ends in "Case" or it is such a
    class of this module; tests may come from any base in the module.
    """
    import ast
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}

    def bases(node):
        return [base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                for base in node.bases]

    def case(name, seen=()):
        node = classes.get(name)
        return node is not None and name not in seen and any(
            base.endswith("Case") or case(base, (*seen, name)) for base in bases(node))

    def tested(name, seen=()):
        node = classes.get(name)
        return node is not None and name not in seen and (any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test")
            for item in node.body) or any(tested(base, (*seen, name)) for base in bases(node)))
    return {name for name in classes if case(name) and tested(name)}


_HOST_PROOF_MODULE = re.compile(r"\btests[./](test_[A-Za-z0-9_]+)")
_HOST_PROOF_SCRIPT = re.compile(r"\btools/postgres_[A-Za-z0-9_]+_proof\.py\b")


def canonical_host_command(command) -> list[str] | None:
    """The accepted form of a host proof the model wrote another way.

    Readiness accepts only ``python3 -m unittest tests.test_x`` or a
    registered disposable proof script. Class or method selections, pytest,
    shell wrappers and interpreter flags name the same modules; the whole
    module is the host proof. Returns None when the command names none."""
    from .proof_stages import host_checks
    if not isinstance(command, list) or host_checks(command):
        return None
    text = " ".join(str(token) for token in command)
    scripts = list(dict.fromkeys(_HOST_PROOF_SCRIPT.findall(text)))
    modules = list(dict.fromkeys(f"tests.{name}" for name in _HOST_PROOF_MODULE.findall(text)))
    if modules:
        return ["python3", "-m", "unittest", *modules]
    if len(scripts) == 1:
        return ["python3", scripts[0]]
    return None


def _canonical_host_proofs(mission: dict, repairs: list[dict]) -> None:
    """Rewrite authored host proofs to the accepted command form, recorded."""
    rows = mission.get("criterion_obligations")
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict) or row.get("stage") != "pre_landing":
            continue
        canonical = canonical_host_command(row.get("command"))
        if canonical is not None:
            repairs.append({"check": "host_proof_form", "criterion": row.get("criterion"),
                            "authored": row.get("command"), "canonical": canonical})
            row["command"] = canonical


def _place_mac_pinned_proof(mission: dict, repo_root: str, repairs: list[dict]) -> None:
    """Replace each whole Mac-pinned module in an authored command with its
    named classes, and require the whole module as a pre-landing host proof.

    The remedy readiness's mac_pinned_verification names, applied before
    readiness while criteria_coverage still matches the authored commands.
    A command left selecting nothing is dropped with its coverage row, and a
    criterion only that command covered moves to the module's host proof.
    """
    from .planning_consistency import _selects_tests, _stage_on_host
    pinned = {f"tests.{module}" for module in mac_only_modules()}
    hazardous = _hazardous_modules(repo_root)
    contract = mission_contract(mission)
    commands = [list(command) for command in contract.verification_commands]
    placed, modules, selections, dropped = [], [], [], []
    for index, command in enumerate(commands):
        selection = _runner_selection([str(token) for token in command])
        named = (sorted(pinned.intersection(selection[1]))
                 if selection and selection[0] == "unittest" else [])
        if not named:
            placed.append(command)
            continue
        replaced = []
        for token in command:
            if token not in named:
                replaced.append(token)
            elif token.rsplit(".", 1)[-1] not in hazardous:
                classes = _pinned_class_selections(contract, token.rsplit(".", 1)[-1], repo_root)
                replaced.extend(name for name in classes if name not in replaced)
                selections.extend(name for name in classes if name not in selections)
        modules.extend(module for module in named if module not in modules)
        placed.append(replaced)
        if not _selects_tests([str(token) for token in replaced]):
            dropped.append(index)
    if not modules:
        return
    mission["verification_commands"] = placed
    moved_from = _drop_commands(mission, dropped)
    for module in modules:
        _bind_host_proof(mission, ["python3", "-m", "unittest", module])
    moved = []
    for index, (_, criteria) in zip(dropped, moved_from):
        named = sorted(pinned.intersection(_runner_selection(
            [str(token) for token in commands[index]])[1]))
        for criterion in criteria:
            if criterion not in moved:
                _stage_on_host(mission, criterion, ["python3", "-m", "unittest", *named])
                moved.append(criterion)
    repairs.append({"check": "mac_pinned_verification", "host_proof_modules": modules,
                    "dropped_verification_commands": [commands[index] for index in dropped],
                    "moved_criteria": moved,
                    **({"class_selections": selections} if selections else {})})


def _hazardous_modules(repo_root: str) -> frozenset[str]:
    from .verification_preflight import hazardous_test_modules
    return hazardous_test_modules(repo_root)


#: A criterion naming a host or external proof of the test module it names.
_HOST_PROOF_WORDING = re.compile(r"\b(?:host|external)\s+proofs?\b", re.I)


def _held_gate_only_modules(mission: MissionContract, writable: set[str],
                            repo_root: str) -> frozenset[str]:
    """Writable gate-only modules no command runs and containment does not add.

    Each has a bound whole-module host proof or no landing host that can run it.
    """
    from .proof_stages import host_route
    from .verification_preflight import _bound_host_modules
    gate_only = static_facts.gate_only_modules(repo_root) or frozenset()
    candidates = [module for module in writable
                  if module.removeprefix("tests.") in gate_only
                  and not any(_command_exercises(command, module)
                              for command in mission.verification_commands)]
    if not candidates:
        return frozenset()
    bound = _bound_host_modules(mission.to_payload())
    return frozenset(module for module in candidates
                     if module.removeprefix("tests.") in bound
                     or host_route(module.removeprefix("tests.")) is None)


def _remove_gate_only_commands(mission: dict, modules: set[str]) -> set[str]:
    """Remove explicit gate-only selections, retaining other tests and coverage."""
    commands = [list(command) for command in mission_contract(mission).verification_commands]
    dropped, selected = [], {}
    for index, command in enumerate(commands):
        selection = _runner_selection([str(token) for token in command])
        if selection is None:
            continue
        hits = {token for token in selection[1]
                if modules.intersection(match.replace("/", ".") for match in
                                        _TEST_MODULE_REFERENCE.findall(str(token)))}
        if not hits:
            continue
        selected[index] = sorted({match.replace("/", ".") for token in hits
                                  for match in _TEST_MODULE_REFERENCE.findall(str(token))} & modules)
        commands[index] = [token for token in command if token not in hits]
        if not planning_consistency._selects_tests(commands[index]):
            dropped.append(index)
    mission["verification_commands"] = commands
    for index, (_, criteria) in zip(dropped, _drop_commands(mission, dropped)):
        from .proof_stages import host_route
        if all(host_route(name.removeprefix("tests.")) is not None for name in selected[index]):
            for criterion in criteria:
                planning_consistency._stage_on_host(
                    mission, criterion, ["python3", "-m", "unittest", *selected[index]])
    return {name for index in dropped for name in selected[index]}


def _bind_writable_gate_only_proofs(mission: dict, repo_root: str, repairs: list[dict]) -> None:
    """Require whole-module host proof for each explicitly writable gate-only
    module without bound host proof, when some landing host can run it.

    Only planning and correction reach this, through the mechanics boundary,
    so an approved plan keeps its bytes. A criterion that already names a
    host or external proof of the module carries the proof instead of a
    duplicate clause. A module no landing host can run gets no obligation and
    keeps preflight's gate_only_module_proof_gap warning.
    """
    from .proof_stages import authored_rows, candidate_criteria, host_route
    from .verification_preflight import _gate_only_proof_gaps
    contract = mission_contract(mission)
    explicit = set(contract.writable_paths) - set(declared_deletions(contract))
    removed = _remove_gate_only_commands(mission, {
        f"tests.{name}" for name in static_facts.gate_only_modules(repo_root) or ()
        if f"tests/{name}.py" in explicit})
    modules = [f"tests.{name}" for name in _gate_only_proof_gaps(
                   contract.writable_paths, contract.verification_commands, repo_root, mission)
               if f"tests/{name}.py" in explicit and host_route(name) is not None]
    staged: dict[str, list[str]] = {}
    for module in modules:
        command = ["python3", "-m", "unittest", module]
        clause = HOST_PROOF_CLAUSE + " ".join(command)
        named = next((criterion for criterion in contract.success_criteria
                      if criterion != clause and (
                          (_HOST_PROOF_WORDING.search(criterion) and module in {
                              match.replace("/", ".") for match in
                              _TEST_MODULE_REFERENCE.findall(criterion)})
                          or any(row.get("criterion") == criterion
                                 and _command_exercises(row.get("command") or [], module)
                                 for row in authored_rows(mission)))), None)
        if named is None and module in removed:
            # An authored command without a coverage row still belongs to
            # the existing plan. Move its proof without appending a criterion.
            named = next(iter(candidate_criteria(mission)), None)
        if named is None:
            _bind_host_proof(mission, command)
        else:
            staged.setdefault(named, []).append(module)
    for criterion, names in staged.items():
        rows = authored_rows(mission)
        existing = next((row for row in rows if row.get("criterion") == criterion), {})
        mission["criterion_obligations"] = [
            row for row in rows if row.get("criterion") != criterion] + [{
                **existing, "criterion": criterion, "required_proof_type": "command",
                "required": True, "stage": "pre_landing", "environment": "host",
                "command": ["python3", "-m", "unittest", *names]}]
    if modules:
        repairs.append({"check": "criteria_test_coverage", "host_proof_modules": modules})


def _impact_modules(paths: list[str], repo_root: str) -> dict[str, str]:
    """Test module -> reason, from the repository's own impact selectors.

    The architecture map's declared focus for each writable path, and the
    repository gates the deploy gate runs for the change (structure ratchet
    lane, mission-get census, prompt-registry pin, drift gates).
    """
    from .impact_map import REGISTRY
    from .test_impact import declared_focus, repository_gates
    root = Path(repo_root)
    selected: dict[str, str] = {}
    try:
        mapping = json.loads((root / REGISTRY).read_text(encoding="utf-8"))
        for path in paths:
            focused = declared_focus(mapping, path)
            for module in focused if isinstance(focused, list) else ():
                if isinstance(module, str) and module.startswith("test_") and module.isidentifier():
                    selected.setdefault(module, f"{path}:declared_focus")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        # Without a reference index, only the changed files themselves are
        # checked for a prompt registration; building one costs seconds.
        for module, reason in repository_gates(root, paths, [], index={"files": []}).items():
            selected.setdefault(module, reason)
    except (OSError, ValueError):
        pass
    return selected


#: The most gate-selected modules one plan adds to contained verification.
#: Every eligible module counts in ranked order, run or not, so a repeated
#: closure finds the same prefix covered and adds nothing more.
GATE_IMPACT_MAX_MODULES = 40
GATE_IMPACT_CHECK = "gate_impact_selection"


def _gate_impact_manifest(repo_root: str, base: str) -> tuple[tuple | None, str]:
    """(registered, hermetic, base commit) from the gate manifest at the
    recorded base, or None and why not.

    The path selectors read the observed tree, so it must be that base.
    """
    from .git_inspection import GitInspectionError
    from .test_impact import _gate_manifest_registry
    if not base:
        return None, "the plan records no repository.base_commit"
    try:
        head = _run_git(repo_root, ["rev-parse", "--verify", "HEAD^{commit}"])
        bound = _run_git(repo_root, ["rev-parse", "--verify", f"{base}^{{commit}}"])
        if head.returncode or bound.returncode:
            return None, f"base {base} is not observable in the planning tree"
        if head.stdout.strip() != bound.stdout.strip():
            return None, f"the planning tree is {head.stdout.strip()}, not the recorded base {base}"
        commit = bound.stdout.strip()
        manifest = _gate_manifest_registry(Path(repo_root), commit)
    except (GitInspectionError, OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, f"{GATE_MANIFEST} at {base} is unusable: {exc}"
    if manifest is None:
        return None, f"no {GATE_MANIFEST} at {base}"
    return (*manifest, commit), ""


def _gate_path_checks(paths: list[str], repo_root: str, hermetic: frozenset[str]) -> dict[str, str]:
    """Check -> reason, from the composition gate's own per-path selectors.

    plan_release_impact and plan_test_impact both read a candidate delta,
    and a plan has none, so only their path selectors run here, over the
    writable paths as if each changed: the release-wide lanes, focused
    checks and consumers per path, the iOS contract reach, direct test
    importers and import-selected command proofs. Names keep the gate's
    form: a test module, a class or method in one, or a tools/ proof.
    """
    from .impact_map import REGISTRY
    from .test_impact import (
        IOS_CONTRACT_PROOF, RELEASE_WIDE_MODULES, _observed_test_references, declared_focus,
        direct_import_checks, disposable_command_proofs, file_obligations, focused_path_checks,
        focused_proof_exemption, import_selected_proofs, merged_support_checks, proof_reach)
    root = Path(repo_root)
    selected = dict.fromkeys(RELEASE_WIDE_MODULES, "release_wide")
    try:
        mapping = json.loads((root / REGISTRY).read_text(encoding="utf-8"))
        if not isinstance(mapping.get("modules"), list):
            raise ValueError(f"{REGISTRY} has no module rows")
    except (OSError, ValueError, AttributeError):
        mapping = {"modules": []}
    try:
        commands = disposable_command_proofs(root)
    except (OSError, ValueError):
        commands = ()
    support = merged_support_checks(root)
    references = _observed_test_references(root, sorted(
        source for source in [*(root / "tests").glob("*.py"), *(root / name for name in commands)]
        if source.is_file()))
    files = [path for path in dict.fromkeys(paths)
             if path and not path.endswith("/") and not any(char in path for char in "*?[")
             and not (root / path).is_dir()]
    for path in files:
        exemption = focused_proof_exemption(root, path)
        found: set[str] = set()
        if exemption == "test_module":
            stem = Path(path).stem
            found.add(stem)
            if (root / "tests/test_test_liveness.py").is_file():
                found.add("test_test_liveness")
            if (Path(path).parent.as_posix() == "tests" and stem in hermetic
                    and (root / "tests/test_test_impact.py").is_file()):
                found.add("test_test_impact")
        if path.startswith(CORPUS_ROOTS) and path.endswith(".md"):
            found.add(CORPUS_LANE.removeprefix("tests."))
        found.update({"runbook": ("test_runbooks",),
                      "web_asset": ("test_work_calibration",)}.get(exemption, ()))
        if exemption is None:
            try:
                focused = declared_focus(mapping, path)
            except (KeyError, TypeError):
                focused = None
            if not isinstance(focused, dict):
                consumers = file_obligations(root, references, path, support=support)
                if path in commands:
                    consumers.add(path)
                found.update(focused_path_checks(root, root, path, focused=focused, consumers=consumers,
                                                 support=support, commands=commands))
        for check in sorted(found):
            selected.setdefault(check, f"{path}:path_check")
    if (root / IOS_CONTRACT_PROOF).is_file() and set(files) & proof_reach(str(root), IOS_CONTRACT_PROOF):
        selected.setdefault(Path(IOS_CONTRACT_PROOF).stem, "ios_contract_reach")
    for module in sorted(direct_import_checks(references, files)[0]):
        selected.setdefault(module, "direct_import")
    try:
        proofs = import_selected_proofs(root, files, set(selected), commands)
    except Exception:  # Optional in the gate too: any read failure drops this step.
        proofs = []
    for proof in proofs:
        selected.setdefault(proof, "import_selected_proof")
    return selected


def _gate_impact_selection(contract: MissionContract, repo_root: str, preferred) -> dict:
    """The merge gate's checks for the writable paths, ranked for containment.

    Returns {"skipped": cause} without a usable gate manifest at the
    recorded base. Otherwise "checks" holds each selected test module or
    command proof present at the base and not deleted, and "contained" the
    ones containment may run, in cap order: the ``preferred`` modules
    (impact_selection's own) first, then by name. A module is contained
    when the base allowlists it as hermetic, its source there has no
    hermetic marker, and it is neither a hazard nor Mac-pinned.
    """
    from .test_impact import _marker_hits_at
    manifest, cause = _gate_impact_manifest(repo_root, contract.repository.base_commit)
    if manifest is None:
        return {"skipped": cause}
    _, hermetic, commit = manifest
    root = Path(repo_root)
    writable = list(contract.writable_paths)
    deleted = set(declared_deletions(contract))
    pinned, hazardous = mac_only_modules(), _hazardous_modules(repo_root)
    gate_only = {module for module in static_facts.gate_only_modules(repo_root) or ()
                 if f"tests/{module}.py" in writable}
    checks = [check for check in sorted({
                  name if name.startswith("tools/") else name.split(".")[0]
                  for name in _gate_path_checks(writable, repo_root, hermetic)})
              if check not in gate_only
              and (path := check if check.startswith("tools/") else f"tests/{check}.py") not in deleted
              and (root / path).is_file()]
    contained = [check for check in checks
                 if not check.startswith("tools/") and check in hermetic and check not in hazardous
                 and check not in pinned and not _marker_hits_at(root, commit, check)]
    return {"checks": checks,
            "contained": sorted(contained, key=lambda check: (check not in preferred, check))}


def _gate_impact_capped(gate: dict) -> frozenset[str]:
    """Contained modules beyond the cap; no closure adds them."""
    return frozenset(f"tests.{check}" for check in gate.get("contained", [])[GATE_IMPACT_MAX_MODULES:])


def _close_gate_impact(mission: dict, gate: dict, repairs: list[dict], first: int) -> None:
    """Place every check the merge gate selects for the writable paths.

    A contained module no command runs joins verification_commands, within
    the first GATE_IMPACT_MAX_MODULES of the ranking, run or not, so a
    repeated closure adds none. A hazard, a Mac-pinned or non-hermetic
    module, or a command proof never runs contained: it becomes a required
    host proof where a landing host can run it, and otherwise stays with
    the merge gate. A check a command or required host proof already runs
    whole is skipped. A skipped selection adds nothing; its cause joins
    this closure's impact_selection record (from ``first`` in ``repairs``),
    or a record of its own.
    """
    from .proof_stages import host_checks, host_route, requirements
    if "skipped" in gate:
        skipped = {"base_commit": mission_contract(mission).repository.base_commit,
                   "cause": gate["skipped"]}
        record = next((row for row in repairs[first:] if row.get("check") == "impact_selection"), None)
        if record is None:
            repairs.append({"check": GATE_IMPACT_CHECK, "gate_impact_skipped": skipped})
        else:
            record["gate_impact_skipped"] = skipped
        return
    contract = mission_contract(mission)
    commands = [list(command) for command in contract.verification_commands]
    hosts = [row.get("command") or [] for row in requirements(mission)
             if row["stage"] == "pre_landing" and row["environment"] == "host"
             and row.get("required", not row.get("advisory", False)) is True]
    contained, capped = set(gate["contained"]), _gate_impact_capped(gate)
    added, bound, deferred, over_cap = [], [], [], []
    for check in gate["checks"]:
        proof = check.startswith("tools/")
        dotted = check[:-3].replace("/", ".") if proof else f"tests.{check}"
        if any(_command_exercises(command, dotted) for command in [*commands, *hosts]):
            continue
        command = ["python3", check] if proof else ["python3", "-m", "unittest", dotted]
        if dotted in capped:
            over_cap.append(dotted)
        elif check in contained:
            added.append(command)
        elif host_checks(command) and host_route(check) is not None:
            _bind_host_proof(mission, command)
            bound.append(check if proof else dotted)
        else:
            deferred.append(check if proof else dotted)
    fresh = _append_commands(mission, added)
    if fresh or bound or deferred or over_cap:
        repairs.append({"check": GATE_IMPACT_CHECK, "added_verification_commands": fresh,
                        **({"host_proof_modules": bound} if bound else {}),
                        **({"deferred_checks": deferred} if deferred else {}),
                        **({"over_cap": over_cap} if over_cap else {})})


def _fill_mechanics(mission: dict, repo_root: str, repairs: list[dict]) -> None:
    """Add the proof mechanics the writable paths determine.

    Selected hermetic test modules join verification_commands. A selected
    Mac-pinned module becomes a required whole-module host proof, plus a
    contained run of the classes the plan names. A selected hazardous module
    stays with the deploy gate. A gate-composition surface adds the hermetic
    lane characterization, and every plan runs git diff --check. The merge
    gate's own selection for the writable paths closes last. Authored
    commands, criteria and coverage stay as written; a second closure adds
    nothing.
    """
    from .proof_stages import requirements
    from .test_impact import MAX_ADDED_MODULES
    from .verification_preflight import (
        GATE_LANE_CHARACTERIZATION_MODULE, _check_gate_lane_characterization_coverage)
    first = len(repairs)
    contract = mission_contract(mission)
    writable = list(contract.writable_paths)
    commands = [list(command) for command in contract.verification_commands]
    deleted = declared_deletions(contract)
    hosts = [row.get("command") or [] for row in requirements(mission)
             if row["stage"] == "pre_landing" and row["environment"] == "host"
             and row.get("required", not row.get("advisory", False)) is True]
    root = Path(repo_root)
    pinned, hazardous = mac_only_modules(), _hazardous_modules(repo_root)
    gate_only = {module for module in static_facts.gate_only_modules(repo_root) or ()
                 if f"tests/{module}.py" in writable}
    selected = _impact_modules(writable, repo_root)
    gate = _gate_impact_selection(contract, repo_root, selected)
    capped = _gate_impact_capped(gate)
    added, host_modules, classes, held, over_cap = [], [], [], [], []
    focused = 0
    for module, reason in sorted(selected.items()):
        dotted = f"tests.{module}"
        if (module in gate_only or not (root / "tests" / f"{module}.py").is_file()
                or f"tests/{module}.py" in deleted
                or any(_command_exercises(command, dotted) for command in [*commands, *hosts])):
            continue
        if module in pinned:
            host_modules.append(dotted)
            if module not in hazardous:
                classes.extend(name for name in _pinned_class_selections(contract, module, repo_root)
                               if not any(name in command for command in commands))
        elif module in hazardous:
            held.append(dotted)
        elif "repository_gate" in reason:
            # Repository gates are exempt from the additions cap, as in test_impact.
            added.append(["python3", "-m", "unittest", dotted])
        elif focused >= MAX_ADDED_MODULES or dotted in capped:
            # The gate's cap holds across closures; this one counts only uncovered modules.
            over_cap.append(dotted)
        else:
            focused += 1
            added.append(["python3", "-m", "unittest", dotted])
    for dotted in host_modules:
        _bind_host_proof(mission, ["python3", "-m", "unittest", dotted])
    lane = [["python3", "-m", "unittest", f"tests.{GATE_LANE_CHARACTERIZATION_MODULE}"]] if (
        GATE_LANE_CHARACTERIZATION_MODULE not in hazardous
        and _check_gate_lane_characterization_coverage(writable, commands + added, repo_root)) else []
    diff = [list(DIFF_CHECK)] if (root / ".git").exists() else []
    absent = [_absence_proof(path) for path in deleted]
    for check, fresh, extra in (
            ("deleted_test_proof", _append_commands(mission, absent), {}),
            ("impact_selection", _append_commands(mission, added), {
                **({"deferred_to_deploy_gate": held} if held else {}),
                **({"over_cap": over_cap} if over_cap else {})}),
            ("mac_pinned_selection",
             _append_commands(mission, [["python3", "-m", "unittest", *classes]] if classes else []),
             {"host_proof_modules": host_modules} if host_modules else {}),
            ("gate_lane_characterization", _append_commands(mission, lane), {}),
            ("diff_check", _append_commands(mission, diff), {})):
        if fresh or (check == "mac_pinned_selection" and extra):
            repairs.append({"check": check, "added_verification_commands": fresh, **extra})
    _close_gate_impact(mission, gate, repairs, first)


def _final_consistency(mission, baseline, coverage):
    payload = mission.to_payload()
    required = [SLOPCHECK_BASELINES] if baseline["severity"] == "blocking" else []
    problems = planning_consistency.findings(payload, required_paths=required,
        deferred_modules=coverage["evidence"].get("deferred_to_deploy_gate", []))
    from .proof_stages import authored_findings
    problems.extend(authored_findings(payload))
    return _check("planning_consistency", "blocked" if problems else "passed",
        {"findings": problems, "canonical": planning_consistency.facts(payload)},
        severity="blocking" if problems else "none", priority=9,
        remedy=problems[0]["message"] if problems else None)


#: A retained-candidate continuation's binding: its reference, the bound
#: base, the measured diff and the plan's own correction allowance.
RETAINED_FIELD = planning_consistency.RETAINED_FIELD
#: The Conversation field naming the retained head a reply continues from.
RETAINED_REFERENCE = "retained_candidate_reference"
RETAINED_CHECK = "retained_candidate_envelope"
_FULL_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def measure_retained_diff(repo_root: str, base: str, head: str) -> dict:
    """The complete diff a retained head adds to its bound base, read-only.

    Measured from their merge base, as the squash start applies it: every
    changed path, deletions and both rename endpoints included, and numstat
    lines, where a binary file counts as a path without lines. Raises
    ValueError naming an absent commit or unrelated history, and
    GitInspectionError for an observation that did not fully succeed.
    """
    from .git_inspection import (
        INCOMPLETE_OBSERVATION, NO_EXTERNAL_DIFF, READ_ONLY_CONFIG, READ_ONLY_ENV,
        GitInspectionError, check, decode_text, execute, parse_numstat_z)
    operation = "readiness.retained_candidate"

    def git(stage, *argv, absent=False):
        result = execute(list(argv), cwd=repo_root, operation=operation, stage=stage,
                         env=dict(READ_ONLY_ENV), config=READ_ONLY_CONFIG)
        output = check(result, operation=operation, stage=stage, ok_returncodes=(0, 1) if absent else (0,))
        return None if result.returncode else output

    for name, commit in (("base", base), ("head", head)):
        if git(f"{name}_commit", "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", absent=True) is None:
            raise ValueError(f"retained_{name}_missing")
    merge_base = git("merge_base", "merge-base", base, head, absent=True)
    if merge_base is None:
        raise ValueError("retained_history_unrelated")
    merge_base = decode_text(merge_base, operation=operation, stage="merge_base").strip()
    diff = ("diff", NO_EXTERNAL_DIFF, "--no-textconv")
    lines = parse_numstat_z(git("numstat", *diff, "--numstat", "-z", "-M", merge_base, head),
                            operation=operation, stage="numstat")
    names = git("paths", *diff, "--name-only", "-z", "--no-renames", merge_base, head)
    if names and not names.endswith(b"\0"):
        raise GitInspectionError(INCOMPLETE_OBSERVATION, operation=operation, stage="paths",
                                 detail="path output is not NUL-terminated")
    files = sorted({decode_text(name, operation=operation, stage="paths")
                    for name in names[:-1].split(b"\0")} if names else set())
    if not set(lines.paths) <= set(files):
        raise GitInspectionError(INCOMPLETE_OBSERVATION, operation=operation, stage="paths",
                                 detail="numstat names a path the changed-path list lacks")
    return {"merge_base": merge_base, "files": files, "file_count": len(files),
            "lines_added": lines.lines_added, "lines_removed": lines.lines_removed,
            "diff_lines": lines.lines_added + lines.lines_removed,
            "binary_files": sorted(set(lines.binary_paths))}


def _problem(code: str, reason: str) -> dict:
    return {"code": code, "reason": reason}


def _retained_measurement(reference, base: str, repo_root: str) -> tuple[dict | None, dict | None]:
    """(measurement, None), or (None, problem) with a concrete blocking reason."""
    from .git_inspection import GitInspectionError
    problem = reference.get("problem") if isinstance(reference, dict) else None
    if isinstance(problem, dict) and str(problem.get("code") or "").startswith("retained_reference_"):
        return None, problem  # Only a new reply can name another head.
    head = reference.get("head_commit") if isinstance(reference, dict) else None
    if not isinstance(head, str) or not _FULL_COMMIT.fullmatch(head):
        return None, _problem("retained_reference_invalid",
                              f"the retained head {str(head)[:80]!r} is not a full commit id")
    if not isinstance(base, str) or not _FULL_COMMIT.fullmatch(base):
        return None, _problem("retained_base_invalid",
                              f"repository.base_commit {str(base)[:80]!r} is not a full commit id")
    reasons = {
        "retained_base_missing": f"the bound base {base} is not in the repository object store",
        "retained_head_missing": f"the retained head {head} is not in the repository object store",
        "retained_history_unrelated": f"the retained head {head} shares no history with the bound base {base}"}
    try:
        return measure_retained_diff(repo_root, base, head), None
    except ValueError as error:
        return None, _problem(str(error), reasons.get(str(error), str(error)))
    except GitInspectionError as error:
        return None, _problem("retained_diff_unobservable",
                              error.blocking_reason("the retained candidate diff could not be observed"))


def _retained_plan(mission: dict, reference) -> dict:
    """Measure a continuation once, against the plan as the planner wrote it.

    The plan's own paths and limits are its correction allowance; a binding
    an earlier readiness pass left for the same head keeps its allowance.
    """
    snapshot = mission_contract(mission)
    source, head = ((reference.get("source"), reference.get("head_commit")) if isinstance(reference, dict)
                    else (None, None))
    writable = list(dict.fromkeys(path for path in snapshot.writable_paths if path))
    prior = mission.get(RETAINED_FIELD)
    allowance = (prior.get("correction_allowance") if isinstance(prior, dict) and prior.get("head_commit") == head
                 else None)
    if not isinstance(allowance, dict):
        allowance = {"writable_paths": writable, "max_files": snapshot.limits.max_files or 0,
                     "max_diff_lines": snapshot.limits.max_diff_lines or 0}
    base = snapshot.repository.base_commit
    measured, problem = _retained_measurement(reference, base, str(snapshot.repository.root or ""))
    return {"binding": {"source": str(source or "unknown"), "base_commit": base, "head_commit": head,
                        "correction_allowance": allowance},
            "writable": writable, "measured": measured, "problem": problem}


def _retained_paths(writable: list[str], plan: dict) -> list[str]:
    """``writable`` with each retained file no entry covers appended."""
    files = plan["measured"]["files"] if plan["measured"] else []
    return writable + [path for path in files if not _writable(writable, path)]


def _apply_retained(mission: dict, plan: dict) -> list[dict]:
    """Bind the plan's measurement, cover its files and size its limits; the repair, if any."""
    binding, measured = dict(plan["binding"]), plan["measured"]
    if measured is None:
        mission[RETAINED_FIELD] = {**binding, "problem": plan["problem"]}
        return []
    snapshot = mission_contract(mission)
    files_limit, lines_limit = snapshot.limits.max_files, snapshot.limits.max_diff_lines
    paths = _retained_paths(list(dict.fromkeys(path for path in snapshot.writable_paths if path)), plan)
    added = [path for path in measured["files"] if not _writable(plan["writable"], path)]
    required_files = len(set(measured["files"]) | set(paths))
    required_lines = measured["diff_lines"] + int(binding["correction_allowance"].get("max_diff_lines") or 0)
    closed_files = 0 if files_limit == 0 else max(files_limit or 0, required_files)
    closed_lines = max(lines_limit or 0, required_lines)
    limits = dict(snapshot.limits.values)
    if closed_files != files_limit:
        limits["max_files"] = closed_files
    if closed_lines != lines_limit:
        limits["max_diff_lines"] = closed_lines
    mission.update(writable_paths=paths, limits=limits)
    shown = {key: value for key, value in measured.items() if key not in ("merge_base", "files")}
    mission[RETAINED_FIELD] = {**binding, "merge_base": measured["merge_base"],
                               "measurement": {**shown, "files": measured["files"]},
                               "required": {"max_files": required_files, "max_diff_lines": required_lines}}
    if not added and closed_files == files_limit and closed_lines == lines_limit:
        return []
    return [{"check": RETAINED_CHECK, "source": binding["source"], "base_commit": binding["base_commit"],
             "head_commit": binding["head_commit"], "merge_base": measured["merge_base"], "measurement": shown,
             "correction_allowance": {key: binding["correction_allowance"].get(key)
                                      for key in ("max_files", "max_diff_lines")},
             "added_writable_paths": added,
             "before": {"writable_paths": plan["writable"], "max_files": files_limit, "max_diff_lines": lines_limit},
             "after": {"writable_paths": paths, "max_files": closed_files, "max_diff_lines": closed_lines}}]


def close_retained_candidate(payload: dict, reference) -> tuple[dict, list[dict]]:
    """Size a retained-candidate continuation for its complete diff from the bound base.

    Gate re-issues and Executor starting-point replies both arrive here with
    the reference ``gate_reissue.continuation_reference`` resolved. Each
    retained file joins writable_paths; max_files covers the union of the
    retained files and the plan's paths, an overlap counted once, and
    max_diff_lines the retained lines plus the plan's correction allowance.
    A larger supplied file limit stands. The binding records the allowance,
    so repeated readiness keeps the same limits and adds no second repair. A
    reference or observation problem is bound for readiness to block on.
    """
    mission = deepcopy(payload)
    if reference is None:
        return mission, []
    return mission, _apply_retained(mission, _retained_plan(mission, reference))


def _retained_candidate_envelope(payload: dict | MissionContract) -> dict | None:
    """Blocking unless the bound retained diff fits this plan's paths and limits.

    The diff is a pure function of two exact commits, so the measurement the
    closure bound is checked here without running Git again.
    """
    mission = _contract(payload)
    binding = mission.to_payload().get(RETAINED_FIELD)
    if binding is None:
        return None
    measured = binding.get("measurement") if isinstance(binding, dict) else None
    allowance = binding.get("correction_allowance") if isinstance(binding, dict) else None
    reasons = []
    if not isinstance(binding, dict):
        reasons.append("the retained-candidate binding is malformed")
    elif isinstance(binding.get("problem"), dict):
        reasons.append(str(binding["problem"].get("reason") or binding["problem"].get("code")))
    elif binding.get("base_commit") != mission.repository.base_commit:
        reasons.append(f"the retained diff was measured from base {binding.get('base_commit')}, "
                       f"not the bound base {mission.repository.base_commit}")
    elif not isinstance(measured, dict) or not isinstance(allowance, dict):
        reasons.append("the retained-candidate binding carries no measurement")
    evidence = {"binding": binding}
    if not reasons:
        files = [str(path) for path in measured.get("files") or []]
        writable = list(mission.writable_paths)
        required_files = len(set(files) | set(writable))
        required_lines = int(measured.get("diff_lines") or 0) + int(allowance.get("max_diff_lines") or 0)
        uncovered = [path for path in files if not _writable(writable, path)]
        evidence.update(uncovered=uncovered, required={"max_files": required_files, "max_diff_lines": required_lines})
        if uncovered:
            reasons.append(f"writable_paths do not cover the retained files {', '.join(uncovered[:10])}")
        if mission.limits.max_files != 0 and (mission.limits.max_files or 0) < required_files:
            reasons.append(f"max_files {mission.limits.max_files} is under the {required_files} retained "
                           "and correction files")
        if (mission.limits.max_diff_lines or 0) < required_lines:
            reasons.append(f"max_diff_lines {mission.limits.max_diff_lines} is under the {measured.get('diff_lines')} "
                           f"retained lines plus the {allowance.get('max_diff_lines')}-line correction allowance")
    if not reasons:
        return _check(RETAINED_CHECK, "passed", evidence, severity="none", priority=41)
    evidence["reasons"] = reasons
    return _check(RETAINED_CHECK, "blocked", evidence, severity="blocking", priority=41,
                  remedy=("size the retained-candidate continuation from its bound base: " + "; ".join(reasons)))


def close_planning_requirements(
    payload: dict, *, graph=None, observation_root: str | None = None,
    mechanics: bool = False, retained=None,
) -> tuple[dict, list[dict]]:
    """Close deterministic readiness requirements on a model-authored plan.

    One evaluation shares the live test-file inventory between preflight and
    coverage. A later call builds its own inventory from the files on disk.
    ``mechanics`` also fills the proof mechanics an Agent OS plan's writable
    paths determine (``_place_mac_pinned_proof`` and ``_fill_mechanics``).
    ``retained`` is a continuation's reference: its files join the paths
    first and its diff sizes the limits last (``close_retained_candidate``).
    """
    from .verification_preflight import hazard_evaluation_scope
    with hazard_evaluation_scope():
        return _close_planning_requirements(
            payload, graph=graph, observation_root=observation_root,
            mechanics=mechanics, retained=retained)


#: A trailing directory glob means "everything under this folder", which is
#: what a bare prefix already means; preflight refuses any glob because it can
#: never match a changed file (d768e604, 2026-08-05).
_DIRECTORY_GLOB = re.compile(r"([^*?\[\]]+)/\*{1,2}")


def _rewrite_directory_globs(mission: dict, writable: list[str], repairs: list[dict]) -> list[str]:
    """Rewrite ``dir/*`` and ``dir/**`` entries to the ``dir`` prefix and record it.
    Any other glob is left for preflight to refuse."""
    rewritten = {path: match.group(1) for path in writable
                 if (match := _DIRECTORY_GLOB.fullmatch(path))}
    if not rewritten:
        return writable
    writable = list(dict.fromkeys(rewritten.get(path, path) for path in writable))
    mission["writable_paths"] = writable
    repairs.append({"check": "glob_writable_path", "rewritten": rewritten})
    return writable


def _added_files(mission: dict, writable: list[str], root: Path) -> list[str]:
    """Concrete files the plan names that the observed repository lacks.

    A writable entry names a file when its last part has a suffix; a bare
    prefix names a directory, never an added file. A file the goal, outcome,
    included scope or criteria name counts when a writable path covers it.
    """
    named = [path for path in writable if not path.endswith("/") and posixpath.splitext(path)[1]]
    for field in ("goal", "outcome", "included_scope", "success_criteria"):
        value = mission.get(field)
        for text in value if isinstance(value, list) else [value]:
            if isinstance(text, str) and not harness_clause(text):
                named.extend(match.group(1) for match in _FILE_TOKEN.finditer(text))
    return [path for path in dict.fromkeys(named)
            if posixpath.normpath(path) == path and not path.startswith(("/", "../"))
            and not any(char in path for char in "*?[") and _writable(writable, path)
            and not (root / path).exists()]


def _native_evidence_declarations(mission: dict) -> list[str]:
    """Use existing scope/criterion declarations, never generic test promises."""
    lines = []
    for field in ("goal", "outcome", "included_scope", "success_criteria"):
        value = mission.get(field)
        for text in value if isinstance(value, list) else [value]:
            if isinstance(text, str):
                lines.extend(text.splitlines())
    return lines


def _native_evidence_checks(text: str) -> set[str]:
    proofs = re.findall(r"\btools/postgres_[A-Za-z0-9_]+\.py\b", text)
    tests = re.findall(r"(?<![\w/])(?:tests[./])?(test_[A-Za-z0-9_]+)\b", text)
    return set(proofs + tests)


def _native_evidence_facts(root: Path) -> tuple[dict, set[str]]:
    """Read the observed declarations without importing candidate Python."""
    import ast
    declared = {}
    mapping = root / ARCHITECTURE_MAP
    if mapping.exists():
        for row in json.loads(mapping.read_text(encoding="utf-8"))["modules"]:
            declared.setdefault(row["path"], set()).update(row.get("focused_test_modules") or [])
    registry = root / SUPPORT_REGISTRY
    if registry.exists():
        for node in ast.parse(registry.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id in ("SUPPORT_CHECKS", "SAFETY_CHECKS")
                    for target in node.targets):
                for path, checks in ast.literal_eval(node.value).items():
                    declared.setdefault(path, set()).update(checks)
    manifest = root / GATE_MANIFEST
    registered = (json.loads(manifest.read_text(encoding="utf-8")).get("disposable_command_proofs", [])
                  if manifest.exists() else [])
    return declared, set(registered)


def _planned_native_check(check: str, root: Path, added: set[str], lines: list[str],
                          writable: list[str], registered: set[str]) -> bool:
    if check.startswith("tools/postgres_"):
        registration = check in registered or (
            _writable(writable, GATE_MANIFEST) and any(
                check in _native_evidence_checks(line) and GATE_MANIFEST in line
                and "disposable_command_proofs" in line
                and re.search(r"\b(register|append|add|declare)\b", line, re.I) for line in lines))
        return registration and ((root / check).is_file() or check in added)
    module = check.removeprefix("tests.").split(".")[0]
    # The contract's own source contains the import marker it searches for;
    # that accounting check is never native behavioral evidence.
    if module == "test_native_evidence" or not re.fullmatch(r"test_\w+", module):
        return False
    path = f"tests/{module}.py"
    if (root / path).is_file():
        return "tests.native_case import" in (root / path).read_text(encoding="utf-8")
    return path in added and any(
        module in _native_evidence_checks(line) and "tests.native_case" in line
        and re.search(r"\bimport(?:s|ing)?\b", line) for line in lines)


def _storage_native_evidence(payload: dict | MissionContract, repo_root: str) -> dict:
    """Predict the native evidence a new storage module will need at landing."""
    mission = _contract(payload)
    writable, root = list(mission.writable_paths), Path(repo_root)
    added = set(_added_files(mission.to_payload(), writable, root))
    modules = sorted(path for path in added
                     if path.startswith("agentos/storage/") and path.endswith(".py"))
    evidence = {"modules": modules, "missing": {}}
    if not modules:
        return _check("storage_native_evidence", "not_applicable", evidence,
                      severity="none", priority=71)
    lines = _native_evidence_declarations(mission.to_payload())
    try:
        declared, registered = _native_evidence_facts(root)
        for path in modules:
            checks = set(declared.get(path, ()))
            for line in lines:
                if path not in _FILE_TOKEN.findall(line):
                    continue
                architecture = ARCHITECTURE_MAP in line and "focused_test_modules" in line
                support = SUPPORT_REGISTRY in line and any(
                    name in line for name in ("SUPPORT_CHECKS", "SAFETY_CHECKS"))
                if (architecture or support) and _writable(
                        writable, ARCHITECTURE_MAP if architecture else SUPPORT_REGISTRY):
                    checks.update(_native_evidence_checks(line))
            missing = []
            if not any(_planned_native_check(check, root, added, lines, writable, registered)
                       for check in checks):
                missing.append("native-evidence declaration")
            if not _writable(writable, ARCHITECTURE_MAP):
                missing.append(f"writable {ARCHITECTURE_MAP}")
            if not any(_command_exercises(command, "tests.test_native_evidence")
                       for command in mission.verification_commands):
                missing.append("verification tests.test_native_evidence")
            if missing:
                evidence["missing"][path] = missing
    except (OSError, ValueError, TypeError, KeyError, SyntaxError) as exc:
        return _unobservable("storage_native_evidence", "native-evidence registries", exc,
                             evidence, priority=71)
    blocked = bool(evidence["missing"])
    return _check("storage_native_evidence", "blocked" if blocked else "passed", evidence,
                  severity="blocking" if blocked else "none", priority=71,
                  remedy=(f"For {', '.join(evidence['missing'])}, declare an associated registered "
                          "tools/postgres_* proof or a unittest module importing tests.native_case "
                          f"in {SUPPORT_REGISTRY} SUPPORT_CHECKS/SAFETY_CHECKS or {ARCHITECTURE_MAP} "
                          "focused_test_modules; explicitly plan imports and proof registration for "
                          f"future evidence files. Allow {ARCHITECTURE_MAP} in writable_paths and run "
                          "python3 -m unittest tests.test_native_evidence in verification_commands."
                          if blocked else None))


def citation_registry_clause(source: str, module: str) -> str:
    return (f"{CITATION_REGISTRY_CLAUSE}`{source}` resolving; update only citations of tests this "
            f"change renames or removes, and tests.{module} passes on the candidate.")


def _declare_citing_registries(mission: dict, writable: list[str], repo_root: str,
                               repairs: list[dict]) -> None:
    """Grant each registry citing a test the plan may rename or remove.

    No candidate exists yet, so a registry citing any test in a writable test
    file counts. The generated-document closure that runs next adds its
    rendered document and regeneration instruction.
    """
    from .test_impact import TEST_CITATION_REPAIR, planning_citation_registries
    try:
        registries = planning_citation_registries(Path(repo_root), writable)
    except (OSError, ValueError, SyntaxError):
        return  # Do not guess access; the registry's own check fails at the gate.
    for registry in sorted(registries, key=lambda item: item.source_path):
        source = registry.source_path
        added = [] if _writable(writable, source) else [source]
        if any(conflict.get("path") == source for conflict in
               planning_consistency.scope_conflicts(mission, [*writable, source])):
            continue
        clause = citation_registry_clause(source, registry.test_module)
        included = list(mission.get("included_scope") or [])
        if not added and clause in included:
            continue
        writable.extend(added)
        if clause not in included:
            mission["included_scope"] = included + [clause]
        repairs.append({"check": TEST_CITATION_REPAIR,
                        **({"added_writable_path": source} if added else {}),
                        "registry": source, "cited_test_files": sorted(registries[registry])})


def _declare_generated_documents(mission: dict, writable: list[str], repo_root: str,
                                 repairs: list[dict]) -> None:
    """Grant the document repair required by the rendered-content contract."""
    from .test_impact import generated_document_dependencies
    added = _added_files(mission, writable, Path(repo_root))
    for dependency in generated_document_dependencies(writable, added):
        if not (Path(repo_root) / dependency.source_paths[0]).is_file():
            continue  # A foreign repository does not carry this renderer.
        document = dependency.document_path
        added = [] if _writable(writable, document) else [document]
        if any(conflict.get("path") == document for conflict in
               planning_consistency.scope_conflicts(mission, [*writable, document])):
            continue
        clause = (f"{GENERATED_DOCUMENT_CLAUSE}`{document}` in sync with its sources; "
                  f"{dependency.regeneration_instruction} when its rendered content changes.")
        included = list(mission.get("included_scope") or [])
        if not added and clause in included:
            continue
        writable.extend(added)
        if clause not in included:
            mission["included_scope"] = included + [clause]
        repairs.append({"check": "generated_document_dependency",
                        **({"added_writable_path": document} if added else {}),
                        "generated_document": document,
                        "regeneration_instruction": dependency.regeneration_instruction})


def _declare_added_file_support(mission: dict, writable: list[str], repo_root: str,
                                repairs: list[dict]) -> None:
    """Ask for the SUPPORT_CHECKS entry each added file needs at the merge gate.

    The merge gate refuses a file no focused check covers
    (focused_proof_missing), and a correction turn cannot widen writable
    paths. The gate's own per-path calculation runs on the observed
    repository; agentos/ modules keep their architecture declaration, and
    an unreadable fact leaves the plan as written.
    """
    from .test_impact import added_file_obligations
    root = Path(repo_root)
    try:
        uncovered = added_file_obligations(root, _added_files(mission, writable, root))["support_declarations"]
    except (OSError, ValueError, SyntaxError, TypeError, KeyError):
        return
    if not uncovered:
        return
    added = [] if _writable(writable, SUPPORT_REGISTRY) else [SUPPORT_REGISTRY]
    if added and any(conflict.get("path") == SUPPORT_REGISTRY
                     for conflict in planning_consistency.scope_conflicts(mission, [*writable, *added])):
        return  # The plan forbids editing the registry; its owner decides.
    included = list(mission.get("included_scope") or [])
    clauses = [clause for clause in map(support_declaration_clause, uncovered) if clause not in included]
    if not added and not clauses:
        return
    writable.extend(added)
    mission["included_scope"] = included + clauses
    repairs.append({"check": "added_file_support",
                    **({"added_writable_path": SUPPORT_REGISTRY} if added else {}),
                    "support_declarations": uncovered})


_TEST_NAME = re.compile(r"\b(test_[A-Za-z0-9_]+)\b")


def _adapter_references(text: str, adapters: dict) -> set[str]:
    """Adapter paths one scope line names: its file, dotted module, an adapter
    class, or "<module> adapter" ("the Hermes adapter")."""
    found = set()
    for dotted, (entry, classes) in adapters.items():
        exact = "|".join(map(re.escape, sorted({entry["path"], dotted, *classes})))
        stem = re.escape(dotted.rsplit(".", 1)[-1])
        if (re.search(rf"(?<![\w./-])(?:{exact})(?![\w/-])", text)
                or re.search(rf"\b{stem} adapter\b", text, re.IGNORECASE)):
            found.add(entry["path"])
    return found


def _declare_adapter_consumers(mission: dict, writable: list[str], repo_root: str,
                               repairs: list[dict], registering=()) -> None:
    """Ask for the architecture declaration a checked adapter consumer needs.

    The architecture contract refuses a canonical test module that imports an
    adapter class its row does not declare; a correction turn cannot widen
    writable paths to fix it (E02: tests/test_linux_launch.py and Hermes).
    Readiness applies the contract's own decision to the writable test
    modules: imports that exist, and relationships a scope line describes by
    naming a writable test module and an adapter before the import exists.
    Modules this plan registers count as canonical. Sources are read with
    ast, never executed; an unreadable fact leaves the plan as written.
    """
    from .test_impact import checked_adapters, undeclared_adapter_consumers
    root = Path(repo_root)
    try:
        module_map = json.loads((root / ARCHITECTURE_MAP).read_text(encoding="utf-8"))
        manifest = json.loads((root / GATE_MANIFEST).read_text(encoding="utf-8"))
        lanes = [*manifest["canonical_lanes"], list(registering)]
        scoped = sorted({name for lane in lanes for name in lane
                         if _writable(writable, f"tests/{name}.py")})
        if not scoped:
            return
        adapters = checked_adapters(root, module_map)
        intended: dict[str, set[str]] = {}
        for field in ("goal", "outcome", "included_scope", "success_criteria"):
            value = mission.get(field)
            for text in value if isinstance(value, list) else [value]:
                if not isinstance(text, str) or harness_clause(text):
                    continue
                tests = set(_TEST_NAME.findall(text)) & set(scoped)
                for path in _adapter_references(text, adapters) if tests else ():
                    intended.setdefault(path, set()).update(tests)
        # An adapter import names its module and class; a test without both is
        # not parsed (a tests/ prefix covers every canonical module).
        importing = [name for name in scoped if (source := root / "tests" / f"{name}.py").is_file()
                     and (text := source.read_text(encoding="utf-8", errors="replace"))
                     and any(dotted in text and any(adapter in text for adapter in classes)
                             for dotted, (_, classes) in adapters.items())]
        missing = undeclared_adapter_consumers(
            root, {"canonical_lanes": lanes}, module_map, intended=intended, tests=importing)
    except (OSError, ValueError, SyntaxError, TypeError, KeyError, AttributeError):
        return
    if not missing:
        return
    added = [] if _writable(writable, ARCHITECTURE_MAP) else [ARCHITECTURE_MAP]
    if any(conflict.get("path") == ARCHITECTURE_MAP
           for conflict in planning_consistency.scope_conflicts(mission, [*writable, *added])):
        return  # The plan forbids editing the architecture map; its owner decides.
    included = list(mission.get("included_scope") or [])
    clauses = [clause for path, tests in missing.items() for test in tests
               if (clause := consumer_declaration_clause(path, test)) not in included]
    if not added and not clauses:
        return
    writable.extend(added)
    mission["included_scope"] = included + clauses
    # Recorded under the support repair's check: both ask for the focused
    # coverage declaration a gate requires.
    repairs.append({"check": "added_file_support",
                    **({"added_writable_path": ARCHITECTURE_MAP} if added else {}),
                    "consumer_declarations": missing})


def _close_planning_requirements(
    payload: dict, *, graph=None, observation_root: str | None = None,
    mechanics: bool = False, retained=None,
) -> tuple[dict, list[dict]]:
    """Close deterministic readiness requirements on a model-authored plan.

    These fields are harness facts, not product judgment: historical envelope
    floors, structure-ratchet writable coverage, simulator-proof provenance,
    and release-lane registration.  Applying them before routing and digesting
    the Mission prevents Oracle wording variance from manufacturing a
    ``SPEC_READY`` card that the same service immediately refuses.
    """
    mission = deepcopy(payload)
    snapshot = mission_contract(mission)
    repository = dict(snapshot.repository.values)
    repo_root = snapshot.repository.root
    observed_root = str(observation_root or repo_root)
    if not repo_root:
        return mission, []
    repairs: list[dict] = []
    # The selectors read the release lanes; a tree without its gate manifest
    # has none, and its mechanics stay as the plan wrote them.
    mechanics = mechanics and (Path(observed_root) / GATE_MANIFEST).is_file()
    if mechanics:
        _canonical_host_proofs(mission, repairs)
        _place_mac_pinned_proof(mission, observed_root, repairs)
        snapshot = mission_contract(mission)
    writable = list(dict.fromkeys(
        path for path in snapshot.writable_paths if path))
    writable = _rewrite_directory_globs(mission, writable, repairs)
    retained_plan = None if retained is None else _retained_plan(mission, retained)
    if retained_plan is not None:
        # The retained files are in the executor's diff, so every closure
        # below reads them; the limits are sized for them last.
        writable = _retained_paths(writable, retained_plan)
        mission["writable_paths"] = writable

    observed = {**mission, "repository": {
        **repository, "root": observed_root}}
    baseline = _baseline_toll(observed, observed_root)
    add_baseline = baseline["severity"] == "blocking" and SLOPCHECK_BASELINES not in writable
    # The ratchet's requirement holds even when the plan's own text excludes
    # the file (planning_consistency.HARNESS_REQUIRED_PATHS).
    overrode = excluded_harness_clauses(mission, [SLOPCHECK_BASELINES]) if add_baseline else []
    if add_baseline or (baseline["status"] == "passed"
            and not _writable(writable, SLOPCHECK_BASELINES) and any(
            path.startswith("tests/") and path.endswith(".py") for path in writable)):
        if add_baseline:
            writable.append(SLOPCHECK_BASELINES)
        # The clause must be confirmable from the diff and the harness's
        # verification result even when nothing moved: the doctor mission of
        # 2026-09-16 failed review on "re-record only the measures moved"
        # because no baseline changed and no ratchet result was in evidence.
        clause = (
            f"{RATCHET_CLAUSE}, and "
            f"{SLOPCHECK_BASELINES} changes only for a structure-ratchet "
            "measure this change moves, never an unrelated baseline "
            "(no change to it when nothing moves)."
        ) if add_baseline else f"{RATCHET_CLAUSE}."
        _bind_requirement(mission, clause)
        commands = [list(command) for command in snapshot.verification_commands]
        added = []
        if not any(_command_exercises(command, RATCHET_LANE) for command in commands):
            added = [["python3", "-m", "unittest", RATCHET_LANE]]
            if mechanics:
                _append_commands(mission, added)
            else:
                mission["verification_commands"] = commands + added
        repairs.append({"check": "slopcheck_baseline",
                        **({"added_writable_path": SLOPCHECK_BASELINES} if add_baseline else {}),
                        **({"overrode_exclusions": overrode} if overrode else {}),
                        **({"added_verification_commands": added} if added else {})})

    try:
        manifest = json.loads(
            (Path(observed_root) / PROOF_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    if isinstance(manifest, dict):
        pinned = sorted({
            str(source) for source in manifest.get("source_files") or []
            if any(_covers(path, str(source)) for path in writable)
        })
        if pinned:
            recaptures = [
                f"docs/design/ios-proof/current/{capture.get('file')}"
                for capture in manifest.get("captures") or []
                if any(str(source) in pinned for source in capture.get("source_files") or [])]
            # Removing a capture path only narrows executor authority.
            removed = [path for path in writable if path in recaptures]
            writable[:] = [path for path in writable if path not in recaptures]
            added = [] if PROOF_MANIFEST in writable else [PROOF_MANIFEST]
            writable.extend(added)
            # Scope instructions, not success criteria: a reviewer cannot
            # observe that a command was run, and the review of the iPad
            # Canvas Build blocked on exactly that (2026-11-09). The digest
            # check command the closure adds below proves the result.
            included = list(mission.get("included_scope") or [])
            for clause in (DIGEST_ADVANCE_CLAUSE, *((NATIVE_RECAPTURE_CLAUSE,) if recaptures else ())):
                if clause not in included:
                    included.append(clause)
            mission["included_scope"] = included
            if recaptures:
                _bind_host_proof(mission, list(NATIVE_PROOF_HOST_CHECK))
            repairs.append({"check": "ios_proof_pins", "added_writable_paths": added,
                            "removed_writable_paths": removed, "operator_recaptures": recaptures,
                            "pinned_sources": pinned})

    from .verification_preflight import (
        AGENT_API_DOC, PROOF_SOURCE_DIGEST_CHECK, _check_agent_api_doc_scope, _check_proof_source_digest)
    if (_check_agent_api_doc_scope(mission, writable, observed_root) and not any(
            conflict.get("path") == AGENT_API_DOC
            for conflict in planning_consistency.scope_conflicts(mission, [*writable, AGENT_API_DOC]))):
        # The remedy is fixed, and a correction turn cannot apply it: it may
        # not change writable_paths (2026-11-08 to 11-10: five plans blocked).
        writable.append(AGENT_API_DOC)
        _bind_requirement(mission, AGENT_API_DOC_CLAUSE)
        added = [["python3", "-m", "unittest", "tests.test_docs_consistency"]]
        commands = [list(command) for command in mission_contract(mission).verification_commands]
        if any(_command_exercises(command, "tests.test_docs_consistency") for command in commands):
            added = []
        elif mechanics:
            _append_commands(mission, added)
        else:
            mission["verification_commands"] = commands + added
        repairs.append({"check": "agent_api_doc_scope", "added_writable_path": AGENT_API_DOC,
                        **({"added_verification_commands": added} if added else {})})
    _declare_citing_registries(mission, writable, observed_root, repairs)
    _declare_generated_documents(mission, writable, observed_root, repairs)
    if (Path(observed_root) / SUPPORT_REGISTRY).is_file():
        # Quiet where the registry is absent (foreign repository).
        _declare_added_file_support(mission, writable, observed_root, repairs)
    commands =[list(command) for command in mission_contract(mission).verification_commands]
    if _check_proof_source_digest(writable, commands, observed_root):
        # Closure itself makes the manifest writable above; the digest check
        # that preflight then demands is as fixed as the path.
        added = [PROOF_SOURCE_DIGEST_CHECK.split()]
        if mechanics:
            _append_commands(mission, added)
        else:
            mission["verification_commands"] = commands + added
        repairs.append({"check": "proof_source_digest", "added_verification_commands": added})

    if (POLICY_REGISTRY in writable and RESPONSE_SHAPE_FIXTURE not in writable
            and (Path(observed_root) / RESPONSE_SHAPE_FIXTURE).is_file()):
        writable.append(RESPONSE_SHAPE_FIXTURE)
        _bind_requirement(mission, (
            f"{RESPONSE_SHAPE_FIXTURE} is regenerated with python3 tests/test_response_shape_parity.py "
            "--regenerate-fixture when the policy registry changes, and is unchanged otherwise."))
        commands = [list(command) for command in mission_contract(mission).verification_commands]
        added = [] if any(_command_exercises(command, RESPONSE_SHAPE_LANE) for command in commands) \
            else [["python3", "-m", "unittest", RESPONSE_SHAPE_LANE]]
        if added and mechanics:
            _append_commands(mission, added)
        elif added:
            mission["verification_commands"] = commands + added
        repairs.append({"check": "policy_registry_fixture", "added_writable_path": RESPONSE_SHAPE_FIXTURE,
                        **({"added_verification_commands": added} if added else {})})

    if (any(_writes_corpus_markdown(path) for path in writable)
            and (Path(observed_root) / "tests/test_corpus.py").is_file()):
        commands = [list(command) for command in mission_contract(mission).verification_commands]
        lane = ["python3", "-m", "unittest", CORPUS_LANE]
        hosted = any(_command_exercises(row.get("command") or [], CORPUS_LANE)
                     for row in mission.get("criterion_obligations") or []
                     if isinstance(row, dict) and row.get("stage") == "pre_landing")
        if hosted or any(_command_exercises(command, CORPUS_LANE) for command in commands):
            pass
        elif CORPUS_LANE.rsplit(".", 1)[-1] in mac_only_modules():
            # A Linux check cell cannot run a Mac-pinned module; the merge
            # gate's Mac run proves the host proof instead.
            _bind_host_proof(mission, lane)
            repairs.append({"check": "corpus_retrieval", "host_proof_modules": [CORPUS_LANE]})
        else:
            # Hermetic classification below moves it to a host proof when the
            # sandbox cannot run it.
            if mechanics:
                _append_commands(mission, [lane])
            else:
                mission["verification_commands"] = commands + [lane]
            repairs.append({"check": "corpus_retrieval", "added_verification_commands": [lane]})

    mission["writable_paths"] = writable
    lanes = _test_lanes(
        {**mission, "repository": {**repository, "root": observed_root}},
        observed_root)
    modules = list(lanes["evidence"].get("unregistered") or [])
    if modules:
        added = [] if _writable(writable, GATE_MANIFEST) else [GATE_MANIFEST]
        clause = f"{LANE_REGISTRATION_CLAUSE}{', '.join(modules)}."
        conflicts = planning_consistency.scope_conflicts(mission, [*writable, *added])
        if not any(conflict.get("path") == GATE_MANIFEST for conflict in conflicts) and (
                added or any(clause not in (mission.get(field) or [])
                             for field in ("included_scope", "success_criteria"))):
            writable.extend(added)
            _bind_requirement(mission, clause)
            repairs.append({"check": "test_lane_registration",
                            **({"added_writable_path": GATE_MANIFEST} if added else {}),
                            "modules": modules})
    if (Path(observed_root) / ARCHITECTURE_MAP).is_file() and (Path(observed_root) / GATE_MANIFEST).is_file():
        _declare_adapter_consumers(mission, writable, observed_root, repairs, modules)
    mission["writable_paths"] = writable

    if any(path.startswith("agentos/") and path.endswith(".py") for path in writable):
        commands = [list(command) for command in
                    mission_contract(mission).verification_commands]
        if not any(_command_exercises(command, MISSION_CENSUS) for command in commands):
            added = [["python3", "-m", "unittest", MISSION_CENSUS]]
            if mechanics:
                _append_commands(mission, added)
            else:
                mission["verification_commands"] = commands + added
            repairs.append({"check": "mission_census",
                            "added_verification_commands": added})

    if (any(re.fullmatch(r"tests/test_[^/]*\.py", path) for path in writable)
            and (Path(observed_root) / "tests/test_test_liveness.py").is_file()):
        commands = [list(command) for command in
                    mission_contract(mission).verification_commands]
        if not any(_command_exercises(command, LIVENESS_LANE) for command in commands):
            added = [["python3", "-m", "unittest", LIVENESS_LANE]]
            if mechanics:
                _append_commands(mission, added)
            else:
                mission["verification_commands"] = commands + added
            repairs.append({"check": "elapsed_poll_inventory",
                            "added_verification_commands": added})

    if (any(_covers(path, "agentos/policy.py") for path in writable)
            and (Path(observed_root) / "tests/test_settings_page.py").is_file()):
        commands = [list(command) for command in
                    mission_contract(mission).verification_commands]
        if not any(_command_exercises(command, "tests.test_settings_page") for command in commands):
            added = [["python3", "-m", "unittest", "tests.test_settings_page"]]
            if mechanics:
                _append_commands(mission, added)
            else:
                mission["verification_commands"] = commands + added
            repairs.append({"check": "settings_page",
                            "added_verification_commands": added})

    if mechanics:
        _bind_writable_gate_only_proofs(mission, observed_root, repairs)
    # These lanes are mechanically known to be invalid inside contained
    # verification. When at least one focused hermetic command remains, defer
    # only the hazardous commands to the unconditional exact-main deploy gate
    # instead of returning a SPEC_READY-shaped plan the service must reject.
    observed_mission = {**mission, "repository": {
        **repository, "root": observed_root}}
    canonical = _canonical_findings(observed_mission)
    browser_indexes = sorted({
        int(finding["command_index"])
        for finding in canonical
        if finding.get("code") == "browser_environment"
        and isinstance(finding.get("command_index"), int)
    })
    snapshot = mission_contract(mission)
    commands = [list(command) for command in snapshot.verification_commands]
    browser_commands = [commands[index] for index in browser_indexes
                        if index < len(commands)]
    if browser_commands and len(browser_indexes) < len(commands):
        mission["verification_commands"] = [
            command for index, command in enumerate(commands)
            if index not in browser_indexes
        ]
        clause = (
            "Ship the browser proof runner as a deliverable; the supervising "
            "operator runs it outside sandboxed verification after delivery.")
        values = list(mission.get("included_scope") or [])
        if clause not in values:
            mission["included_scope"] = values + [clause]
        for command in browser_commands:
            # Retain the exact requirement. Unsupported host argv stays
            # blocked until the planner supplies an approved browser probe
            # or registered disposable proof; deferral is not a waiver.
            _bind_host_proof(mission, command)
        repairs.append({
            "check": "browser_proof_externalized",
            "external_proof_commands": browser_commands,
        })
        observed_mission = {**mission, "repository": {
            **repository, "root": observed_root}}
        canonical = _canonical_findings(observed_mission)

    deferred_codes = {
        "supervisor_spawning_module", "candidate_mutating_module",
        "non_hermetic_module", "native_module",
    }
    deferred_indexes = sorted({
        int(finding["command_index"])
        for finding in canonical
        if finding.get("code") in deferred_codes
        and isinstance(finding.get("command_index"), int)
    })
    snapshot = mission_contract(mission)
    commands = [list(command) for command in snapshot.verification_commands]
    remaining = [command for index, command in enumerate(commands)
                 if index not in deferred_indexes]
    if deferred_indexes and remaining:
        removed = [commands[index] for index in deferred_indexes
                   if index < len(commands)]
        moved_from = []
        if mechanics:
            # Coverage rows leave with their commands, so none shifts onto another.
            moved_from = _drop_commands(mission, deferred_indexes)
        else:
            mission["verification_commands"] = remaining
        modules = sorted({
            str(module)
            for finding in canonical
            if finding.get("code") in deferred_codes
            for module in finding.get("modules") or []
        })
        for command in removed:
            _bind_host_proof(mission, command)
        staged = []
        if moved_from:
            # A criterion only the deferred command proved moves with it.
            from .planning_consistency import _stage_on_host
            for command, criteria in moved_from:
                for criterion in criteria:
                    if criterion not in staged:
                        _stage_on_host(mission, criterion, command)
                        staged.append(criterion)
        repairs.append({
            "check": "hermetic_verification",
            "deferred_to_deploy_gate": removed,
            **({"modules": modules} if modules else {}),
            **({"moved_criteria": staged} if staged else {}),
        })

    retired = _retire_deleted_test_commands(mission, mechanics)
    if retired:
        repairs.append({"check": "criteria_test_coverage", "retired_deleted_test_commands": retired})
    coverage = _criteria_test_coverage(mission_contract(mission), observed_root)
    _stage_deferred_criteria(mission, coverage["evidence"])
    for module in coverage["evidence"].get("deferred_to_deploy_gate", []):
        from .proof_stages import host_route
        if host_route(module.removeprefix("tests.")) is None:
            continue
        if not any(_command_exercises(row.get("command") or [], module)
                   for row in mission.get("criterion_obligations") or []
                   if isinstance(row, dict) and row.get("stage") == "pre_landing"
                   and row.get("required", not row.get("advisory", False)) is True):
            _bind_host_proof(mission, ["python3", "-m", "unittest", module])
    if coverage["severity"] == "blocking":
        # The remedy is deterministic, so closure applies it: run every test
        # module the plan itself names (the 2026-09-08 trial on a friend's
        # product delivered
        # eleven promised tests that no lane ever ran).
        added = [["python3", "-m", "unittest", module]
                 for module in coverage["evidence"]["uncovered"]] + [
                     _absence_proof(path) for path in coverage["evidence"].get("unproven_deletions", [])]
        if mechanics:
            _append_commands(mission, added)
        else:
            mission["verification_commands"] = [
                list(command) for command in
                mission_contract(mission).verification_commands] + added
        repairs.append({"check": "criteria_test_coverage",
                        "added_verification_commands": added})
    smoke = _cli_smoke_coverage(mission_contract(mission), observed_root)
    if smoke["severity"] == "blocking":
        uncovered = smoke["evidence"]["uncovered"]
        # A `python3 -m package` entry point gets one deterministic start-up
        # run, so a plan is not held for a planner reply over it (2026-11-03:
        # the autonomy trial's first spec waited 40 minutes on one).
        modules = [entry[len("python3 -m "):] for entry in uncovered
                   if entry.startswith("python3 -m ")]
        if modules:
            started = [["python3", "-m", module, "--help"] for module in modules]
            if mechanics:
                _append_commands(mission, started)
            else:
                mission["verification_commands"] = [
                    list(command) for command in
                    mission_contract(mission).verification_commands] + started
            for module in modules:
                _bind_requirement(mission, f"`python3 -m {module} --help` {CLI_SMOKE_CLAUSE}")
            repairs.append({"check": "cli_smoke_coverage",
                            "added_verification_commands": started})
        # Any other command needs real fixtures the planner must choose, so
        # closure binds the requirement and leaves the verdict blocked until
        # the plan carries the command.
        others = [entry for entry in uncovered if not entry.startswith("python3 -m ")]
        if others:
            entries = ", ".join(f"`{entry}`" for entry in others)
            _bind_requirement(mission, (
                f"{ENTRY_POINT_CLAUSE}{entries}) "
                "once on synthetic input as a contained verification command."))
            repairs.append({"check": "cli_smoke_coverage", "required_entry_points": others})
    if mechanics:
        _fill_mechanics(mission, observed_root, repairs)
    if retained_plan is not None:
        # Last, so the union counts every path the closure added above.
        repairs.extend(_apply_retained(mission, retained_plan))
        writable = list(mission["writable_paths"])

    snapshot = mission_contract(mission)
    limits = dict(snapshot.limits.values)
    current_files = snapshot.limits.max_files or 0
    current_lines = snapshot.limits.max_diff_lines or 0
    required_files = len(writable)
    required_lines = 0
    closed_files = (0 if snapshot.limits.max_files == 0
                    else max(current_files, required_files))
    closed_lines = max(current_lines, required_lines)
    if closed_files != current_files:
        limits["max_files"] = closed_files
    if closed_lines != current_lines:
        limits["max_diff_lines"] = closed_lines
    if closed_files != current_files or closed_lines != current_lines:
        repairs.append({
            "check": "empirical_envelope",
            "declared": {"max_files": current_files,
                         "max_diff_lines": current_lines},
            "closed": {"max_files": closed_files,
                       "max_diff_lines": closed_lines},
        })
    mission["limits"] = limits
    return mission, repairs


def evaluate(
    payload: dict | MissionContract, *, mission_id: str, graph=None,
    preflight_findings: list[dict] | None = None,
    git_runner: Callable | None = None,
    observation_root: str | None = None,
) -> dict:
    """Return the complete structured readiness verdict without mutation.

    Preflight and criteria coverage share this call's hazard inventory.
    The inventory is recomputed when source bytes or the file list change.
    """
    from .verification_preflight import hazard_evaluation_scope
    with hazard_evaluation_scope():
        return _evaluate_readiness(
            payload, mission_id=mission_id, graph=graph,
            preflight_findings=preflight_findings, git_runner=git_runner,
            observation_root=observation_root)


def _evaluate_readiness(
    payload: dict | MissionContract, *, mission_id: str, graph=None,
    preflight_findings: list[dict] | None = None,
    git_runner: Callable | None = None,
    observation_root: str | None = None,
) -> dict:
    """Return the readiness verdict for an evaluation already in scope."""
    mission = _contract(payload)
    repo_root = mission.repository.root
    observed_root = str(observation_root or repo_root)
    observed_payload = mission.to_payload()
    repository = dict(mission.repository.values)
    observed_payload["repository"] = {**repository, "root": observed_root}
    observed_mission = mission_contract(observed_payload)
    canonical = [dict(finding) for finding in (
        _canonical_findings(observed_mission)
        if preflight_findings is None else preflight_findings)]
    baseline = _baseline_toll(observed_mission, observed_root)
    coverage = _criteria_test_coverage(observed_mission, observed_root)
    consistency = _final_consistency(observed_mission, baseline, coverage)
    # Preflight runs the same consistency and proof-stage rules. Each finding
    # is reported once, under planning_consistency, which blocks on it.
    reported = [finding for finding in canonical
                if finding not in consistency["evidence"]["findings"]]
    blocking = [finding for finding in reported
                if finding.get("severity") == "blocking"]
    canonical_check = _check(
        "canonical_preflight", "blocked" if blocking else
        "warning" if reported else "passed", reported,
        severity="blocking" if blocking else "warning" if reported else "none",
        remedy=(str(blocking[0].get("message") or blocking[0].get("code"))
                if blocking else None), priority=10)
    checks = [*_execution_readiness(mission.to_payload()),
        consistency,
        canonical_check,
        _base_freshness(mission, repo_root, git_runner),
        _hermetic_verification(mission, canonical),
        *_mac_pinned_verification(mission),
        _envelope(mission, graph, mission_id, repo_root),
        _goal_bound(mission),
        baseline,
        _ios_pins(observed_mission, observed_root),
        _test_lanes(observed_mission, observed_root),
        _storage_native_evidence(observed_mission, observed_root),
        coverage,
        _cli_smoke_coverage(observed_mission, observed_root),
        _scout_readonly(mission),
        _prose_slop(mission),
        _spec_shape(mission),
    ]
    retained = _retained_candidate_envelope(mission)
    if retained is not None:
        checks.append(retained)
    commit_reference = _delivered_commit_reference(mission)
    if commit_reference["severity"] != "none":
        checks.append(commit_reference)
    lint = _spec_lint(mission)
    if lint["severity"] != "none":
        checks.append(lint)
    git_history = _git_history_reference(mission)
    if git_history["severity"] != "none":
        checks.append(git_history)
    unconfirmable = _unconfirmable_criteria(mission, observed_root)
    if unconfirmable["severity"] != "none":
        checks.append(unconfirmable)
    parked = _brand_design_parked(mission)
    if parked["severity"] != "none":
        checks.append(parked)
    oversized = _oversized(mission)
    if oversized["severity"] != "none":
        checks.append(oversized)
    coverage_of_requirements = _requirements_coverage(mission)
    if coverage_of_requirements["severity"] != "none":
        checks.append(coverage_of_requirements)
    defects = sorted(
        (check for check in checks if check["severity"] == "blocking"),
        key=lambda check: (check["priority"], check["id"]),
    )
    selected = defects[0] if defects else None
    corrective = None
    if selected is not None:
        files = {
            "base_freshness": "mission.repository.base_commit",
            "hermetic_verification": "mission.verification_commands",
            "mac_pinned_verification": "mission.verification_commands",
            "empirical_envelope": "mission.limits",
            RETAINED_CHECK: "mission.limits",
            "goal_bound": "mission.limits",
            "slopcheck_baseline": SLOPCHECK_BASELINES,
            "ios_proof_pins": PROOF_MANIFEST,
            "test_lane_registration": GATE_MANIFEST,
            "storage_native_evidence": "mission specification",
            "criteria_test_coverage": "mission.verification_commands",
            "cli_smoke_coverage": "mission.verification_commands",
            "scout_readonly": "mission.containment_profile",
            "planning_consistency": "mission specification",
            "git_history_reference": "mission.verification_commands",
            "unconfirmable_criteria": "mission.success_criteria",
            "spec_lint": "mission.success_criteria",
            "requirements_coverage": "mission.covers",
        }
        if selected["id"] == "canonical_preflight":
            first = selected["evidence"][0] if selected["evidence"] else {}
            file_name = (first.get("writable_path") or first.get("path")
                         or "mission specification")
        else:
            file_name = files.get(selected["id"], "mission execution settings")
        remedy = str(selected.get("remedy") or "correct the blocking check").rstrip(".")
        corrective = f"Fix {file_name}: {remedy}. Keep everything else unchanged."
    return {
        "status": "ready" if not defects else "blocked",
        "ready": not defects,
        "checks": checks,
        "blocking_count": len(defects),
        "selected_correction": selected["id"] if selected else None,
        "corrective_reply": corrective,
        "approval_authority": "MissionService.approve canonical preflight",
        "advance_after_approval": not defects,
    }


__all__ = ["board_projection", "close_planning_requirements", "evaluate"]
