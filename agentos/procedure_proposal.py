"""Turn a completed Build into a reviewable procedure proposal (roadmap E14, first slice).

``propose`` reads one Build's evidence pack and writes an editable procedure:
the steps (goal, scope, criteria), the checks (its verification commands),
the authority it needed (engine, network, writable paths, limits, and
whether it touched guarded paths), the failure paths its runs actually hit,
and its lineage (mission id and digest, run ids, base and head commits).
A proposal is ``proposed``: a successful run alone is not an approved
reusable rule. ``check`` compares a proposal with a target repository and
rejects it when a dependency is missing (a check's program, or a test module
it names) or a permission differs (a writable path's parent is absent, or the
target would need network the procedure was not approved for). ``review``
lists every place a proposal disagrees with its Build's evidence pack: the
lineage, changed files outside the writable paths, checks the Build's
verification never ran, and failure paths no run event recorded. ``replay``
runs the checks in a disposable clone of the target's HEAD and returns an
evaluation bound to the procedure digest and that HEAD. ``approve`` records
the owner's approval with the proposal's own digest and a passing evaluation
for that digest.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

from .ids import content_digest

SCHEMA = "agentos.procedure.v1"
EVALUATION_SCHEMA = "agentos.procedure_evaluation.v1"
FAILURE_WORDS = ("failed", "blocked", "refused", "rejected", "timed_out")


def _failures(runs: list) -> list[dict]:
    return [{"run": run.get("id"), "event": event["payload"].get("kind"),
             "detail": json.dumps({key: value for key, value in event["payload"].items()
                                   if key not in ("kind", "at")}, sort_keys=True, default=str)[:200]}
            for run in runs for event in run.get("events") or []
            if any(word in str(event["payload"].get("kind") or "") for word in FAILURE_WORDS)]


def _body_digest(procedure: dict) -> str:
    return content_digest({key: value for key, value in procedure.items()
                           if key not in ("status", "digest", "approval", "evaluation")})


def propose(pack: dict) -> dict:
    from .mission_contract import mission_contract
    mission = pack.get("mission") or {}
    contract = mission_contract(dict(mission.get("payload") or {}))
    runs = pack.get("runs") or []
    manifest = next((run.get("changed_file_manifest") for run in runs if run.get("changed_file_manifest")), None) or {}
    from .impact_map import _risk
    procedure = {
        "schema": SCHEMA, "status": "proposed",
        "lineage": {"mission_id": mission.get("id"), "mission_digest": mission.get("digest"),
                    "runs": [run.get("id") for run in runs], "base_commit": manifest.get("base_commit"),
                    "head_commit": manifest.get("head_commit"), "final_state": mission.get("state")},
        "steps": {"goal": contract.goal, "included_scope": list(contract.included_scope),
                  "success_criteria": list(contract.success_criteria)},
        "checks": [list(map(str, command)) for command in contract.verification_commands],
        "authority": {"engine": contract.engine, "network": bool(contract.network),
                      "writable_paths": list(contract.writable_paths),
                      "limits": dict(contract.limits.values),
                      "guarded_paths": sorted({path for path in contract.writable_paths if _risk(path)})},
        "failure_paths": _failures(runs),
    }
    procedure["digest"] = _body_digest(procedure)
    return procedure


def _covers(writable: str, path: str) -> bool:
    writable = writable.rstrip("/")
    return path == writable or path.startswith(writable + "/")


def review(procedure: dict, pack: dict) -> dict:
    """Every place the proposal disagrees with its Build's result or trace."""
    from .mission_contract import mission_contract
    mission = pack.get("mission") or {}
    contract = mission_contract(dict(mission.get("payload") or {}))
    runs = pack.get("runs") or []
    manifests = [run["changed_file_manifest"] for run in runs if run.get("changed_file_manifest")]
    findings = []
    if _body_digest(procedure) != procedure["digest"]:
        findings.append("the procedure was edited after its digest")
    lineage = procedure["lineage"]
    for field, observed in (("mission_id", mission.get("id")), ("mission_digest", mission.get("digest")),
                            ("head_commit", manifests[0].get("head_commit") if manifests else None)):
        if lineage[field] != observed:
            findings.append(f"lineage {field} {lineage[field]!r} differs from the Build's {observed!r}")
    changed = sorted({str(entry[key]) for manifest in manifests
                      for entry in (manifest.get("manifest") or {}).get("entries") or []
                      for key in ("old_path", "new_path") if entry.get(key)})
    findings += [f"changed file outside the Mission's writable paths: {path}" for path in changed
                 if not any(_covers(writable, path) for writable in contract.writable_paths)]
    ran = {tuple(map(str, node["payload"]["argv"])) for run in runs for node in run.get("evidence") or []
           if node["payload"].get("argv")}
    declared = {tuple(map(str, command)) for command in contract.verification_commands}
    checks = [tuple(map(str, command)) for command in procedure["checks"]]
    findings += [f"check never run by the Build's verification: {' '.join(command)}"
                 for command in checks if command not in ran]
    findings += [f"check is not one of the Mission's verification commands: {' '.join(command)}"
                 for command in checks if command not in declared]
    findings += [f"Mission verification command missing from the checks: {' '.join(command)}"
                 for command in sorted(declared) if command not in checks]
    trace = _failures(runs)
    findings += [f"failure path has no matching run event: {path['run']} {path['event']}"
                 for path in procedure["failure_paths"] if path not in trace]
    findings += [f"run event missing from the failure paths: {event['run']} {event['event']}"
                 for event in trace if event not in procedure["failure_paths"]]
    return {"consistent": not findings, "findings": findings, "procedure_digest": procedure["digest"]}


def _test_module(word: str) -> str | None:
    match = re.fullmatch(r"tests\.(test_\w+)(?:\.\w+)*", word)
    return f"tests/{match.group(1)}.py" if match else None


def _fit(procedure: dict, root: Path, *, which, network_allowed: bool) -> list[str]:
    reasons = []
    for command in procedure.get("checks") or []:
        if command and not which(command[0]):
            reasons.append(f"missing program: {command[0]}")
        for word in command:
            module = _test_module(str(word))
            if module and not (root / module).exists():
                reasons.append(f"missing test module: {module}")
    for path in procedure["authority"]["writable_paths"]:
        parent = (root / path).parent if "." in Path(path).name else root / path
        if not parent.exists():
            reasons.append(f"writable path has no home here: {path}")
    if procedure["authority"].get("network") and not network_allowed:
        reasons.append("the procedure needs network; this target was not granted it")
    return reasons


def _passes(evaluation, digest) -> bool:
    return (isinstance(evaluation, dict) and evaluation.get("schema") == EVALUATION_SCHEMA
            and evaluation.get("passed") is True and bool(digest) and evaluation.get("procedure_digest") == digest)


def check(procedure: dict, repo_root, *, which=shutil.which, network_allowed=False) -> dict:
    reasons = _fit(procedure, Path(repo_root), which=which, network_allowed=network_allowed)
    if procedure.get("status") != "approved" or not _passes(procedure.get("evaluation"), procedure.get("digest")):
        reasons.append("not approved for reuse")
    return {"compatible": not reasons, "reasons": reasons, "procedure_digest": procedure.get("digest")}


def _git(cwd: Path, *args: str, env: dict) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, env=env).stdout.strip()


def _run_check(command: list, cwd: Path, timeout: float, env: dict) -> dict:
    argv = [str(word) for word in command]
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        return {"argv": argv, "exit_code": None, "timed_out": False, "output_tail": str(exc)}
    try:
        output, timed_out = process.communicate(timeout=timeout)[0], False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        output, timed_out = process.communicate()[0], True
    return {"argv": argv, "exit_code": process.returncode, "timed_out": timed_out,
            "output_tail": output.decode("utf-8", "replace")[-2000:]}


def replay(procedure: dict, repo_root, *, timeout: float = 600.0, which=shutil.which,
           network_allowed=False) -> dict:
    """Run the checks in a disposable clone of the target's HEAD; never touch the target itself."""
    root = Path(repo_root).resolve()
    reasons = _fit(procedure, root, which=which, network_allowed=network_allowed)
    if _body_digest(procedure) != procedure.get("digest"):
        reasons.append("the procedure was edited after its digest; re-digest before replay")
    if not procedure.get("checks"):
        reasons.append("the procedure has no checks to replay")
    evaluation = {"schema": EVALUATION_SCHEMA, "passed": False, "reasons": reasons,
                  "procedure_digest": procedure.get("digest"), "head_commit": None,
                  "timeout_seconds": timeout, "checks": []}
    if reasons:
        return evaluation
    # Inherited GIT_DIR-style variables would point git at another repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    with tempfile.TemporaryDirectory(prefix="agentos-procedure-replay-") as scratch:
        clone = Path(scratch) / "clone"
        try:
            head = _git(root, "rev-parse", "--verify", "HEAD^{commit}", env=env)
            _git(Path(scratch), "clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", str(root), str(clone),
                 env=env)
            _git(clone, "checkout", "--quiet", "--detach", head, env=env)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = " ".join(str(getattr(exc, "stderr", None) or exc).split())[:300]
            reasons.append(f"could not clone the target's HEAD: {detail}")
            return evaluation
        evaluation["head_commit"] = head
        evaluation["checks"] = [_run_check(command, clone, timeout, env) for command in procedure["checks"]]
    failed = [" ".join(result["argv"]) for result in evaluation["checks"]
              if result["exit_code"] != 0 or result["timed_out"]]
    reasons += [f"check failed or timed out: {command}" for command in failed]
    evaluation["passed"] = not failed
    return evaluation


def approve(procedure: dict, *, approver: str, evaluation: dict | None = None, now=None) -> dict:
    if _body_digest(procedure) != procedure.get("digest"):
        raise ValueError("procedure.edited_after_digest: re-propose or re-digest before approval")
    if not _passes(evaluation, procedure["digest"]):
        raise ValueError("procedure.replay_required: approval needs a passing replay evaluation for this digest")
    return {**procedure, "status": "approved",
            "approval": {"approver": approver, "at": time.time() if now is None else now,
                         "digest": procedure["digest"]},
            "evaluation": evaluation}


def redigest(procedure: dict) -> dict:
    """After an owner's edits: a new digest, back to proposed, approval and evaluation cleared."""
    body = {key: value for key, value in procedure.items()
            if key not in ("status", "digest", "approval", "evaluation")}
    return {**body, "status": "proposed", "digest": content_digest(body)}


def add_cli(sub):
    procedure = sub.add_parser("procedure",
                               help="propose, review, replay, check and approve a reusable procedure from a Build")
    actions = procedure.add_subparsers(dest="procedure_action", required=True)
    made = actions.add_parser("propose", help="write a procedure proposal from one Build")
    made.add_argument("mission_id")
    made.add_argument("--out", type=Path, required=True)
    reviewed = actions.add_parser("review", help="where does this proposal disagree with its Build's evidence?")
    reviewed.add_argument("mission_id")
    reviewed.add_argument("procedure", type=Path)
    replayed = actions.add_parser("replay", help="run the checks in a disposable clone of a repository's HEAD")
    replayed.add_argument("procedure", type=Path)
    replayed.add_argument("--repo", type=Path, required=True)
    replayed.add_argument("--out", type=Path, required=True)
    replayed.add_argument("--timeout", type=float, default=600.0)
    replayed.add_argument("--network-allowed", action="store_true")
    checked = actions.add_parser("check", help="would this procedure run in that repository?")
    checked.add_argument("procedure", type=Path)
    checked.add_argument("--repo", type=Path, required=True)
    checked.add_argument("--network-allowed", action="store_true")
    approved = actions.add_parser("approve", help="approve an unedited proposal with a passing replay")
    approved.add_argument("procedure", type=Path)
    approved.add_argument("--evaluation", type=Path, required=True)


def cli(args, *, graph_opener=None, out=None):
    import sys
    out = out or sys.stdout
    ok = True
    if args.procedure_action == "propose":
        from .evidence import evidence_pack
        result = propose(evidence_pack(graph_opener(), args.mission_id))
        args.out.write_text(json.dumps(result, indent=2) + "\n")
    elif args.procedure_action == "review":
        from .evidence import evidence_pack
        result = review(json.loads(args.procedure.read_text()), evidence_pack(graph_opener(), args.mission_id))
        ok = result["consistent"]
    elif args.procedure_action == "replay":
        result = replay(json.loads(args.procedure.read_text()), args.repo, timeout=args.timeout,
                        network_allowed=args.network_allowed)
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        ok = result["passed"]
    elif args.procedure_action == "check":
        result = check(json.loads(args.procedure.read_text()), args.repo, network_allowed=args.network_allowed)
        ok = result["compatible"]
    else:
        try:
            result = approve(json.loads(args.procedure.read_text()), approver=os.environ.get("USER") or "owner",
                             evaluation=json.loads(args.evaluation.read_text()))
        except ValueError as exc:
            result, ok = {"error": str(exc)}, False
        else:
            args.procedure.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2), file=out)
    return 0 if ok else 1
