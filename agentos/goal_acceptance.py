"""Durable, merge-bound acceptance checks for explicit owner assignments."""

from .storage.node_reads import iter_select
from contextlib import contextmanager
import fcntl
from pathlib import Path
import re
import uuid

from .flight_recorder import redact
from .goal_contract import current_use_findings, parse_goal_contract
from .ids import content_digest
from .manifest import generate_manifest
from .projections import canonical_mission_rows
from .runner.verify import VerificationRunner
from .runner.worktrees import WorktreeManager


KIND = "operator_brain.goal_acceptance"


def _record(graph, goal_digest, commit, actor):
    records = graph.events_with_kind_prefix(
        kind_prefix=KIND, payload_equals={"goal_digest": goal_digest, "merge_commit": commit},
        creator=actor, limit=1, newest_first=True)
    return records[0] if records else None


def _binding(graph, mission_id):
    rows = canonical_mission_rows(graph, mission_id=mission_id)
    if not rows or rows[0]["state"] != "MERGED":
        raise ValueError("Mission has no canonical MERGED settlement")
    from .storage.node_reads import select
    run_id = rows[0].get('run_id')
    receipts = list(iter_select(graph, 'Receipt', payload={'effect': 'merge', 'run': run_id},
        provenance={'creator': 'agentos'})) if run_id is not None else []
    commits = {r.payload.get("sha") for r in receipts}
    if len(commits) != 1:
        raise ValueError("Mission merge commit is missing or ambiguous")
    commit = commits.pop()
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Mission merge commit is not an exact Git object id")
    return graph.require(mission_id).payload["repository"]["root"], commit


def latest(brain, goal):
    """Read-only model context; missing evidence is never a pass."""
    if goal is None or not parse_goal_contract(goal.payload.get("statement", "")).acceptance:
        return None
    records = brain.graph.events_with_kind_prefix(
        kind_prefix=KIND, payload_equals={"goal_digest": goal.digest},
        creator=brain.actor, limit=1, newest_first=True)
    jobs = []
    if brain.jobs is not None:
        from .storage.acceptance_jobs import matching
        jobs = matching(brain.graph, goal.digest, unsettled=True)[:20]
    if records:
        node = records[0]
        return {"event_id": node.id, **dict(node.payload), "unsettled_jobs": jobs}
    return {"signal": "not_recorded", "goal_id": goal.id, "unsettled_jobs": jobs}


def enqueue(brain):
    """Queue each exact Goal/merge pair once; sensing itself stays read-only."""
    goal = brain._active_intent_node()
    if goal is None or brain.jobs is None:
        return
    contract = parse_goal_contract(goal.payload.get("statement", ""))
    if not contract.acceptance or current_use_findings(contract):
        return
    scope = brain._goal_scope(goal)
    from .storage.brain_planning import merged_mission_ids
    mission_ids = sorted(merged_mission_ids(brain.graph))
    for mission_id in mission_ids:
        if not brain._mission_in_scope(mission_id, goal, scope):
            continue
        try:
            repo, commit = _binding(brain.graph, mission_id)
        except ValueError:
            continue  # No exact commit is not permission to check current HEAD.
        request = {"goal_id": goal.id, "goal_digest": goal.digest,
                   "mission_id": mission_id, "merge_commit": commit,
                   "repo_root": repo, "actor": brain.actor}
        job_id = brain.jobs.submit(kind='goal_acceptance', launch=False, request=request,
                                   meta={'source_kind': 'goal_acceptance', 'actor': brain.actor})
        if job_id is not None:
            brain.jobs.launch(job_id)


@contextmanager
def _checkout(repo, root, commit):
    manager = WorktreeManager(repository_root=repo, allocation_root=root)
    manager._resolve_base_commit(commit)
    manager._reject_executable_checkout_configuration(commit)
    path = manager.allocation_root / uuid.uuid4().hex
    manager._git(Path(repo), "worktree", "add", "--detach", str(path), commit)
    try:
        yield path
    finally:
        # Only this UUID-named disposable checkout is removed, never the source.
        manager._git(Path(repo), "worktree", "remove", "--force", str(path))


def _authority(service, request):
    from .brain import OperatorBrain
    brain = OperatorBrain(service, request["repo_root"], actor=request["actor"],
                          transport=next(iter(service.transports)))
    goal = brain._active_intent_node()
    if (goal is None or goal.id != request["goal_id"] or goal.digest != request["goal_digest"]
            or not brain._mission_in_scope(request["mission_id"], goal, brain._goal_scope(goal))):
        raise ValueError("Goal was withdrawn, superseded, or does not cover this Mission")
    repo, commit = _binding(service.graph, request["mission_id"])
    if Path(repo).resolve() != Path(request["repo_root"]).resolve() or commit != request["merge_commit"]:
        raise ValueError("Recorded Mission merge binding changed")
    return goal


def run_goal_acceptance(service, *, goal_id, goal_digest, mission_id, merge_commit,
                        repo_root, actor="operator-brain", stream_path=None,
                        planning_job_id=None, runner_factory=VerificationRunner):
    """Persist one observation. Never complete Goals or originate new work."""
    from .brain import BRAIN_EPOCH
    request = dict(goal_id=goal_id, goal_digest=goal_digest, mission_id=mission_id,
                   merge_commit=merge_commit, repo_root=repo_root, actor=actor)
    root = Path(service.state_root) / "goal-acceptance"
    root.mkdir(parents=True, exist_ok=True)
    key = content_digest([goal_digest, merge_commit]).split(":")[-1]
    with (root / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = _record(service.graph, goal_digest, merge_commit, actor)
        if prior:
            return {"event_id": prior.id, "signal": prior.payload["signal"]}
        payload = {"kind": KIND, "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
                   "repo_root": repo_root, "standing_intent_id": goal_id,
                   "goal_digest": goal_digest, "mission_id": mission_id,
                   "merge_commit": merge_commit, "signal": "unavailable",
                   "status": "success", "observations": [], "job_id": planning_job_id}
        try:
            goal = _authority(service, request)
            with _checkout(repo_root, root / "worktrees", merge_commit) as checkout:
                contract = parse_goal_contract(goal.payload["statement"], repo_root=str(checkout))
                if current_use_findings(contract) or not contract.acceptance:
                    raise ValueError("Acceptance contract is missing or fails current preflight")
                payload["acceptance_digest"] = content_digest(contract.as_dict()["acceptance"])
                manifest = generate_manifest(checkout, merge_commit, merge_commit)
                runner = runner_factory(output_root=root / "evidence" / key)
                payload["signal"] = "passed"
                for argv in contract.acceptance:
                    _authority(service, request)
                    observation = runner.run(argv=list(argv), cwd=checkout,
                        base_commit=merge_commit, head_commit=merge_commit,
                        manifest_digest=manifest.digest, manifest=manifest.to_dict(), network=False)
                    record = observation.to_dict()
                    for field in ("stdout_tail", "stderr_tail"):
                        record[field] = redact(str(record.get(field, ""))).encode()[-4000:].decode(errors="ignore")
                    payload["observations"].append(record)
                    if not observation.ok:
                        payload["signal"] = "failed"
                        break
        except Exception as exc:
            payload["signal"] = "unavailable"
            payload["error"] = redact(str(exc))[:4000]
        with service.graph.transaction():
            event = service.graph.put_node("Event", payload, {"creator": actor})
            service.graph.put_edge(event.id, mission_id, "derived_from")
        return {"event_id": event.id, "signal": payload["signal"]}
