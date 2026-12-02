"""GitHub delivery observations and recovery decisions."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path
import sys
import threading
import time
import traceback

from .attention import Notifier
from .errors import ServiceError
from .graph import Graph, Node
from .ids import content_digest
from .runner.deliver import (
    DeliveryError, DeliveryPreflightRefused, PullRequestOutcome, PullRequestRecord,
)
from .workflow import WorkflowCursor
from .delivery_cards import pipeline_payload


def resume_recovery(service, decision, mission_id, **options):
    """Native recover answers execute the fenced mechanical-redelivery driver."""
    from .storage.delivery_redelivery import resume
    return resume(service, decision, mission_id, **options)


def redelivery_fingerprint(graph: Graph, run_id: str, stage: str,
                           base: str | None, trigger: dict) -> dict:
    """External state whose change justifies a fresh mechanical-redelivery
    observation: the live PR mergeable/state pair the caller just observed,
    the resolved base sha (None when resolution failed), and the outstanding
    GitHub quota window for this run+stage, if any. Nothing else goes in."""
    from .storage.delivery_polling import cooldown_window
    window = cooldown_window(graph, run_id, stage)
    return {
        "mergeable": trigger.get("mergeable"),
        "merge_state_status": trigger.get("merge_state_status"),
        "base_sha": base,
        "quota_window": window,
    }


class DeliveryCoordinator:
    """Coordinate quota deferral, pull-request observations, and recovery."""

    def __init__(
        self, *, graph: Graph, notifier: Notifier, watchdog,
        event, observe, set_blocked, drive_workflow_effects,
        quota_detail, pipeline_recovery_episode, pipeline_recovery_offer=None,
    ) -> None:
        self.graph = graph
        self.notifier = notifier
        self.watchdog = watchdog
        self._event = event
        self._observe = observe
        self._set_blocked = set_blocked
        self.drive_workflow_effects = drive_workflow_effects
        self._quota_detail = quota_detail
        self._pipeline_recovery_episode = pipeline_recovery_episode
        self._pipeline_recovery_offer = pipeline_recovery_offer
        from .storage.delivery_redelivery import reconcile_recorded
        reconcile_recorded(graph)

    def _defer_github(self, mission_id: str, run: Node, exc: Exception, *,
                      stage: str, delegated_by: str | None = None,
                      cursor: WorkflowCursor | None = None) -> dict | None:
        detail = self._quota_detail(exc)
        if detail is None:
            return None
        quota = detail["quota"]
        reset = int(detail["reset_epoch"])
        self._store_github_cooldown(mission_id, run.id, stage, reset, quota, delegated_by)
        evidence = {"stage": stage, "reset_epoch": reset, "quota": quota,
                    "failed_command": detail.get("failed_command"),
                    "failure_category": "github.graphql_quota_exhausted"}
        self._event(run.id, "github.quota_deferred", evidence)
        if stage == "delivery":
            self._observe(mission_id, "WAITING", trigger="delivery_blocked",
                          cursor=cursor,
                          blocked=("GitHub delivery is paused. A watchdog will "
                                   f"check the recorded capacity window at {reset}; "
                                   "it will not retry delivery."))
        else:
            self._set_blocked(mission_id,
                              ("GitHub work is paused. A watchdog will check the "
                               f"recorded capacity window at {reset}; it will not "
                               "repeat the GitHub action."))
        return {"deferred": True, "not_before": reset, "stage": stage}

    def _store_github_cooldown(self, mission_id, run_id, stage, reset, quota, delegated_by):
        from .storage.delivery_polling import defer
        return defer(self.graph, mission_id, run_id, stage=stage, reset_epoch=reset,
                     quota=quota, delegated_by=delegated_by)

    def _pipeline_recovery_decision(
        self, row: dict, *, observed_at: int,
    ) -> tuple[Node, bool]:
        """Record one owner choice for a pipeline interrupted by restart."""
        if self._pipeline_recovery_offer is not None:
            return self._pipeline_recovery_offer(self, row, observed_at=observed_at)
        episode = self._pipeline_recovery_episode(row)
        existing = next((
            node for node in self.graph.iter_type(
                "Decision")
            if node.payload.get("kind") == "pipeline_recovery"
            and node.payload.get("pipeline_episode") == episode
        ), None)
        if existing is not None:
            return existing, False
        mission = self.graph.require(str(row["mission_id"]))
        stage = str(row["state"])
        decision = self.graph.put_node(
            "Decision", pipeline_payload(mission, row, episode=episode, observed_at=observed_at),
            {"creator": "agentos", "mission": row["mission_id"]},
        )
        self.graph.put_edge(decision.id, str(row["mission_id"]), "decides")
        self._event(str(row["run_id"]), "pipeline.recovery_requested", {
            "decision_id": decision.id,
            "stage": stage,
            "episode": episode,
            "automatic_action": False,
        })
        try:
            self.notifier.notify(decision)
        except Exception:
            # The durable Decision remains authoritative when push transport
            # is unavailable.
            pass
        return decision, True

    def drive_github_deferrals(self, *, now: int | None = None) -> list[dict]:
        """Turn due quota holds into decisions; never replay GitHub work."""
        self.drive_workflow_effects()
        epoch = int(time.time()) if now is None else int(now)
        self.watchdog(now=epoch)
        from .storage.deferrals import offer, open_holds
        outcomes = []
        for hold in open_holds(self.graph)["holds"]:
            if hold["not_before"] > epoch or hold["decision_id"] is not None:
                continue
            decision, created = offer(self.graph, hold, observed_at=epoch)
            if not created:
                continue
            try:
                self.notifier.notify(decision)
            except Exception:
                # The durable Decision is the source of truth. A transport
                # failure cannot turn notification into a GitHub replay.
                pass
            outcomes.append({"run_id": hold["run_id"], "stage": hold["stage"],
                             "outcome": "decision_requested", "decision_id": decision.id})
        return outcomes

    def _record_pull_request_observation(
        self, run_id: str, record: PullRequestRecord, live: dict,
    ) -> None:
        """Append one read-only Event when the live PR observation changes."""
        live_state = str(live.get("state") or "").upper()
        observed_head = str(live.get("head_commit") or "").strip()
        mergeable = str(live.get("mergeable") or "").upper()
        merge_state = str(live.get("merge_state_status") or "").upper()
        if observed_head and observed_head != record.head_commit:
            readiness = "head_changed"
        elif live_state != "OPEN":
            readiness = (
                "settled"
                if live_state in {"CLOSED", "MERGED"} else "unknown"
            )
        elif observed_head != record.head_commit:
            readiness = "unknown"
        elif mergeable == "CONFLICTING" or merge_state == "DIRTY":
            readiness = "conflicting"
        elif mergeable == "MERGEABLE" and merge_state in {"CLEAN", "HAS_HOOKS"}:
            readiness = "clear"
        else:
            readiness = "unknown"
        detail = {
            "pull_request_state": live_state or "UNKNOWN",
            "repository": record.repository,
            "number": record.number,
            "url": record.url,
            "recorded_head": record.head_commit,
            "observed_head": observed_head or None,
            "mergeable": mergeable or "UNKNOWN",
            "merge_state_status": merge_state or "UNKNOWN",
            "readiness": readiness,
            "provenance": "github_read_only_observation",
            "observed_via": "gh",
            "read_only": True,
        }
        from .storage.delivery_settlement import record_observation
        record_observation(self.graph, run_id, record, {**detail,
            "merge_commit": live.get("merge_commit"), "merged_at": live.get("merged_at")})

    def _latest_pull_request_readiness(self, run_id: str) -> Node | None:
        """Return the newest conclusive live readiness observation."""
        decisive = {"conflicting", "head_changed", "clear"}
        observations = [
            node for _, node in self.graph.neighbors(
                run_id, edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "delivery.pull_request_observed"
            and node.payload.get("readiness") in decisive
        ]
        return max(
            observations, key=lambda node: (node.created_at, node.id),
            default=None)

    def _delivery_recovery_decision(
        self, mission_id: str, run: Node, record: PullRequestRecord, *,
        mode: str, live: dict, remote=None,
    ) -> tuple[Node, bool]:
        """Record one explicit choice after a watchdog finds open delivery.

        The episode deliberately excludes clocks and mutable GitHub status.
        One reviewed run/head gets one choice, so an ignored, deferred, or
        failed effort cannot turn into another automatic attempt later —
        with two exceptions. A grant-path merge that a red composition gate
        blocked re-arms once per new main base (read through ``remote``)
        within ``github.automerge_rearm_limit`` (owner ruling 2026-10-12),
        each re-arm as its own recorded card. For the conflicting/automerge-blocked case
        (``recover``), a "Keep waiting" answer explicitly closes its
        episode rather than binding it forever: the prior lookup treated
        ANY existing decision for a reviewed head — open, resumed-and-
        failed, or deferred — as permanently authoritative, so a mission
        whose owner once said "keep open" (or whose PR merely looked
        mergeable before drifting into conflict) could never again surface
        an attention card once it genuinely stalled CONFLICTING. A
        "Land"/resume answer, even one whose attempt failed, still stays
        bound — Agent OS never auto-repeats a redelivery the owner already
        triggered once.
        """
        if mode not in ("merge", "recover"):
            raise ServiceError("delivery_recovery.mode_invalid", mode)
        from .storage.delivery_recovery_cards import offer
        from . import policy as policy_mod
        from .storage.delivery_request import rearm_base
        limit = policy_mod.get_int("github.automerge_rearm_limit")
        delay = policy_mod.get_int("github.automerge_rearm_delay_seconds")
        base = rearm_base(self.graph, mission_id, run, record, remote, mode=mode, limit=limit, delay=delay)
        decision, created = offer(self.graph, mission_id, run.id, record, mode=mode, live=live,
                                  rearm_base=base, rearm_limit=limit, rearm_delay=delay)
        if created:
            try:
                self.notifier.notify(decision)
            except Exception:
                pass
        return decision, created

    def _merged_head_mismatch_decision(
        self, mission_id: str, run: Node, record: PullRequestRecord, *,
        reviewed_head: str | None, observed_head: str,
        parked_state: str | None = None,
    ) -> tuple[Node, bool]:
        """Open one owner closure door for an externally merged PR.

        GitHub's merged state proves what happened to the pull request. It
        does not extend Agent OS review authority from ``reviewed_head`` to a
        different live head. The recorded attempt therefore stays active
        until the owner explicitly retires it as superseded by that PR URL.

        ``parked_state`` names the RECOMPOSE_BLOCKED/FAILED state the sweep
        found the mission in; the card copy then describes the parked-merge
        fact instead of a changed head (the head may be identical there).
        """
        from .storage.delivery_decisions import offer_mismatch
        decision, created = offer_mismatch(self.graph, mission_id, run.id, record,
            reviewed_head=reviewed_head, observed_head=observed_head, parked_state=parked_state)
        if created:
            self.notifier.notify(decision)
        return decision, created


# -- Merge trains: disjoint reviewed Builds behind one combined gate ----------

TRAIN_GATED = "delivery.merge_train_gated"
#: Marks a member head whose train was red; it never joins a train again.
TRAIN_REJECTED = "delivery.merge_train_rejected"
TRAIN_PUSHING = "delivery.merge_train_pushing"
TRAIN_REFUSED = "delivery.merge_train_refused"
#: Verdicts about the moment, not the members: no serial fallback is persisted.
TRAIN_RETRYABLE = frozenset({"stale_inputs", "infrastructure_blocked"})


@dataclass(frozen=True)
class TrainMember:
    mission: Node
    run: Node
    pr: Node
    record: PullRequestRecord
    repository: tuple
    authority: dict


def _run_events(graph, run_id, kind):
    return [node for _, node in graph.neighbors(run_id, edge_type="produced", direction="out")
            if node.type == "Event" and node.payload.get("kind") == kind]


def _attempted(graph, mission_id) -> bool:
    from .storage.database import require_project
    from .storage.delivery_attempts import latest
    from .storage.graph import GraphStore
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return latest(GraphStore(conn, graph.scope, graph.project, project_only=True), mission_id) is not None


def train_authority(service, mission_id: str) -> dict | None:
    """The per-Build facts a train push stands on, or None when one is missing.

    The Mission approval, the binding review of the PR head, the merge grant
    and the absence of any delivery attempt or outcome. The push re-reads
    them and refuses when any differs from what selection saw.
    """
    row = service._maybe_mission_row(mission_id)
    if row is None or row["state"] != "DRAFT_READY" or not row["run_id"] or row.get("blocked_reason"):
        return None
    graph = service.graph
    mission, run = graph.require(mission_id), graph.require(row["run_id"])
    pulls = [node for _, node in graph.neighbors(run.id, edge_type="delivered_as", direction="out")
             if node.type == "PullRequest"]
    approval = service._delivery_approval(mission_id, mission.payload)
    grant = service.merge_grants.automatic((mission.payload.get("repository") or {}).get("slug"))
    if len(pulls) != 1 or approval is None or grant is None:
        return None
    facts = {"mission": mission_id, "mission_digest": mission.digest, "run": run.id,
             "pull_request": pulls[0].id, "head_commit": pulls[0].payload.get("head_commit"),
             "approval": approval.id, "review_head": service._approved_review_head(run.id),
             "review_digest": service._approved_review_digest(run.id), "grant": content_digest(grant)}
    if (facts["review_head"] != facts["head_commit"] or not facts["review_digest"]
            or any(service._receipt_for(run.id, effect) is not None for effect in ("merge", "pull_request_closed"))
            or _attempted(graph, mission_id)):
        return None
    return facts


def _member(service, mission_id) -> TrainMember | None:
    """A Build that may join a train, before any live read; None when unknown."""
    from . import workflow_profiles
    from .protected_acceptance import HELDOUT_FIELD, reference
    from .runner.worktrees import WorktreeAllocation
    facts = train_authority(service, mission_id)
    if facts is None:
        return None
    graph = service.graph
    mission, run, pr = (graph.require(facts[key]) for key in ("mission", "run", "pull_request"))
    payload = mission.payload
    repository = payload.get("repository") or {}
    root = Path(WorktreeAllocation.from_dict(dict(run.payload["allocation"])).repository_root).resolve()
    # Owner-held acceptance and growth budgets are bound to one Build's own
    # composition; those Builds keep the serial gate.
    if (not workflow_profiles.lane_profile(service._recorded_lane(mission_id, payload=payload)).allows_automatic_merge
            or reference(payload) is not None or payload.get(HELDOUT_FIELD)
            or payload.get("structure_growth_budget") is not None
            or repository.get("slug") != pr.payload.get("repository")
            or Path(str(repository.get("root") or "")).resolve() != root
            or any(node.payload.get("head_commit") == facts["head_commit"]
                   for node in _run_events(graph, run.id, TRAIN_REJECTED))):
        return None
    record = PullRequestRecord(
        number=int(pr.payload["number"]), url=str(pr.payload["url"]),
        repository=str(pr.payload["repository"]), base_branch="main",
        head_branch=str(pr.payload["head_branch"]), head_commit=str(pr.payload["head_commit"]), is_draft=True)
    key = (service._repository_authority(repository), record.repository, root.as_posix())
    return TrainMember(mission, run, pr, record, key, facts)


def _readiness(remote, member: TrainMember, base: str) -> dict:
    """Clean, exact-head live evidence and the changed paths; unknown is not ready."""
    from .runner import merge_train
    from .runner.deliver import RATCHET_BASELINES_PATH
    record = member.record
    try:
        live = remote.observe_pull_request(record)
        inputs = remote.resolve_merge_inputs(record)
        paths = merge_train.changed_paths(remote, base, record.head_commit)
    except Exception:
        return {"ready": False, "paths": None}
    ready = (str(live.get("state") or "").upper() == "OPEN"
             and live.get("head_commit") == record.head_commit
             and str(live.get("mergeable") or "").upper() == "MERGEABLE"
             and str(live.get("merge_state_status") or "").upper() in {"CLEAN", "HAS_HOOKS"}
             and inputs == {"base": base, "candidate": record.head_commit}
             # Composed baselines are regenerated by the serial gate only.
             and paths is not None and RATCHET_BASELINES_PATH not in paths)
    return {"ready": ready, "paths": paths}


def select_merge_train(service, mission_id: str, remote) -> list[TrainMember]:
    """The ordered 2–5 member train the observed Build lands in, else []."""
    from .deploy import prospective_merge_authority
    from .runner import merge_train
    observed = _member(service, mission_id)
    if observed is None:
        return []
    grant = service.merge_grants.automatic(observed.record.repository)
    peers = [member for row in service.list_missions(states=("DRAFT_READY",), include_recovery_hint=False)
             if row["mission_id"] != mission_id and (member := _member(service, row["mission_id"])) is not None
             and member.repository == observed.repository]
    if not peers:
        return []
    try:
        remote._git("fetch", "--quiet", "origin", "main")
        base = remote._remote_ref("refs/heads/main", required=True)
    except Exception:
        return []
    candidates = []
    for member in [observed, *peers]:
        # The prospective deploy-gate lane each member would take alone.
        landable = prospective_merge_authority(
            verification=member.mission.payload["repository"].get("canonical_verification"),
            base_branch="main", grant=grant, remote=remote)
        candidates.append({
            "key": member.mission.id, "member": member, "repository": member.repository,
            "order": (str(member.pr.created_at), member.record.number, member.mission.id),
            **(_readiness(remote, member, base) if landable else {"ready": False, "paths": None})})
    return [candidate["member"] for candidate in merge_train.select(candidates, include=mission_id)]


def start_merge_train(service, mission_id: str, remote) -> dict | None:
    """Land the observed clean Build in a merge train, or None to deliver it alone.

    The combined gate leaves the Driver tick on the repository's one
    background landing slot, the slot an automatic re-drive also takes.
    """
    from .core_release import release_draining
    from .mission_contract import mission_contract
    from .runner.deliver import GitHubDraftRemote
    from .storage import delivery_request
    from .worker import startup_in_progress
    # Composition needs the Git-backed provider; an automatic merge waits
    # out a release drain or worker startup on its own serial path.
    if (not isinstance(remote, GitHubDraftRemote) or release_draining(service.state_root)
            or startup_in_progress(service.state_root) is not None):
        return None
    repository = dict(mission_contract(service.graph.require(mission_id).payload).repository.values)
    slot = repr(sorted(repository.items()))
    with delivery_request._redrives_lock:
        if slot in delivery_request._redrives:
            return None
    members = select_merge_train(service, mission_id, remote)
    if not members:
        return None
    worker = threading.Thread(target=_land_later, args=(service, mission_id, members, slot),
                              name=f"merge-train-{mission_id}", daemon=True)
    with delivery_request._redrives_lock:
        if slot in delivery_request._redrives:
            return None
        delivery_request._redrives[slot] = worker
        try:
            worker.start()
        except BaseException:
            del delivery_request._redrives[slot]
            raise
    return {"observed": True, "reason": "merge_train_started",
            "merge_train": [member.record.number for member in members],
            "automatic_action": True, "read_only": False}


def _land_later(service, mission_id, members, slot):
    """Take the landing lock, land the train, else deliver the observed Build alone."""
    from .storage import delivery_request
    try:
        lock = service._repo_merge_lock(members[0].mission.payload["repository"])
        if not lock.acquire(blocking=False):
            return
        try:
            if not land_merge_train(service, members):
                grant = service.merge_grants.automatic(members[0].record.repository)
                if grant is not None and service._mission_row(mission_id)["state"] == "DRAFT_READY":
                    service.merge_delivered(mission_id, wait=False, automatic=True,
                                            delegated_by=service.merge_grants.attribution(grant))
        finally:
            lock.release()
    except Exception:
        print(f"merge train for mission {mission_id} failed", file=sys.stderr, flush=True)
        traceback.print_exc()
    finally:
        with delivery_request._redrives_lock:
            if delivery_request._redrives.get(slot) is threading.current_thread():
                del delivery_request._redrives[slot]


def _note(service, members, kind, detail):
    for member in members:
        service._event(member.run.id, kind, {**detail, "mission_id": member.mission.id,
                                             "head_commit": member.record.head_commit})


def _summary(evidence, members):
    by_number = {member.record.number: member for member in members}
    return {
        **{key: evidence.get(key) for key in (
            "base", "prospective", "tree", "disposition", "attempt", "command", "exit_code", "error_code")},
        **{key: list(evidence.get(key) or []) for key in ("failed_modules", "wedged_modules", "conflicts")},
        "pull_requests": [{**{key: entry.get(key) for key in ("number", "candidate", "merge_commit")},
                           "run_id": by_number[entry["number"]].run.id,
                           "mission_id": by_number[entry["number"]].mission.id}
                          for entry in evidence.get("pull_requests") or []],
    }


def _gate_candidate(service, members, base):
    """The one impacted deploy gate, scoped to the train's base like a merge gate."""
    from .deploy import DeployConfig, Deployer, MERGE_GATE_LOCK_WAIT_SECONDS
    from .host_proof import gate_modules
    deployer = Deployer(DeployConfig(repo=Path(members[0].repository[2]), python=Path(sys.executable),
                                     state_root=service.state_root, remote="origin", branch="main"))
    extra = sorted({name for member in members for name in gate_modules(member.mission.payload)})
    return lambda commit: deployer.evaluate_candidate_gate(
        commit, lock_wait_seconds=MERGE_GATE_LOCK_WAIT_SECONDS, scope_base=base,
        **({"extra_modules": extra} if extra else {}))


def _train_verifier(service, members):
    """Every member's pre-landing host proof, run against the train's top commit."""
    from .protected_acceptance import composition_verifier
    checks = [(member.record.number, check) for member in members
              if (check := composition_verifier(service, member.mission, member.run,
                                                reviewed_head=member.record.head_commit).get("protected_verifier"))]
    if not checks:
        return None

    def verify(root, head, *, gate_receipt):
        results = []
        for number, check in checks:
            results.append({"number": number, **dict(check(root, head, gate_receipt=gate_receipt))})
            if results[-1].get("passed") is not True:
                return {"passed": False, "members": results}
        return {"passed": True, "members": results}
    return verify


def _gate_train(service, remote, members):
    """Gate once; a main that moved meanwhile earns one fresh gate on the newest main."""
    from .runner import merge_train
    for attempt in (1, 2):
        base = remote._remote_ref("refs/heads/main", required=True)
        evidence = merge_train.compose_and_gate(
            remote, [member.record for member in members], base=base,
            gate_candidate=_gate_candidate(service, members, base),
            protected_verifier=_train_verifier(service, members))
        evidence["attempt"] = attempt
        if evidence["disposition"] != "stale_inputs":
            break
    return evidence


def _recheck(service, remote, members):
    """Refuse unless every member's authority and open exact-head PR are unchanged."""
    for member in members:
        if train_authority(service, member.mission.id) != member.authority:
            raise DeliveryError("merge.train_authority_changed", member.record.number)
        try:
            observed = remote.observe_pull_request_completion(member.record)
        except Exception as exc:
            raise DeliveryError("merge.train_observation_failed", type(exc).__name__) from exc
        if (observed.outcome is not PullRequestOutcome.OPEN or observed.head_commit != member.record.head_commit
                or observed.merged_at or observed.closed_at or observed.merge_commit is not None):
            raise DeliveryError("merge.train_pull_request_changed", member.record.number)


class _TrainPush:
    """brokered_push_gated_main's provider seam: the gated train, rechecked, lease-pushed."""

    def __init__(self, remote, members, evidence, recheck):
        self.repository_root = remote.repository_root
        self._remote, self._evidence, self._recheck = remote, evidence, recheck
        self._records = [member.record for member in members]

    def _remote_ref(self, ref, *, required=False):
        return self._remote._remote_ref(ref, required=required)

    def push_gated_main(self, record, prospective, *, expected_base):
        from .runner import merge_train
        if (record, prospective, expected_base) != (
                self._records[0], self._evidence["prospective"], self._evidence["base"]):
            raise DeliveryPreflightRefused(DeliveryError("merge.invalid_prospective"), record=record,
                                           prospective=prospective, expected_base=expected_base)
        return merge_train.push(self._remote, self._records, self._evidence, before_push=self._recheck)


def land_merge_train(service, members: list[TrainMember]) -> bool:
    """Gate the members' combined delta once and push it under the held landing lock.

    False when nothing was pushed and the observed Build delivers alone. A
    red train marks every member head for serial delivery. True once the push
    is issued: each Build then settles its own merge commit, now or through
    ``recover_merge_train``; an unknown push outcome is never repeated blindly.
    """
    from .deploy import merge_handoff
    from .storage.delivery_execution import MERGE_HANDOFF_WAIT_SECONDS
    remote = service.remote_factory(Path(members[0].repository[2]))
    with contextlib.ExitStack() as stack:
        try:
            if any(train_authority(service, member.mission.id) != member.authority for member in members):
                raise DeliveryError("merge.train_authority_changed")
            # Held from the gate through the push, like the serial lane.
            stack.enter_context(merge_handoff(service.state_root, wait_seconds=MERGE_HANDOFF_WAIT_SECONDS))
            evidence = _gate_train(service, remote, members)
        except Exception as exc:
            _note(service, members, TRAIN_REFUSED, {"reason": getattr(exc, "code", type(exc).__name__)})
            return False
        summary = _summary(evidence, members)
        _note(service, members, TRAIN_GATED, summary)
        if evidence["disposition"] != "green":
            if evidence["disposition"] not in TRAIN_RETRYABLE:
                _note(service, members, TRAIN_REJECTED, summary)
            return False
        return _push_train(service, remote, members, evidence, summary)


def _push_train(service, remote, members, evidence, summary) -> bool:
    from .runner.deliver import brokered_push_gated_main
    lead = members[0]
    grant = service.merge_grants.automatic(lead.record.repository)
    try:
        if grant is None or content_digest(grant) != lead.authority["grant"]:
            raise DeliveryError("merge.train_authority_changed")
        _recheck(service, remote, members)
    except DeliveryError as exc:
        _note(service, members, TRAIN_REFUSED, {"prospective": summary["prospective"], "reason": exc.code})
        return False
    summary["delegated_by"] = service.merge_grants.attribution(grant)
    _note(service, members, TRAIN_PUSHING, summary)
    gate = {key: summary[key] for key in ("disposition", "base", "prospective", "tree", "pull_requests")}
    try:
        _, result = brokered_push_gated_main(
            _TrainPush(remote, members, evidence, lambda: _recheck(service, remote, members)),
            lead.record, gate, broker=service.access_broker, workspace=remote.repository_root,
            mission_id=lead.mission.id, run_id=lead.run.id,
            merge_grants=service.merge_grants, merge_grant=grant)
    except DeliveryPreflightRefused as exc:
        if getattr(exc, "gated_main_refusal_safe", True) is not True:
            traceback.print_exc()
            return True
        _note(service, members, TRAIN_REFUSED, {"prospective": summary["prospective"], "reason": exc.code})
        return False
    except Exception:
        # Issued with an unknown outcome: the next observation settles it
        # only once main shows the train, and never pushes it again.
        traceback.print_exc()
        return True
    if result.get("sha") == summary["prospective"]:
        for member, entry in zip(members, summary["pull_requests"]):
            try:
                _settle_member(service, member.run, member.record, entry["merge_commit"], summary)
            except Exception:
                # The pushing record lets this Build's next observation settle it.
                traceback.print_exc()
    return True


def _settle_member(service, run, record, sha, summary):
    """One Build's own merge Receipt and close-out for its commit in the train."""
    from .storage.delivery_settlement import record_completion
    delegated_by = summary.get("delegated_by")
    receipt = record_completion(service.graph, run.id, record, {
        "effect": "merge", "run": run.id, "sha": sha, "url": record.url,
        "head_commit": record.head_commit, "delegated_by": delegated_by, "merge_train": summary},
        event=("delivery.merged", {"sha": sha, "delegated_by": delegated_by,
                                   "merge_train": summary["prospective"]}))
    service._finalize_merged(run.provenance["mission"], receipt=receipt)


def _landed(remote, top) -> bool:
    """Whether main contains the train's top commit; False when unknown."""
    try:
        main = remote._remote_ref("refs/heads/main", required=True)
        if main != top:
            remote._git("fetch", "--quiet", "origin", "main")
            remote._run_git_at(Path(remote.repository_root), "merge-base", "--is-ancestor", top, main, timeout=30)
        return True
    except Exception:
        return False


def recover_merge_train(service, mission_id: str, run: Node) -> dict | None:
    """Settle a Build whose train reached main before its settlement was recorded."""
    from .runner.deliver import GitHubDraftRemote
    pushing = max(_run_events(service.graph, run.id, TRAIN_PUSHING),
                  key=lambda node: (node.created_at, node.id), default=None)
    if pushing is None:
        return None
    top = pushing.payload.get("prospective")
    if any(node.payload.get("prospective") == top for node in _run_events(service.graph, run.id, TRAIN_REFUSED)):
        return None
    observer, _ = service._delivery_observer(run)
    if observer is None or not observer[3] or not isinstance(observer[2], GitHubDraftRemote):
        return None
    _pr, record, remote, _checkout = observer
    entry = next((entry for entry in pushing.payload.get("pull_requests") or []
                  if entry.get("number") == record.number and entry.get("candidate") == record.head_commit), None)
    if entry is None or not entry.get("merge_commit") or not _landed(remote, top):
        return None
    summary = {key: value for key, value in pushing.payload.items()
               if key not in {"kind", "at", "mission_id", "head_commit"}}
    _settle_member(service, run, record, entry["merge_commit"], summary)
    return {"observed": True, "merged": True, "reason": "merge_train_recovered",
            "sha": entry["merge_commit"], "read_only": True}
