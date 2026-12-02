"""Page the owner once per system-health episode.

Two BLOCKED-tier acknowledge cards, observed from the serve process so a dead
worker plane cannot silence its own alarm:

* ``deploy_gate_red``: the continuous-deploy attestation names a failed
  candidate. The card names the failing modules, the candidate commit and
  the gate evidence. Deploys stay parked until a new commit lands;
  acknowledging never re-gates.
* ``worker_heartbeat_stale``: the worker heartbeat is older than the
  fail-closed admission window on two sweeps in a row. The card names the
  last-beat age, the worker pid and the serve log.

One Decision per episode (the candidate commit; the last beat). A recovered
or replaced episode withdraws its open card without paging. Pushes go
through the existing Decision path, so they count against the decision push
budget and its hold-down.
"""
from __future__ import annotations

import json
import hashlib
import logging
import math
import os
import re
import stat
import time
from pathlib import Path

DEPLOY_GATE_RED = "deploy_gate_red"
WORKER_HEARTBEAT_STALE = "worker_heartbeat_stale"
OPERATOR_ATTENTION = "operator_attention"
KINDS = (DEPLOY_GATE_RED, WORKER_HEARTBEAT_STALE, OPERATOR_ATTENTION)
CONDITION_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
SWEEP_INTERVAL_SECONDS = 30.0
SWEEP_STAMP = "system-health-sweep.json"
DETAIL_LIMIT = 600
CARD_SCAN_LIMIT = 200
APPROVE_ACTION = "approve_action"
ACTION_APPROVED_EVENT = "system_health.action_approved"
ACTION_APPLIED_EVENT = "system_health.action_applied"
PRODUCT_READING_KIND = "system_health.product_reading"
PRODUCT_READING_PRODUCER = "agentos:system-health"
PRODUCT_READING_SCHEMA = "agentos.product-reading.v1"
PRODUCT_READING_MAX_AGE = 120.0
REPAIR_OUTCOME_KIND = "operator_brain.repair_outcome"
REPAIR_OUTCOME_SCHEMA = "agentos.repair-outcome.v1"
FRONT_DOOR_BASE_URL = "http://127.0.0.1:4747"
FRONT_DOOR_DEFINITION = {
    "id": "front_door", "version": 1,
    "digest": "sha256:" + hashlib.sha256(
        b"front_door.v1: GET /,/work; nonempty HTTP200; same-origin script[src],link[href] paths; "
        b"strip query; nonempty HTTP200 assets; .js javascript MIME; .css css MIME").hexdigest(),
}
#: Recovery actions a paged condition may name. Approving a card runs exactly
#: the registered callable with the card's recorded arguments; a condition
#: naming anything else is refused when it is paged, never when answered.
RECOVERY_ACTIONS = {
    "nightly_gate.rerun": "agentos.nightly_gate:rerun_action",
    "block_remedy.reoffer": "agentos.block_remedy:reoffer_action",
}
_log = logging.getLogger(__name__)


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _valid_product_reading(reading, now):
    if (not isinstance(reading, dict) or set(reading) != {
            "schema", "condition", "definition", "target", "status", "finding", "reason", "started_at", "observed_at"}
            or reading["schema"] != PRODUCT_READING_SCHEMA or reading["condition"] != "front_door"
            or reading["definition"] != FRONT_DOOR_DEFINITION
            or type(reading["definition"]["version"]) is not int
            or any(type(reading[key]) not in (int, float) or not math.isfinite(reading[key])
                   for key in ("started_at", "observed_at"))
            or not 0 <= reading["observed_at"] - reading["started_at"] <= PRODUCT_READING_MAX_AGE
            or not -5 <= now - reading["observed_at"] <= PRODUCT_READING_MAX_AGE):
        return False
    state, target, finding = reading["status"], reading["target"], reading["finding"]
    if not isinstance(state, str):
        return False
    if state == "unavailable":
        return (target is None and isinstance(reading["reason"], str) and reading["reason"] in {
            "readiness_unavailable", "deployment_identity_missing", "readiness_stale", "deployment_changed"}
            and (finding is None or isinstance(finding, str) and bool(finding)))
    return bool(state in {"failed", "healthy"} and reading["reason"] is None
        and ((state == "failed" and isinstance(finding, str) and finding)
             or (state == "healthy" and finding is None))
        and isinstance(target, dict)
        and set(target) == {"base_url", "commit", "tree", "image_digest", "machine_id", "instance_id"}
        and target["base_url"] == FRONT_DOOR_BASE_URL
        and all(isinstance(target[key], str) and re.fullmatch(r"[0-9a-f]{40}", target[key])
                for key in ("commit", "tree"))
        and isinstance(target["image_digest"], str) and re.fullmatch(r"sha256:[0-9a-f]{64}", target["image_digest"])
        and all(isinstance(target[key], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target[key])
                for key in ("machine_id", "instance_id")))


def trusted_product_reading(graph, source_event_id, *, project, repository_identity,
                            condition="front_door", target=None, status="failed", now=None):
    """Read one authenticated native monitor observation; grant no authority."""
    from .ids import content_digest
    now = time.time() if now is None else now
    if (str(graph.project) != str(project)
            or not isinstance(repository_identity, str) or not repository_identity
            or type(now) not in (int, float) or not math.isfinite(now)):
        return None
    node = graph.get(source_event_id) if isinstance(source_event_id, str) else None
    if (node is None or node.type != "Event" or node.provenance.get("creator") != PRODUCT_READING_PRODUCER
            or set(node.payload) != {"kind", "workspace", "project", "repository_identity", "reading", "reading_digest"}
            or node.payload["kind"] != PRODUCT_READING_KIND
            or node.payload["workspace"] != str(graph.scope.workspace)
            or node.payload["project"] != str(project)
            or node.payload["repository_identity"] != repository_identity):
        return None
    reading = node.payload["reading"]
    if (not _valid_product_reading(reading, now) or reading["condition"] != condition or reading["status"] != status
            or reading["status"] == "unavailable" or target is not None and reading["target"] != target
            or node.payload["reading_digest"] != content_digest(reading)):
        return None
    return node


def retain_product_readings(service, *, now=None):
    """Retain the private watchdog result, never attention POSTs or model fields."""
    from .ids import content_digest
    from .repo_identity import normalize_origin
    graph = service.graph
    slug = os.environ.get("AGENTOS_CORE_RELEASE_REPOSITORY", "")
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug)
            or ".." in slug):
        return {"status": "unavailable", "reason": "monitor_scope_unavailable"}
    repository_identity = normalize_origin("https://github.com/" + slug)
    if repository_identity is None:
        return {"status": "unavailable", "reason": "monitor_scope_unavailable"}
    now = time.time() if now is None else now
    path = Path(service.state_root) / "infra-watchdog" / "status.json"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="utf-8") as source:
            metadata = os.fstat(source.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600):
                raise ValueError("watchdog status is not private")
            state = json.loads(source.read(256 * 1024))
        reading = state["context"]["product_readings"]["front_door"]
        if (state["schema"] != "agentos.infra-watchdog-status.v1"
                or type(state["at"]) not in (int, float) or not math.isfinite(state["at"])
                or not -5 <= now - state["at"] <= PRODUCT_READING_MAX_AGE
                or not _valid_product_reading(reading, now)):
            raise ValueError("watchdog reading is unavailable or stale")
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unavailable", "reason": "monitor_reading_unavailable"}
    payload = {"kind": PRODUCT_READING_KIND, "workspace": str(graph.scope.workspace),
               "project": str(graph.project), "repository_identity": repository_identity,
               "reading": reading, "reading_digest": content_digest(reading)}
    with graph.transaction() as tx:
        prior = graph.events_with_kind_prefix(kind_prefix=PRODUCT_READING_KIND,
            payload_equals={"kind": PRODUCT_READING_KIND, "reading_digest": payload["reading_digest"],
                            "repository_identity": payload["repository_identity"]},
            creator=PRODUCT_READING_PRODUCER, limit=1)
        node = prior[0] if prior else tx.put_node("Event", payload, {"creator": PRODUCT_READING_PRODUCER})
    return {"status": reading["status"], "event_id": node.id}


def retain_core_stall_findings(service, *, now):
    """Project watchdog observations into the Brain's existing health Events.

    Observation and delivery are separate: retaining evidence never consumes a
    push receipt, and a missing or stale tick is explicitly unavailable.
    """
    from .ids import content_digest
    state = _read_json(Path(service.state_root) / "infra-watchdog" / "status.json") or {}
    at = state.get("at")
    fresh = (state.get("schema") == "agentos.infra-watchdog-status.v1" and type(at) in (int, float)
             and math.isfinite(at) and -5 <= now - at <= 15 * 60)
    observations = state.get("context", {}).get("core_stalls", {}).get("observations", {}) if fresh else {}
    result = {}
    for family in ("stalled_build", "driver_failure", "owner_wait", "queued_planning"):
        reading = observations.get(family) or {"status": "unavailable", "findings": []}
        # Age labels change on every tick, but do not constitute a new finding.
        evidence = {**reading, "findings": [{k: v for k, v in row.items() if k != "minutes"}
                                            for row in reading.get("findings", [])]}
        digest = content_digest(evidence)
        prior = service.graph.events_with_kind_prefix(kind_prefix="system_health.condition_recorded",
            payload_equals={"kind": "system_health.condition_recorded", "condition": family,
                            "source": "core-stall-monitors"}, creator="agentos", limit=1)
        if not prior or prior[0].payload.get("reading_digest") != digest:
            service.graph.put_node("Event", {"kind": "system_health.condition_recorded", "condition": family,
                "source": "core-stall-monitors", "observed_at": at if fresh else None,
                "reading": reading, "reading_digest": digest}, {"creator": "agentos"})
        result[family] = reading
    return result


def technical_outcome(graph, *, goal, episode_id, repository_identity, brain_epoch, now=None):
    """Project deployed product recovery, without accepting the owner's Goal."""
    return _technical_outcome(graph, goal=goal, episode_id=episode_id, repository_identity=repository_identity,
                              brain_epoch=brain_epoch, now=now)


def _technical_outcome(graph, *, goal, episode_id, repository_identity, brain_epoch, now=None, before_id=None):
    """The same evidence check now, or before a validated retained outcome witness."""
    from .brain_delegation import DelegationError
    from .brain_progress import _repair_grant, repair_episode_lineage
    from .goal_acceptance import _binding
    from .projections import canonical_mission_rows
    from .approval_binding import parse_time
    from .storage.database import StorageError
    from .storage.node_reads import iter_select, select
    result = {"status": "blocked", "episode_id": episode_id, "mission_id": None,
              "merge_commit": None, "deploy_receipt_id": None, "source_event_id": None,
              "blocker": "outcome_scope_unavailable"}
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now):
        return result
    with graph.database.read_snapshot(graph.scope):
        try:
            lineage = repair_episode_lineage(graph, goal=goal, episode_id=episode_id,
                repository_identity=repository_identity, brain_epoch=brain_epoch, before_id=before_id)
        except (DelegationError, StorageError) as exc:
            return {**result, "blocker": exc.code if isinstance(exc, DelegationError) else str(exc)}
        binding, merged = lineage["binding"], []
        for mission_id in lineage["mission_ids"]:
            rows = canonical_mission_rows(graph, mission_id=mission_id)
            if not rows or rows[0]["state"] != "MERGED":
                continue
            try:
                repo, commit = _binding(graph, mission_id)
            except (ValueError, KeyError):
                return {**result, "blocker": "canonical_merge_invalid"}
            run = rows[0]["run_id"]
            if (repo != binding["repo_root"] or not any(
                    node.payload.get("mission_id") == mission_id and node.payload.get("run_id") == run
                    for node in lineage["admissions"])):
                return {**result, "blocker": "canonical_run_not_admitted"}
            receipts = list(iter_select(graph, "Receipt", payload={"effect": "merge", "run": run, "sha": commit},
                                        provenance={"creator": "agentos"}, before=before_id))
            stamps = [parse_time(node.created_at) for node in receipts]
            if not stamps or any(stamp is None for stamp in stamps):
                return {**result, "blocker": "canonical_merge_time_invalid"}
            merged.append((mission_id, run, commit, min(stamp.timestamp() for stamp in stamps)))
        if not merged:
            return {**result, "status": "not_yet_merged", "blocker": "repair_not_merged"}
        if len(merged) != 1:
            return {**result, "blocker": "ambiguous_merged_repairs"}
        mission_id, run, commit, merged_at = merged[0]
        result.update(mission_id=mission_id, merge_commit=commit)
        try:
            _repair_grant(graph, goal=goal, mission=graph.require(mission_id),
                repository_identity=repository_identity, brain_epoch=brain_epoch,
                actor="operator-brain", before_id=before_id)
        except (DelegationError, StorageError) as exc:
            return {**result, "blocker": exc.code if isinstance(exc, DelegationError) else str(exc)}
        result.update(status="waiting_deployed_probe", mission_id=mission_id, merge_commit=commit,
                      blocker="fresh_healthy_probe_missing")
        # The latest reading must be healthy. An earlier healthy result cannot
        # hide a newer failure, unavailable probe, or deployment change.
        latest = select(graph, "Event", payload={"kind": PRODUCT_READING_KIND,
            "repository_identity": repository_identity, "project": str(graph.project)},
            provenance={"creator": PRODUCT_READING_PRODUCER}, limit=1, before=before_id)
        source = trusted_product_reading(graph, latest[0].id, project=str(graph.project),
            repository_identity=repository_identity, status="healthy", now=now) if latest else None
        if source is None:
            return result
        reading = source.payload["reading"]
        original = graph.require(binding["first_observation_id"]).payload["reading"]
        if (reading["definition"] != binding["definition"]
                or reading["target"]["base_url"] != original["target"]["base_url"]
                or reading["started_at"] < merged_at):
            return {**result, "blocker": "original_probe_mismatch"}
        result.update(source_event_id=source.id, blocker="deployment_proof_missing")
        deployed = []
        for receipt in iter_select(graph, "Receipt", payload={"effect": "deploy", "run": run, "merge_commit": commit},
                                   provenance={"creator": "agentos", "mission": mission_id}, before=before_id):
            if not any(node.id == mission_id for _, node in graph.neighbors(
                    receipt.id, edge_type="receipt_of", direction="out")):
                continue
            if _repair_deployment_matches(receipt, reading, merged_at):
                deployed.append(receipt)
        if len(deployed) != 1:
            return {**result, "status": "blocked" if deployed else "waiting_deployed_probe",
                    "blocker": "ambiguous_deployment_proof" if deployed else "deployment_proof_missing"}
        return {**result, "status": "technically_resolved_awaiting_owner", "blocker": None,
                "deploy_receipt_id": deployed[0].id}


def _repair_deployment_matches(receipt, reading, merged_at):
    """The release driver attributes ancestry; the probe binds that exact build."""
    from .approval_binding import parse_time
    payload, target = receipt.payload, reading["target"]
    health = payload.get("health")
    stamp = parse_time(receipt.created_at)
    if (not isinstance(health, dict) or stamp is None or stamp.timestamp() < merged_at
            or health.get("status") != "ready" or payload.get("deployed_commit") != target["commit"]
            or payload.get("candidate_sha") != target["commit"] or health.get("commit") != target["commit"]
            or health.get("image_digest") != target["image_digest"] or health.get("machine_id") != target["machine_id"]
            or type(health.get("observed_at")) not in (int, float) or not math.isfinite(health["observed_at"])
            or not merged_at <= health["observed_at"] <= reading["started_at"]):
        return False
    return health.get("tree") == target["tree"]


def _repair_release_attestation(service, repository_identity, target):
    """The existing owner's release record, read without running the deployer."""
    from .repo_identity import normalize_origin
    path = Path(service.state_root) / "continuous-deploy.json"
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r", encoding="utf-8") as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) & 0o022):
            raise ValueError("release_attestation_not_owner_controlled")
        state = json.loads(source.read(256 * 1024))
    release, remote = state.get("fly_core"), state.get("remote")
    if (type(state.get("schema")) is not int or state["schema"] != 1
            or not isinstance(release, dict) or not isinstance(remote, dict)
            or not isinstance(state.get("checkout"), str) or not Path(state["checkout"]).is_absolute()
            or normalize_origin(remote.get("url")) != repository_identity
            or type(release.get("proved_at")) not in (int, float) or not math.isfinite(release["proved_at"])):
        raise ValueError("release_attestation_malformed")
    if (state.get("deployed_commit") != target["commit"]
            or any(release.get(key) != target[field] for key, field in (
                ("deployed_commit", "commit"), ("image_digest", "image_digest"), ("machine_id", "machine_id")))):
        raise ValueError("release_attestation_mismatch")
    return state


def refresh_repair_deployment(service, *, goal, episode_id, repository_identity, brain_epoch, now=None):
    """Command phase: prove later deployment ancestry and retain its actual receipt."""
    from .approval_binding import parse_time
    from .live_proof import _includes_merge
    from .projections import canonical_mission_rows
    from .storage.deploy_state import record_receipts
    from .storage.node_reads import iter_select
    graph, started = service.graph, time.monotonic()
    arguments = {"goal": goal, "episode_id": episode_id, "repository_identity": repository_identity,
                 "brain_epoch": brain_epoch}
    if graph.database.transaction_active:
        return {"status": "blocked", "episode_id": episode_id, "blocker": "deployment_refresh_requires_command_phase"}
    when = time.time() if now is None else now
    before = technical_outcome(graph, **arguments, now=when)
    if (before["status"] != "waiting_deployed_probe" or before["blocker"] != "deployment_proof_missing"
            or before["source_event_id"] is None):
        return before
    source = graph.require(before["source_event_id"])
    reading = source.payload["reading"]
    try:
        attested = _repair_release_attestation(service, repository_identity, reading["target"])
    except OSError:
        return {**before, "status": "blocked", "blocker": "release_attestation_unreadable"}
    except (ValueError, TypeError, AttributeError) as exc:
        reason = str(exc) if str(exc) in {
            "release_attestation_not_owner_controlled", "release_attestation_mismatch"
        } else "release_attestation_malformed"
        if reason == "release_attestation_mismatch":
            return {**before, "blocker": reason}
        return {**before, "status": "blocked", "blocker": reason}
    release = attested["fly_core"]
    if release["proved_at"] > reading["started_at"]:
        return {**before, "blocker": "probe_predates_deployment"}
    # This is the only Git work. No sensing snapshot or workspace write lock
    # remains open while the existing canonical-ancestry helper runs.
    if not _includes_merge(graph, graph.require(before["mission_id"]), reading["target"]["commit"], attested["checkout"]):
        return {**before, "status": "blocked", "blocker": "deployed_merge_ancestry_unproven"}
    with graph.transaction():
        current = technical_outcome(graph, **arguments, now=when + time.monotonic() - started)
        if current != before:
            return current if current["status"] != "waiting_deployed_probe" else {
                **current, "blocker": "deployment_refresh_changed"}
        try:
            if _repair_release_attestation(service, repository_identity, reading["target"]) != attested:
                return {**current, "blocker": "deployment_refresh_changed"}
        except (OSError, ValueError, TypeError, AttributeError):
            return {**current, "blocker": "deployment_refresh_changed"}
        rows = canonical_mission_rows(graph, mission_id=before["mission_id"])
        run = rows[0]["run_id"]
        merges = list(iter_select(graph, "Receipt", payload={"effect": "merge", "sha": before["merge_commit"]}))
        # The existing receipt writer selects its merge by SHA. Refuse any
        # competing attribution before asking that writer to append evidence.
        if not merges or any(node.provenance.get("creator") != "agentos" or node.payload.get("run") != run
                             for node in merges):
            return {**current, "status": "blocked", "blocker": "deployment_attribution_ambiguous"}
        stamps = [parse_time(node.created_at) for node in merges]
        if any(stamp is None or stamp.timestamp() > release["proved_at"] for stamp in stamps):
            return {**current, "status": "blocked", "blocker": "deployment_predates_merge"}
        health = {"status": "ready", "commit": release["deployed_commit"], "tree": reading["target"]["tree"],
                  "image_digest": release["image_digest"], "machine_id": release["machine_id"],
                  "observed_at": release["proved_at"], "source": "core_release_attestation",
                  "product_reading": source.id}
        effect = record_receipts(graph, [before["merge_commit"]], reading["target"]["commit"], health)
        after = technical_outcome(graph, **arguments, now=when + time.monotonic() - started)
        if after["status"] != "technically_resolved_awaiting_owner":
            return {**after, "status": "blocked", "blocker": "deployment_receipt_not_retained",
                    "receipt_effect": effect}
        return {**after, "receipt_effect": effect}


def _repair_outcome_evidence(graph, lineage, outcome, *, before_id=None):
    from .projections import canonical_mission_rows
    from .storage.node_reads import iter_select
    binding = lineage["binding"]
    run = canonical_mission_rows(graph, mission_id=outcome["mission_id"])[0]["run_id"]
    merges = iter_select(graph, "Receipt", payload={"effect": "merge", "run": run, "sha": outcome["merge_commit"]},
                         provenance={"creator": "agentos"}, before=before_id)
    identities = {binding["standing_intent_id"], binding["first_observation_id"], outcome["mission_id"], run,
                  outcome["source_event_id"], outcome["deploy_receipt_id"],
                  *(node.id for node in lineage["admissions"]),
                  *(node.payload["episode_event_id"] for node in lineage["admissions"]), *(node.id for node in merges)}
    return {identity: graph.require(identity).digest for identity in sorted(identities)}


def _validated_repair_outcome(graph, node, repository_identity, brain_epoch):
    """Replay the original evidence at its witness, never at the current poll."""
    from .approval_binding import parse_time
    from .brain_delegation import DelegationError
    from .brain_progress import repair_episode_lineage
    from .graph import GraphError
    from .storage.database import StorageError
    from .storage.node_reads import publication_positions
    try:
        payload = node.payload
        stamp = parse_time(node.created_at)
        if (node.type != "Event" or node.provenance.get("creator") != PRODUCT_READING_PRODUCER
                or set(payload) != {"kind", "schema", "binding", "outcome", "evidence", "observed_at"}
                or payload["kind"] != REPAIR_OUTCOME_KIND or payload["schema"] != REPAIR_OUTCOME_SCHEMA
                or not isinstance(payload["binding"], dict) or not isinstance(payload["evidence"], dict)
                or type(payload["observed_at"]) not in (int, float) or not math.isfinite(payload["observed_at"])
                or stamp is None or abs(stamp.timestamp() - payload["observed_at"]) > 5):
            return None
        binding = payload["binding"]
        goal = graph.require(binding["standing_intent_id"])
        lineage = repair_episode_lineage(graph, goal=goal, episode_id=binding["episode_id"],
            repository_identity=repository_identity, brain_epoch=brain_epoch, before_id=node.id)
        if binding != lineage["binding"]:
            return None
        outcome = _technical_outcome(graph, goal=goal, episode_id=binding["episode_id"],
            repository_identity=repository_identity, brain_epoch=brain_epoch,
            now=payload["observed_at"], before_id=node.id)
        if outcome["status"] != "technically_resolved_awaiting_owner" or outcome != payload["outcome"]:
            return None
        evidence = _repair_outcome_evidence(graph, lineage, outcome, before_id=node.id)
        if (evidence != payload["evidence"] or set(evidence) != {other.id for _, other in graph.neighbors(
                node.id, edge_type="derived_from", direction="out")}):
            return None
        positions = publication_positions(graph, [node.id, *evidence])
        if (set(positions) != {node.id, *evidence}
                or any(positions[identity] >= positions[node.id] for identity in evidence)):
            return None
        return node
    except (DelegationError, StorageError, GraphError, KeyError, TypeError, ValueError):
        return None


def retain_repair_outcome(service, *, goal, episode_id, repository_identity, brain_epoch, now=None):
    """Command phase: one durable resolved witness, separate from owner acceptance."""
    from .brain_progress import repair_episode_lineage
    from .storage.node_reads import iter_select
    graph = service.graph
    if graph.database.transaction_active:
        return {"status": "blocked", "blocker": "repair_outcome_requires_command_phase"}
    when = time.time() if now is None else now
    if type(when) not in (int, float) or not math.isfinite(when) or abs(time.time() - when) > 5:
        return {"status": "blocked", "blocker": "repair_outcome_clock_invalid"}
    arguments = {"goal": goal, "episode_id": episode_id, "repository_identity": repository_identity,
                 "brain_epoch": brain_epoch}
    with graph.transaction() as tx:
        when = time.time() if now is None else now
        outcome = technical_outcome(graph, **arguments, now=when)
        if outcome["status"] != "technically_resolved_awaiting_owner":
            return outcome
        prior = list(iter_select(graph, "Event", payload={"kind": REPAIR_OUTCOME_KIND,
            "binding.episode_id": episode_id}, provenance={"creator": PRODUCT_READING_PRODUCER}))
        if prior:
            valid = _validated_repair_outcome(graph, prior[0], repository_identity, brain_epoch) if len(prior) == 1 else None
            return ({**outcome, "event_id": valid.id} if valid else
                    {**outcome, "status": "blocked", "blocker": "repair_outcome_invalid"})
        lineage = repair_episode_lineage(graph, **arguments)
        evidence = _repair_outcome_evidence(graph, lineage, outcome)
        node = tx.put_node("Event", {"kind": REPAIR_OUTCOME_KIND, "schema": REPAIR_OUTCOME_SCHEMA,
            "binding": lineage["binding"], "outcome": outcome, "evidence": evidence, "observed_at": when},
            {"creator": PRODUCT_READING_PRODUCER})
        for identity in evidence:
            tx.put_edge(node.id, identity, "derived_from")
        return {**outcome, "event_id": node.id}


def validate_repair_recurrence(graph, prior_episode_id, first_observation_id, goal,
                               repository_identity, brain_epoch, *, before_id=None):
    """A later failed anchor may recur only after a fully retained technical resolution."""
    from . import brain_delegation as delegation
    from .approval_binding import parse_time
    from .graph import GraphError
    from .storage.database import StorageError
    from .storage.node_reads import iter_select, publication_positions
    if (not isinstance(prior_episode_id, str)
            or not isinstance(first_observation_id, str) or goal is None
            or before_id is not None and not isinstance(before_id, str)):
        return None
    try:
        with graph.database.read_snapshot(graph.scope):
            current = graph.require(goal.id)
            if not delegation._goal_identity(current, brain_epoch=brain_epoch, actor="operator-brain"):
                return None
            active = (delegation._goal_active_before(graph, current, before_id=before_id, brain_epoch=brain_epoch,
                        actor="operator-brain") if before_id else delegation._active_goal(
                        graph, current, brain_epoch=brain_epoch, actor="operator-brain"))
            if current.digest != goal.digest or not active:
                return None
            prior = list(iter_select(graph, "Event", payload={"kind": REPAIR_OUTCOME_KIND,
                "binding.episode_id": prior_episode_id}, provenance={"creator": PRODUCT_READING_PRODUCER}, before=before_id))
            first = graph.get(first_observation_id)
            if len(prior) != 1 or first is None:
                return None
            identities = [prior[0].id, first.id, *([before_id] if before_id else [])]
            positions = publication_positions(graph, identities)
            if (set(positions) != set(identities) or positions[prior[0].id] >= positions[first.id]
                    or before_id and positions[first.id] >= positions[before_id]):
                return None
            # Establish decreasing publication order before replaying a prior
            # outcome, so malformed recurrence links cannot recurse in a cycle.
            witness = _validated_repair_outcome(graph, prior[0], repository_identity, brain_epoch)
            stamp = parse_time(first.created_at) if first is not None else None
            source = trusted_product_reading(graph, first_observation_id, project=str(graph.project),
                repository_identity=repository_identity, now=stamp.timestamp()) if stamp else None
            if (witness is None or source is None
                    or source.payload["reading"]["started_at"] <= witness.payload["observed_at"]):
                return None
            binding = delegation.monitor_episode_binding(graph, current, source.id,
                repository_identity=repository_identity, brain_epoch=brain_epoch, now=stamp.timestamp())
            if binding["monitor_key"] != witness.payload["binding"]["monitor_key"]:
                return None
            return witness
    except (delegation.DelegationError, StorageError, GraphError, KeyError, TypeError, ValueError):
        return None


def _module_names(value: object) -> list[str]:
    return [item for item in (value or []) if isinstance(item, str)] if isinstance(value, list) else []


def deploy_gate_episode(state_root: Path) -> tuple[str, dict] | None:
    """The red candidate recorded by the deploy driver, or None when green."""
    failure = (_read_json(Path(state_root) / "continuous-deploy.json") or {}).get("failed_candidate")
    if (not isinstance(failure, dict) or not isinstance(failure.get("commit"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", failure["commit"])
            or not isinstance(failure.get("failed_at"), (int, float))):
        return None
    return failure["commit"], {
        "commit": failure["commit"], "failed_at": failure["failed_at"],
        "failed_modules": _module_names(failure.get("failed_modules")),
        "wedged_modules": _module_names(failure.get("wedged_modules")),
        "detail": str(failure.get("detail") or "")[-DETAIL_LIMIT:],
        "flake_rerun": isinstance(failure.get("flake_rerun"), dict),
    }


def heartbeat_episode(state_root: Path, now: float) -> tuple[str, dict] | None:
    """The stale or absent worker heartbeat, or None when it is fresh."""
    from .worker import HEARTBEAT_FRESH_SECONDS, heartbeat_path
    beat = _read_json(heartbeat_path(state_root)) or {}
    at = beat.get("at")
    if not isinstance(at, (int, float)):
        return "absent", {"last_beat_at": None, "age_seconds": None, "pid": None, "canaries_ready": None}
    age = now - at
    if age <= HEARTBEAT_FRESH_SECONDS:
        return None
    return str(int(at)), {"last_beat_at": at, "age_seconds": int(age), "pid": beat.get("pid"),
                          "worker_started_at": beat.get("worker_started_at"),
                          "canaries_ready": beat.get("canaries_ready")}


def _age_label(seconds: int) -> str:
    hours, rest = divmod(max(0, int(seconds)), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m {secs}s" if minutes else f"{secs}s"


def deploy_gate_card(state_root: Path, episode: str, facts: dict) -> dict:
    short = facts["commit"][:12]
    modules = facts["failed_modules"] or facts["wedged_modules"]
    named = ", ".join(modules[:8]) + (" and more" if len(modules) > 8 else "")
    shape = ("wedged" if not facts["failed_modules"] and facts["wedged_modules"] else "red")
    what = (f"{shape} in {named}" if modules else "red with no module verdict recorded")
    rerun = " The one flake re-gate of the identical tree was used." if facts["flake_rerun"] else ""
    evidence = Path(state_root) / "verification-evidence" / "deploy"
    return {
        "kind": DEPLOY_GATE_RED, "episode": episode,
        "title": f"Deploy gate red at {short}",
        "why_now": (f"The continuous-deploy gate is {what} for candidate {short}.{rerun} "
                    "Deploys stay parked until a new commit lands; acknowledging never re-gates. "
                    f"Gate log: {Path(state_root) / 'logs' / 'continuous-deploy.log'}."
                    + (f" Detail: {facts['detail']}" if facts["detail"] else "")),
        "options": ["acknowledge"],
        "default": "deploys stay parked; the next commit is gated on its own",
        "consequence_if_ignored": "nothing new reaches the live service until a fixing commit lands",
        "recovery_action": None,
        "no_action_reason": "a red module needs a code fix; re-gating the same tree is not a recovery",
        "commit": facts["commit"], "failed_at": facts["failed_at"],
        "failed_modules": facts["failed_modules"], "wedged_modules": facts["wedged_modules"],
        "gate_log": str(Path(state_root) / "logs" / "continuous-deploy.log"),
        "gate_verdict": str(evidence / f"{facts['commit']}.verdict.json"),
        "gate_receipt": str(evidence / f"{facts['commit']}.json"),
    }


def heartbeat_card(state_root: Path, episode: str, facts: dict) -> dict:
    age = facts["age_seconds"]
    seen = (f"last beat {_age_label(age)} ago from worker pid {facts['pid']}" if age is not None
            else "no worker heartbeat has ever been written")
    return {
        "kind": WORKER_HEARTBEAT_STALE, "episode": episode,
        "title": "Worker heartbeat dead",
        "why_now": (f"The worker plane stopped beating: {seen}. Admission is fail-closed, so no build "
                    "starts and no canary refreshes until it returns. The serve process respawns an "
                    "exited worker with backoff; a beat that does not return means the worker is hung. "
                    f"Serve log: {Path(state_root) / 'logs' / 'agentos-serve.log'}; run `agent-os doctor`."),
        "options": ["acknowledge"],
        "default": "admission stays fail-closed until the heartbeat returns",
        "consequence_if_ignored": "queued builds wait and engine health goes unobserved",
        "recovery_action": None,
        "no_action_reason": ("the serve process already respawns an exited worker; a hung worker "
                             "needs a person to read the serve log before anything is killed"),
        "serve_log": str(Path(state_root) / "logs" / "agentos-serve.log"),
        **{key: facts.get(key) for key in ("last_beat_at", "age_seconds", "pid", "worker_started_at",
                                            "canaries_ready")},
    }


def normalize_action(action: object) -> dict | None:
    """One recovery action a card may offer: a registered name, a one-line
    summary and JSON arguments, bound by a digest; None when there is none."""
    if action is None:
        return None
    if not isinstance(action, dict):
        raise ValueError("recovery_action must be an object")
    name = str(action.get("name") or "")
    if name not in RECOVERY_ACTIONS:
        raise ValueError(f"recovery_action.name must be one of {sorted(RECOVERY_ACTIONS)}")
    args = action.get("args") or {}
    if not isinstance(args, dict):
        raise ValueError("recovery_action.args must be an object")
    summary = str(action.get("summary") or "").strip()
    if not summary:
        raise ValueError("recovery_action.summary is required")
    normalized = {"name": name, "summary": summary[:400], "args": json.loads(json.dumps(args, sort_keys=True))}
    from .ids import content_digest
    return {**normalized, "digest": content_digest(normalized)}


def attention_card(state_root: Path, episode: str, facts: dict) -> dict:
    """An out-of-process pager's condition (the infra watchdog) as one card.

    The card names the recovery action the system would take when one
    exists and offers to approve it; otherwise it says why no automatic
    action is safe.
    """
    source = str(facts.get("source") or "operator")
    action = normalize_action(facts.get("recovery_action"))
    stated = str(facts.get("no_action_reason") or "").strip()
    reason = stated or "no safe automatic action is known for this condition"
    return {
        "kind": OPERATOR_ATTENTION, "episode": episode, "source": source,
        "title": str(facts.get("title") or f"{source}: {episode}")[:120],
        "why_now": str(facts.get("message") or "")[:1200]
                   + (f" Recovery action on approval: {action['summary']}" if action
                      else f" No automatic action: {stated}" if stated else ""),
        "options": ["acknowledge", APPROVE_ACTION] if action else ["acknowledge"],
        "default": "the condition stays open until it clears or you acknowledge it",
        "consequence_if_ignored": "the pager withdraws this card when the condition clears",
        "recovery_action": action,
        "no_action_reason": None if action else reason,
    }


def approve_action(service, *, decision, choice: str, approver: str) -> dict:
    """Run exactly the action the card recorded, once, and record the effect."""
    from .errors import ServiceError
    if choice != APPROVE_ACTION:
        raise ServiceError("decision.choice_invalid", {"choice": choice, "options": [APPROVE_ACTION]})
    recorded = decision.payload.get("recovery_action")
    expected = normalize_action({key: recorded.get(key) for key in ("name", "summary", "args")}
                                if isinstance(recorded, dict) else None)
    if expected is None or APPROVE_ACTION not in (decision.payload.get("options") or []):
        raise ServiceError("system_health.no_recovery_action", decision.id)
    if expected["digest"] != recorded.get("digest"):
        raise ServiceError("system_health.action_digest_mismatch", decision.id)
    graph = service.graph
    answer = graph.put_node("Answer", {"choice": APPROVE_ACTION, "approver": approver,
                                       "action_digest": expected["digest"]}, {"creator": approver})
    graph.put_edge(answer.id, decision.id, "answers")
    approved = graph.put_node("Event", {"kind": ACTION_APPROVED_EVENT, "at": time.time(),
        "decision_id": decision.id, "episode": decision.payload.get("episode"), "approver": approver,
        "action": expected}, {"creator": approver})
    graph.put_edge(decision.id, approved.id, "produced")
    module_name, _, attribute = RECOVERY_ACTIONS[expected["name"]].partition(":")
    import importlib
    runner = getattr(importlib.import_module(module_name), attribute)
    try:
        effect = runner(service, dict(expected["args"]))
        outcome = {"outcome": "applied", "effect": effect}
    except Exception as error:
        outcome = {"outcome": "failed", "error": f"{type(error).__name__}: {error}"[:300]}
    applied = graph.put_node("Event", {"kind": ACTION_APPLIED_EVENT, "at": time.time(),
        "decision_id": decision.id, "episode": decision.payload.get("episode"), "approver": approver,
        "action": expected, **outcome}, {"creator": "agentos"})
    graph.put_edge(decision.id, applied.id, "produced")
    if outcome["outcome"] == "failed":
        raise ServiceError("system_health.action_failed", outcome["error"])
    return {"decision_id": decision.id, "choice": APPROVE_ACTION, "action": expected["name"],
            "effect": outcome["effect"], "event": applied.id}


CARDS = {DEPLOY_GATE_RED: deploy_gate_card, WORKER_HEARTBEAT_STALE: heartbeat_card,
         OPERATOR_ATTENTION: attention_card}


#: Findings about Build progress, which the Operator Brain follows and the
#: infra status shows. While the Brain runs in the autonomous decision mode
#: Agent OS records them instead of paging the owner (owner direction
#: 2026-11-05: "there are way too many interruptions").
BRAIN_WATCHED_CONDITIONS = ("owner_wait", "stalled_build", "driver_failure", "queued_planning", "failed_planning_job",
                            "stranded_planning", "empty_runway", "verification_overrun")


def recorded_only(condition: str) -> bool:
    from .brain_delegation import brain_follows_up
    return brain_follows_up() and any(
        condition == name or condition.startswith(name + ".") for name in BRAIN_WATCHED_CONDITIONS)


def page_condition(service, condition: str, *, cleared: bool = False, episode: str | None = None,
                   **facts) -> dict:
    """Raise one operator_attention card per condition episode, or withdraw them when the condition clears.

    Without ``episode`` the condition itself is the episode. A pager that
    names episodes gets a new card when a cleared condition trips again."""
    if not CONDITION_PATTERN.fullmatch(condition):
        raise ValueError("condition must match [A-Za-z0-9_.-]{1,64}")
    if episode is not None and not CONDITION_PATTERN.fullmatch(episode):
        raise ValueError("episode must match [A-Za-z0-9_.-]{1,64}")
    if cleared:
        withdrawn = 0
        matching = [decision for decision in cards(service.graph, OPERATOR_ATTENTION)
                    if str(decision.payload.get("episode") or "") == condition
                    or str(decision.payload.get("episode") or "").startswith(condition + "@")]
        for decision in unanswered(service.graph, matching):
            withdraw(service.graph, decision, "recovered: the condition cleared")
            withdrawn += 1
        return {"status": "clear", "condition": condition, "withdrawn": withdrawn}
    key = condition if episode is None else f"{condition}@{episode}"
    if recorded_only(condition):
        event = service.graph.put_node("Event", {
            "kind": "system_health.condition_recorded", "condition": condition, "episode": key,
            "message": str(facts.get("message") or "")[:2000], "source": facts.get("source"),
        }, {"creator": "agentos"})
        return {"status": "recorded", "condition": condition, "event": event.id}
    decision = raise_card(service, OPERATOR_ATTENTION, key, facts)
    if not answered(service.graph, decision):
        service.notifier.notify(decision)
    return {"status": "paged", "condition": condition, "decision": decision.id}


PUSH_RETRY_SECONDS = 300
_OUTAGE_WORKERS = {}


def _push_accepted(receipt) -> bool:
    """APNs accepted the request for at least one registered device."""
    result = receipt.payload.get("result")
    succeeded = result.get("succeeded") if isinstance(result, dict) else None
    return (receipt.payload.get("effect") == "notification" and type(succeeded) is int and succeeded > 0)


def deliver_condition(service, condition: str, *, episode: str | None, now: float, wait_seconds: float = 10.0,
                      **facts) -> dict:
    """Page without Serve: the episode's durable card, then one APNs request for it.

    Uses the existing card, schedule, attempt, dispatch and outcome records.
    ``push`` is "accepted" only when APNs accepted a request for a registered
    device, "answered" once the owner answered the card, and otherwise
    "pending": no channel, zero devices, a rejected or unfinished request;
    "recorded" when the autonomous decision mode records the finding instead.
    A lost acknowledgement may repeat the push for this card, never the card.
    """
    graph, notifier = service.graph, service.notifier
    paged = page_condition(service, condition, episode=episode, **facts)
    if paged["status"] == "recorded":
        return {"card": None, "push": "recorded", "detail": "the Operator Brain watches this finding"}
    decision = graph.require(paged["decision"])
    result = {"card": decision.id, "push": "pending"}
    if answered(graph, decision):
        return {**result, "push": "answered"}
    channels = notifier._immediate_channels()
    if not channels:
        return {**result, "detail": "no notification channel is configured"}
    channel = channels[0]
    worker_key = (graph.scope.workspace, graph.project, channel.channel_id)
    previous = _OUTAGE_WORKERS.get(worker_key)
    if previous is not None:
        if previous._thread.is_alive():
            return {**result, "detail": "the previous APNs request is still running"}
        del _OUTAGE_WORKERS[worker_key]
    receipts = [node for _, node in graph.neighbors(decision.id, edge_type="receipt_of", direction="in")
                if node.payload.get("channel") == channel.channel_id]
    if any(_push_accepted(node) for node in receipts):
        return {**result, "push": "accepted"}
    schedule = next((node for node in receipts if node.payload.get("effect") == "decision_push_scheduled"), None)
    if schedule is None:
        return {**result, "detail": "the notification rules did not schedule an immediate push"}
    tried = [node.payload.get("attempted_at") for node in receipts
             if node.payload.get("effect") == "notification_attempt"]
    if any(isinstance(at, (int, float)) and 0 <= now - at < PUSH_RETRY_SECONDS for at in tried):
        return {**result, "detail": "an APNs request for this card was attempted recently"}
    from .storage.database import StorageError
    from .storage.delivery_attempts import epoch
    from .storage.notification_schedules import deliver_job
    with graph.transaction() as tx:
        if epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        attempt = tx.put_node("Receipt", {"effect": "notification_attempt", "channel": channel.channel_id,
            "decision": decision.id, "title": decision.payload.get("title"), "schedule_receipt_id": schedule.id,
            "attempted_at": now, "recovery_epoch": notifier._notification_epoch}, {"creator": "agentos"})
        tx.put_edge(attempt.id, decision.id, "receipt_of")
    deliver_job(notifier, channel, attempt, decision, now)
    worker = notifier._delivery_workers.get(channel.channel_id)
    unfinished = notifier.close(timeout_seconds=wait_seconds)
    if worker is not None and channel.channel_id in unfinished:
        _OUTAGE_WORKERS[worker_key] = worker
    outcome = next((node for _, node in graph.neighbors(decision.id, edge_type="receipt_of", direction="in")
                    if node.payload.get("effect") == "notification"
                    and node.payload.get("attempt_receipt_id") == attempt.id), None)
    if outcome is None:
        return {**result, "detail": "the APNs request has no recorded outcome"}
    if _push_accepted(outcome):
        return {**result, "push": "accepted"}
    return {**result, "detail": "APNs accepted no request for a registered device"}


def http_post(request, service, _parsed, _match) -> None:
    """POST /api/agent/v1/attention: {condition, message, title?, source?, state?, episode?,
    recovery_action? {name, summary, args}, no_action_reason?}."""
    ctx = request._post_ctx
    body = ctx.body
    condition = str(body.get("condition") or "")
    if not CONDITION_PATTERN.fullmatch(condition):
        raise ValueError("condition must match [A-Za-z0-9_.-]{1,64}")
    state = str(body.get("state") or "tripped")
    if state not in ("tripped", "cleared"):
        raise ValueError("state must be tripped or cleared")
    if state == "tripped" and not str(body.get("message") or "").strip():
        raise ValueError("message is required")
    if state == "tripped":
        normalize_action(body.get("recovery_action"))
    ctx.result = page_condition(
        service, condition, cleared=state == "cleared",
        episode=str(body["episode"]) if state == "tripped" and body.get("episode") is not None else None,
        message=body.get("message"),
        title=body.get("title"), source=body.get("source") or ctx.actor,
        recovery_action=body.get("recovery_action"), no_action_reason=body.get("no_action_reason"))


def cards(graph, kind: str) -> list:
    """Recent Decisions of one kind, newest first, answered or not."""
    from .storage.system_health_cards import recent
    return recent(graph, kind, CARD_SCAN_LIMIT)


def answered(graph, decision) -> bool:
    return bool(graph.neighbors(decision.id, edge_type="answers", direction="in"))


def unanswered(graph, decisions) -> list:
    """The Decisions with no Answer, read in one statement for all of them.

    The 30 s sweep asked once per card for up to 200 cards of each kind, so
    long-answered cards cost about 13 neighbor reads a second while idle
    (2026-11-26 serve thread dumps).
    """
    from .storage.read_batch import batch, prefetch_neighbors
    decisions = list(decisions)
    with batch(graph):
        prefetch_neighbors(graph, decisions, "answers", ("in",))
        return [decision for decision in decisions if not answered(graph, decision)]


def withdraw(graph, decision, reason: str) -> None:
    answer = graph.put_node("Answer", {"choice": "withdrawn", "reason": reason, "approver": "agentos"},
                            {"creator": "agentos"})
    graph.put_edge(answer.id, decision.id, "answers")


def raise_card(service, kind: str, episode: str, facts: dict):
    """The Decision for this episode: the existing one, or a newly written one."""
    from .storage.system_health_cards import retain
    payload = CARDS[kind](service.state_root, episode, facts)
    return retain(service.graph, payload)


class SystemHealthPager:
    """Serve-side observer. Sweeps at most every ``interval`` seconds."""

    def __init__(self, service, *, started_at: float | None = None, interval: float = SWEEP_INTERVAL_SECONDS):
        self.service = service
        self.started_at = time.time() if started_at is None else float(started_at)
        self.interval = float(interval)
        self._last_sweep: float | None = None
        self._stale_seen: tuple[str, float] | None = None

    def sweep(self, now: float | None = None) -> dict | None:
        now = time.time() if now is None else float(now)
        if self._last_sweep is not None and now - self._last_sweep < self.interval:
            return None
        self._last_sweep = now
        summary = {}
        for kind, observe in ((DEPLOY_GATE_RED, self._deploy_gate), (WORKER_HEARTBEAT_STALE, self._heartbeat)):
            try:
                summary[kind] = self._reconcile(kind, observe(now))
            except Exception as exc:  # the supervisor loop must outlive a storage hiccup
                summary[kind] = {"status": "degraded", "error": f"{type(exc).__name__}: {exc}"[:200]}
                _log.warning("system health sweep degraded for %s: %s", kind, summary[kind]["error"])
        try:
            summary["core_stalls"] = retain_core_stall_findings(self.service, now=now)
        except Exception as exc:
            summary["core_stalls"] = {"status": "unavailable", "error": type(exc).__name__}
        try:
            summary["product_readings"] = retain_product_readings(self.service, now=now)
        except Exception as exc:
            summary["product_readings"] = {"status": "degraded", "error": type(exc).__name__}
        try:  # the core's process log signals: the watchdog pages, this keeps the evidence
            from .log_signals import retain_signals
            summary["log_signals"] = retain_signals(self.service.graph, self.service.state_root)
        except Exception as exc:
            summary["log_signals"] = {"status": "degraded", "error": type(exc).__name__}
        try:
            from .slowdown_ideas import sweep
            summary["slowdown_ideas"] = sweep(self.service, now=now)
        except Exception as exc:
            summary["slowdown_ideas"] = {"status": "degraded", "error": type(exc).__name__}
        try:  # automatic Ideas close once their reason is gone (agentos/backlog_closers.py)
            from .backlog_closers import sweep as close_backlog
            summary["backlog_closers"] = close_backlog(self.service, now=now)
        except Exception as exc:
            summary["backlog_closers"] = {"status": "degraded", "error": type(exc).__name__}
        self._stamp(now, summary)
        return summary

    def _stamp(self, now: float, summary: dict) -> None:
        """Durable proof the sweep ran (the monitor registry audits it)."""
        try:
            path = Path(self.service.state_root) / SWEEP_STAMP
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"at": now, "summary": summary}, sort_keys=True), encoding="utf-8")
            temporary.replace(path)
        except Exception:
            _log.debug("system health sweep stamp was not written", exc_info=True)

    def _deploy_gate(self, now: float):
        return deploy_gate_episode(self.service.state_root)

    def _heartbeat(self, now: float):
        """A stale beat counts only when seen on two sweeps and the serve process is past its own start."""
        from .worker import HEARTBEAT_FRESH_SECONDS
        observed = heartbeat_episode(self.service.state_root, now)
        if observed is None or now - self.started_at < HEARTBEAT_FRESH_SECONDS:
            self._stale_seen = None
            return None
        if self._stale_seen is None or self._stale_seen[0] != observed[0]:
            self._stale_seen = (observed[0], now)
            return None
        return observed if now - self._stale_seen[1] >= self.interval else None

    def _reconcile(self, kind: str, observed: tuple[str, dict] | None) -> dict:
        episode = observed[0] if observed else None
        withdrawn = 0
        stale = [decision for decision in cards(self.service.graph, kind) if decision.payload.get("episode") != episode]
        for decision in unanswered(self.service.graph, stale):
            withdraw(self.service.graph, decision,
                     "recovered: the condition cleared" if episode is None else f"superseded by episode {episode}")
            withdrawn += 1
        if observed is None:
            return {"status": "clear", "withdrawn": withdrawn}
        decision = raise_card(self.service, kind, episode, observed[1])
        if not answered(self.service.graph, decision):
            self.service.notifier.notify(decision)
        return {"status": "paged", "decision": decision.id, "episode": episode, "withdrawn": withdrawn}
