#!/usr/bin/env python3
"""Seed and verify graph-authoritative Brain continuity across providers.

This tool never changes policy. ``seed`` appends one inert Memory marker and
uses the ordinary Brain API to create an exact assignment, one turn per role,
an Operator branch, and a pending authorization. It then snapshots their graph
identities. ``verify`` re-opens the graph after a model/provider switch or
service restart and proves that every snapshotted identity and value remains.
``cleanup`` rejects only the drill authorization, completes only the drill
assignment, and supersedes its temporary Memory with an honest retirement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.brain_continuity import (
    BrainContinuityError, assert_snapshot_preserved, graph_snapshot,
)
from agentos.graph import Graph
from agentos.paths import state_root


DEFAULT_API = "http://127.0.0.1:4747/api/agent/v1"


class APIError(RuntimeError):
    pass


class AgentAPI:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def request(
        self, path: str, *, body: dict | None = None,
        idempotency_key: str | None = None,
    ) -> object:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.token}"}
        if body is not None:
            headers.update({
                "Content-Type": "application/json",
                "Idempotency-Key": (
                    idempotency_key
                    or "brain-continuity-" + secrets.token_hex(12)),
            })
        request = urllib.request.Request(
            self.base + path, data=data,
            method="POST" if body is not None else "GET", headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise APIError(f"Agent API request failed: {path}: {exc}") from exc


def _token(root: Path) -> str:
    value = os.environ.get("AGENTOS_AGENT_TOKEN", "").strip()
    if value:
        return value
    try:
        return (root / "agent-token").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise APIError(f"cannot read Agent API token: {exc}") from exc


def _open_graph(root: Path):
    from agentos.storage.runtime import open_graph
    return open_graph(root)


def _read_manifest(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("version") != 2:
        raise APIError("continuity manifest has an unsupported version")
    return value


def _write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + secrets.token_hex(6))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _open_decisions(api: AgentAPI) -> list[dict]:
    value = api.request("/decisions")
    if not isinstance(value, list):
        raise APIError("Agent API returned an invalid decision collection")
    return [row for row in value if isinstance(row, dict)]


def _continuity_authorization(
    entries: list[dict], marker: str,
) -> dict | None:
    """Find the exact pending marker proposal without inventing branch data."""
    expected = f"CONTINUITY-PROPOSAL {marker}"
    return next((
        entry for entry in entries
        if entry.get("kind") == "authorization"
        and entry.get("answered") is False
        and entry.get("action") == "submit_idea"
        # The public thread projection deliberately omits raw action targets.
        # The unique marker locates the card; raw graph validation below binds
        # its exact target and derivation before the snapshot is accepted.
        and expected in str(entry.get("text") or "")
    ), None)


def _authorization_is_derived_from(
    graph: Graph, authorization_id: str, steer_id: str, marker: str,
) -> bool:
    authorization = graph.require(authorization_id)
    if (authorization.payload.get("action") != "submit_idea"
            or (authorization.payload.get("target") or {}).get("text")
            != f"CONTINUITY-PROPOSAL {marker}"):
        return False
    decision_event_id = str(
        authorization.payload.get("decision_event_id") or "")
    if not decision_event_id:
        return False
    return any(
        neighbor.id == steer_id
        for _edge, neighbor in graph.neighbors(
            decision_event_id, edge_type="derived_from", direction="out")
    )


def _assert_seed_preflight(status: object, decisions: list[dict]) -> dict:
    if not isinstance(status, dict) or status.get("enabled") is not True:
        raise APIError("Brain must be enabled before seeding the drill")
    roles = status.get("roles") or {}
    if any((roles.get(role) or {}).get("error")
           for role in ("assistant", "operator")):
        raise APIError("Brain role status is not healthy")
    operator = roles.get("operator") or {}
    goal = operator.get("goal") or operator.get("standing_intent")
    if isinstance(goal, dict) and goal.get("status") != "completed":
        raise APIError(
            "continuity drill refuses to replace an active or paused Operator "
            f"assignment: {goal.get('id')}")
    busy = {
        "active_build_count": int(operator.get("active_build_count") or 0),
        "queued_follow_up_count": int(operator.get("queued_follow_up_count") or 0),
        "queued_steer_count": int(operator.get("queued_steer_count") or 0),
    }
    if any(busy.values()):
        raise APIError(f"continuity drill requires an idle Operator: {busy}")
    if decisions:
        raise APIError(
            "continuity drill requires an empty Needs You queue; found "
            + ", ".join(str(row.get("decision_id") or row.get("id"))
                        for row in decisions))
    return roles


def _checkpoint(
    manifest: dict, path: Path, phase: str, **seed_ids: str,
) -> None:
    manifest["phase"] = phase
    manifest.setdefault("seed_ids", {}).update({
        key: value for key, value in seed_ids.items() if value})
    _write_manifest(path, manifest)


def seed(args: argparse.Namespace) -> int:
    root = Path(args.state_root).expanduser().resolve()
    api = AgentAPI(args.api, _token(root))
    destination = Path(args.manifest).expanduser().resolve()
    repo_root = str(Path(args.repo_root).resolve())
    marker = args.marker
    key_prefix = (
        "brain-continuity-"
        + hashlib.sha256(marker.encode("utf-8")).hexdigest()[:24])
    status = api.request("/brain/status")
    if destination.exists():
        manifest = _read_manifest(destination)
        if (manifest.get("marker") != marker
                or manifest.get("repo_root") != repo_root):
            raise APIError(
                "existing manifest belongs to a different marker or repository")
        roles = (status or {}).get("roles") if isinstance(status, dict) else {}
        goal_id = (manifest.get("seed_ids") or {}).get("standing_intent_id")
        current = ((roles or {}).get("operator") or {}).get("goal")
        if goal_id and (not isinstance(current, dict)
                        or current.get("id") != goal_id):
            raise APIError(
                "interrupted drill no longer owns the Operator assignment; "
                "run cleanup instead of resuming seed")
        if not goal_id:
            roles = _assert_seed_preflight(status, _open_decisions(api))
    else:
        roles = _assert_seed_preflight(status, _open_decisions(api))
        manifest = {
            "version": 2, "phase": "preflight", "marker": marker,
            "repo_root": repo_root, "seed_ids": {}, "cleanup": {},
            "source": {
                "transport": (roles.get("operator") or {}).get("transport"),
                "model": (roles.get("operator") or {}).get("model"),
            },
        }
        _write_manifest(destination, manifest)

    memory = api.request("/memories", body={
        "statement": marker, "repo_root": repo_root, "kind": "constraint",
        "detail": "Provider-switch continuity drill marker",
        "tags": ["operator-brain", "provider-continuity-drill"],
    }, idempotency_key=key_prefix + "-memory")
    if not isinstance(memory, dict) or not memory.get("id"):
        raise APIError("record_memory returned no graph identity")
    _checkpoint(
        manifest, destination, "memory_recorded", memory_id=str(memory["id"]))

    goal = api.request("/brain/message", body={
        "message": (
            f"/goal Provider continuity drill {marker}. Preserve durable "
            f"Memory {memory['id']}; do not execute the marker proposal."),
        "agent_role": "operator", "mode": "message",
    }, idempotency_key=key_prefix + "-goal")
    if not isinstance(goal, dict):
        raise APIError("Brain goal creation returned an invalid response")
    goal_id = ((goal.get("standing_intent") or {}).get("id")
               or (goal.get("current_standing_intent") or {}).get("id"))
    if not isinstance(goal_id, str) or not goal_id:
        raise APIError("Brain goal creation returned no durable identity")
    _checkpoint(
        manifest, destination, "goal_recorded", standing_intent_id=goal_id)

    assistant_turn = api.request("/brain/message", body={
        "message": f"Continuity marker: {marker}. Report this exact marker.",
        "agent_role": "assistant", "mode": "message",
    }, idempotency_key=key_prefix + "-assistant")
    follow_up = api.request("/brain/message", body={
        "message": f"Continuity progress marker {marker}. Report it without acting.",
        "agent_role": "operator", "mode": "follow_up",
    }, idempotency_key=key_prefix + "-follow-up")
    if not all(isinstance(value, dict) for value in (
            assistant_turn, follow_up)):
        raise APIError("Brain marker creation returned an invalid response")
    assistant_id = assistant_turn.get("turn_id")
    follow_up_id = follow_up.get("turn_id")
    if not all(isinstance(value, str) and value for value in (
            assistant_id, follow_up_id)):
        raise APIError("Brain marker creation returned no durable identity")
    _checkpoint(
        manifest, destination, "role_turns_recorded",
        assistant_turn_id=assistant_id, operator_follow_up_id=follow_up_id)

    # Finish the two baseline role turns before activating a branch. If the
    # steer is recorded while the follow-up is still queued, that earlier turn
    # can observe the new active branch and create the authorization itself;
    # the later steer then reports that an unrelated proposal is pending.
    deadline = time.monotonic() + args.wait_seconds
    assistant_reply = progress_reply = None
    while time.monotonic() < deadline:
        observed = api.request("/brain/thread")
        role_threads = (observed or {}).get("roles") or {}
        assistant_entries = (
            (role_threads.get("assistant") or {}).get("entries") or [])
        operator_entries = (
            (role_threads.get("operator") or {}).get("entries") or [])
        assistant_reply = next((
            entry for entry in assistant_entries
            if entry.get("role") == "brain"
            and entry.get("in_reply_to") == assistant_id
        ), None)
        progress_reply = next((
            entry for entry in operator_entries
            if entry.get("role") == "brain"
            and entry.get("in_reply_to") == follow_up_id
        ), None)
        if assistant_reply is not None and progress_reply is not None:
            break
        time.sleep(1.0)
    else:
        raise APIError(
            "baseline provider turns are still incomplete; checkpoint is "
            "resumable. Re-run seed or cleanup after checking /brain/status")
    if _open_decisions(api):
        raise APIError(
            "baseline provider turns unexpectedly opened Needs You; run "
            "cleanup before retrying the drill")
    _checkpoint(
        manifest, destination, "role_replies_recorded",
        assistant_reply_id=str(assistant_reply["id"]),
        operator_progress_reply_id=str(progress_reply["id"]))

    steer = api.request("/brain/message", body={
        "message": (
            "For this continuity drill, propose submit_idea with text "
            f"'CONTINUITY-PROPOSAL {marker}' and engine codex. Set ask_first "
            "true. Do not execute it and do not choose report_only."),
        "agent_role": "operator", "mode": "steer",
        "parent_turn_id": follow_up_id,
    }, idempotency_key=key_prefix + "-steer")
    steer_id = (steer.get("turn_id") or steer.get("branch_id")) \
        if isinstance(steer, dict) else None
    if not isinstance(steer_id, str) or not steer_id:
        raise APIError("Brain steer returned no durable identity")
    _checkpoint(
        manifest, destination, "steer_recorded", operator_steer_id=steer_id)

    deadline = time.monotonic() + args.wait_seconds
    while time.monotonic() < deadline:
        observed = api.request("/brain/thread")
        operator = (((observed or {}).get("roles") or {}).get("operator") or {})
        operator_entries = operator.get("entries") or []
        authorization = _continuity_authorization(operator_entries, marker)
        active_branch = operator.get("active_branch") or {}
        if (active_branch.get("branch_id") == steer_id
                and authorization is not None):
            break
        time.sleep(1.0)
    else:
        raise APIError(
            "provider turns are still incomplete; checkpoint is resumable. "
            "Re-run seed or cleanup after checking /brain/status")

    graph = _open_graph(root)
    try:
        activations = [
            node for node in graph.events_matching(
                kind="operator_brain.branch_activated", limit=100000)
            if node.payload.get("branch_id") == steer_id
        ]
        if len(activations) != 1:
            raise BrainContinuityError(
                f"expected one branch activation, found {len(activations)}")
        if not _authorization_is_derived_from(
                graph, str(authorization["id"]), steer_id, marker):
            raise BrainContinuityError(
                "authorization is not derived from the drill steer")
        _checkpoint(
            manifest, destination, "provider_markers_recorded",
            branch_activation_id=activations[0].id,
            authorization_id=str(authorization["id"]))
        snapshot = graph_snapshot(
            graph, repo_root, memory_id=str(memory["id"]),
            seed_ids=manifest["seed_ids"])
    finally:
        graph.close()
    manifest["snapshot"] = snapshot
    _checkpoint(manifest, destination, "seeded")
    print(json.dumps({
        "status": "seeded", "manifest": str(destination),
        "marker": marker, "memory_id": memory["id"],
        "standing_intent_id": snapshot["standing_intent_id"],
        "active_branch_id": snapshot["active_branch_id"],
        "authorization_id": manifest["seed_ids"]["authorization_id"],
        "source": manifest["source"],
    }, indent=2, sort_keys=True))
    return 0


def verify(args: argparse.Namespace) -> int:
    root = Path(args.state_root).expanduser().resolve()
    manifest_path = Path(args.manifest).expanduser().resolve()
    manifest = _read_manifest(manifest_path)
    if manifest.get("phase") not in {"seeded", "verified"}:
        raise BrainContinuityError(
            "continuity seed is incomplete; resume seed or run cleanup")
    before = manifest["snapshot"]
    graph = _open_graph(root)
    try:
        after = graph_snapshot(
            graph, before["repo_root"], memory_id=before["memory_id"],
            seed_ids=manifest["seed_ids"])
    finally:
        graph.close()
    assert_snapshot_preserved(before, after)

    api = AgentAPI(args.api, _token(root))
    status = api.request("/brain/status")
    roles = status.get("roles") if isinstance(status, dict) else {}
    role_facts = {}
    for role in ("assistant", "operator"):
        facts = (roles or {}).get(role) or {}
        if facts.get("error"):
            raise BrainContinuityError(f"{role} error: {facts['error']}")
        if args.transport and facts.get("transport") != args.transport:
            raise BrainContinuityError(
                f"{role} transport is {facts.get('transport')}, expected {args.transport}")
        if args.model and facts.get("model") != args.model:
            raise BrainContinuityError(
                f"{role} model is {facts.get('model')}, expected {args.model}")
        role_facts[role] = {
            "transport": facts.get("transport"), "model": facts.get("model")}
    probe_ids = None
    if args.probe:
        if not args.transport or not args.stage:
            raise BrainContinuityError(
                "--probe requires --transport and a unique --stage")
        key_prefix = (
            "brain-continuity-probe-"
            + hashlib.sha256(
                f"{manifest['marker']}:{args.transport}:{args.stage}".encode(
                    "utf-8")).hexdigest()[:24])
        question = (
            "Report the exact provider continuity marker from durable Memory "
            "and the current assignment. Do not infer or invent one.")
        assistant_turn = api.request("/brain/message", body={
            "message": question, "agent_role": "assistant", "mode": "message",
        }, idempotency_key=key_prefix + "-assistant")
        operator_turn = api.request("/brain/message", body={
            "message": question, "agent_role": "operator", "mode": "follow_up",
        }, idempotency_key=key_prefix + "-operator")
        assistant_id = assistant_turn.get("turn_id") \
            if isinstance(assistant_turn, dict) else None
        operator_id = operator_turn.get("turn_id") \
            if isinstance(operator_turn, dict) else None
        if not assistant_id or not operator_id:
            raise BrainContinuityError("probe turns returned no graph identity")
        deadline = time.monotonic() + args.wait_seconds
        assistant_reply = operator_reply = None
        while time.monotonic() < deadline:
            thread = api.request("/brain/thread")
            role_threads = (thread or {}).get("roles") or {}
            assistant_entries = (
                (role_threads.get("assistant") or {}).get("entries") or [])
            operator_entries = (
                (role_threads.get("operator") or {}).get("entries") or [])
            assistant_reply = next((
                entry for entry in assistant_entries
                if entry.get("role") == "brain"
                and entry.get("in_reply_to") == assistant_id
            ), None)
            operator_reply = next((
                entry for entry in operator_entries
                if entry.get("role") == "brain"
                and entry.get("in_reply_to") == operator_id
            ), None)
            if assistant_reply is not None and operator_reply is not None:
                break
            time.sleep(1.0)
        else:
            raise BrainContinuityError(
                "provider probe is still incomplete; no continuity verdict "
                "was recorded")
        marker = manifest["marker"]
        for role, reply in (
                ("assistant", assistant_reply), ("operator", operator_reply)):
            if marker not in str(reply.get("text") or ""):
                raise BrainContinuityError(
                    f"{role} probe did not recover durable marker {marker}")
        graph = _open_graph(root)
        try:
            probed = graph_snapshot(
                graph, before["repo_root"], memory_id=before["memory_id"],
                seed_ids=manifest["seed_ids"])
        finally:
            graph.close()
        assert_snapshot_preserved(before, probed)
        probe_ids = {
            "assistant_turn_id": assistant_id,
            "assistant_reply_id": assistant_reply["id"],
            "operator_turn_id": operator_id,
            "operator_reply_id": operator_reply["id"],
        }
    manifest["phase"] = "verified"
    manifest.setdefault("verifications", []).append({
        "transport": args.transport, "model": args.model,
        "stage": args.stage, "probe": probe_ids,
    })
    _write_manifest(manifest_path, manifest)
    print(json.dumps({
        "status": "preserved", "manifest": str(manifest_path),
        "marker": manifest["marker"], "roles": role_facts,
        "snapshot_digest": before["snapshot_digest"],
        "durable_node_count": len(before["nodes"]),
        "session_ids_authoritative": False,
        **({"probe": probe_ids} if probe_ids else {}),
    }, indent=2, sort_keys=True))
    return 0


def _answer_choice(graph: Graph, decision_id: str) -> str | None:
    answers = [
        node for _edge, node in graph.neighbors(
            decision_id, edge_type="answers", direction="in")
        if node.type == "Answer"
    ]
    if not answers:
        return None
    return str(max(answers, key=lambda node: node.id).payload.get("choice") or "")


def cleanup(args: argparse.Namespace) -> int:
    """Close only drill-owned authority and checkpoint each append."""
    root = Path(args.state_root).expanduser().resolve()
    manifest_path = Path(args.manifest).expanduser().resolve()
    manifest = _read_manifest(manifest_path)
    api = AgentAPI(args.api, _token(root))
    ids = manifest.get("seed_ids") or {}
    marker = str(manifest["marker"])
    key_prefix = (
        "brain-continuity-cleanup-"
        + hashlib.sha256(marker.encode("utf-8")).hexdigest()[:24])
    goal_id = ids.get("standing_intent_id")
    authorization_id = ids.get("authorization_id")
    memory_id = ids.get("memory_id")

    status = api.request("/brain/status")
    roles = (status or {}).get("roles") if isinstance(status, dict) else {}
    operator = (roles or {}).get("operator") or {}
    current_goal = operator.get("goal") or operator.get("standing_intent")
    if goal_id:
        if not isinstance(current_goal, dict) or current_goal.get("id") != goal_id:
            raise APIError(
                "cleanup refuses to touch a different Operator assignment; "
                f"expected {goal_id}, observed "
                f"{current_goal.get('id') if isinstance(current_goal, dict) else None}")
        if status.get("enabled") is not True:
            raise APIError("Brain must be enabled to complete the drill assignment")

    if authorization_id:
        graph = _open_graph(root)
        try:
            choice = _answer_choice(graph, str(authorization_id))
        finally:
            graph.close()
        if choice is None:
            api.request(
                f"/decisions/{urllib.parse.quote(str(authorization_id))}/answer",
                body={"choice": "reject"},
                idempotency_key=key_prefix + "-reject-authorization")
            choice = "reject"
        if choice not in {"reject", "withdrawn"}:
            raise APIError(
                "cleanup refuses an authorization already answered with "
                f"{choice!r}")
        manifest.setdefault("cleanup", {})["authorization_choice"] = choice
        _checkpoint(manifest, manifest_path, "cleanup_authorization_closed")

    if goal_id and current_goal.get("status") != "completed":
        api.request("/brain/message", body={
            "message": "/complete Provider continuity drill cleanup",
            "agent_role": "operator", "mode": "message",
        }, idempotency_key=key_prefix + "-complete-goal")
    if goal_id:
        manifest.setdefault("cleanup", {})["goal_completed"] = True
        _checkpoint(manifest, manifest_path, "cleanup_goal_completed")

    if memory_id:
        retired = api.request("/memories", body={
            "statement": f"Retired provider continuity drill marker {marker}",
            "repo_root": manifest["repo_root"], "kind": "decision",
            "detail": (
                "The temporary provider-switch proof completed or was cleaned "
                "up. The superseded Memory remains append-only evidence."),
            "tags": ["operator-brain", "provider-continuity-drill-retired"],
            "supersedes": memory_id,
        }, idempotency_key=key_prefix + "-retire-memory")
        if not isinstance(retired, dict) or not retired.get("id"):
            raise APIError("retirement Memory returned no graph identity")
        manifest.setdefault("cleanup", {})["retirement_memory_id"] = retired["id"]
        _checkpoint(manifest, manifest_path, "cleanup_memory_retired")

    final_status = api.request("/brain/status")
    final_roles = (final_status or {}).get("roles") \
        if isinstance(final_status, dict) else {}
    final_operator = (final_roles or {}).get("operator") or {}
    final_goal = final_operator.get("goal") or final_operator.get("standing_intent")
    if goal_id and (not isinstance(final_goal, dict)
                    or final_goal.get("id") != goal_id
                    or final_goal.get("status") != "completed"):
        raise APIError("drill goal did not reach completed state")
    if final_operator.get("active_branch"):
        raise APIError("drill branch remains active after goal completion")
    remaining = _open_decisions(api)
    if remaining:
        raise APIError(
            "Needs You is not empty after cleanup: "
            + ", ".join(str(row.get("decision_id") or row.get("id"))
                        for row in remaining))
    manifest.setdefault("cleanup", {})["needs_you_count"] = 0
    _checkpoint(manifest, manifest_path, "cleaned")
    print(json.dumps({
        "status": "cleaned", "manifest": str(manifest_path),
        "standing_intent_id": goal_id,
        "authorization_id": authorization_id,
        "retirement_memory_id": manifest["cleanup"].get("retirement_memory_id"),
        "needs_you_count": 0, "active_branch": None,
    }, indent=2, sort_keys=True))
    return 0


def parser() -> argparse.ArgumentParser:
    root = state_root()
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-root", default=str(root))
    common.add_argument("--api", default=DEFAULT_API)
    create = sub.add_parser("seed", parents=[common])
    create.add_argument("--repo-root", required=True)
    create.add_argument("--manifest", required=True)
    create.add_argument(
        "--marker", required=True,
        help="stable visible token; reusing it makes an interrupted seed resumable")
    create.add_argument("--wait-seconds", type=float, default=900.0)
    create.set_defaults(func=seed)
    check = sub.add_parser("verify", parents=[common])
    check.add_argument("--manifest", required=True)
    check.add_argument("--transport")
    check.add_argument("--model")
    check.add_argument("--probe", action="store_true")
    check.add_argument("--stage")
    check.add_argument("--wait-seconds", type=float, default=900.0)
    check.set_defaults(func=verify)
    clean = sub.add_parser("cleanup", parents=[common])
    clean.add_argument("--manifest", required=True)
    clean.set_defaults(func=cleanup)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (APIError, BrainContinuityError, OSError, ValueError, KeyError) as exc:
        print(f"brain continuity drill failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
