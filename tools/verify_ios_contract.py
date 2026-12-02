#!/usr/bin/env python3
"""Conditional Mac-native contract proof for the /missions and /decisions
payloads native clients decode.

Two responsibilities in one file:

  1. Changed-surface detection. Diff this mission's changes against the base
     commit; if any changed path touches the iOS app sources, the XcodeGen
     project authority, or the Python projections that shape the agent
     mission/decision payloads, run `xcodegen generate` then
     `xcodebuild test` against the logic-only AgentOSContractTests target and
     propagate its failure. Otherwise exit immediately without invoking any
     Xcode tooling — most missions never touch this surface.

  2. `--regenerate-fixtures`: capture the current /api/agent/v1/missions and
     /api/agent/v1/decisions payloads from the live server projections (a
     throwaway in-process graph + server, mirroring the
     --regenerate-fixture pattern in tests/test_response_shape_parity.py) and
     write the checked-in Swift-decode fixtures, valid and deliberately
     shape-broken, for both endpoints.

Usage:
    python3 tools/verify_ios_contract.py
    python3 tools/verify_ios_contract.py --regenerate-fixtures
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

IOS_ROOT = ROOT / "apps" / "ios"
FIXTURES = IOS_ROOT / "AgentOSContractTests" / "Fixtures"
# A scheme dedicated to AgentOSContractTests (not the AgentOS app scheme):
# the target carries no dependency on AgentOS or AgentOSUITests, so building
# this scheme alone never launches the app or a UI-automation host.
SCHEME = "AgentOSContractTests"
SIMULATOR = "iPhone 17 Pro"
FIXTURE_TOKEN = "ios-contract-fixture-token"

# Surfaces whose diff puts the mission in scope for the Mac-native proof:
# the iOS app sources and the XcodeGen project authority that builds them,
# plus the Python modules that shape the agent mission/decision payloads
# those Swift models decode (routes, envelopes, and summary projections).
IOS_SOURCE_PREFIX = "apps/ios/AgentOS/"
IOS_PROJECT_FILE = "apps/ios/project.yml"
PAYLOAD_SHAPE_SOURCES = ("agentos/server.py", "agentos/service.py")


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True)
    return result.stdout


def detect_changed_paths(base_commit: str = "HEAD") -> list[str]:
    """Tracked changes against ``base_commit`` plus any new, untracked files."""
    tracked = _git("diff", "--name-only", base_commit).splitlines()
    untracked = _git(
        "ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({path for path in (*tracked, *untracked) if path})


def _is_relevant(path: str) -> bool:
    return (path.startswith(IOS_SOURCE_PREFIX) or path == IOS_PROJECT_FILE
            or path in PAYLOAD_SHAPE_SOURCES)


def relevant_paths(paths) -> list[str]:
    """The subset of ``paths`` that put this diff in iOS contract scope."""
    return [path for path in paths if _is_relevant(path)]


def run_native_proof() -> int:
    """xcodegen generate + xcodebuild test against AgentOSContractTests only."""
    generate = subprocess.run(["xcodegen", "generate"], cwd=IOS_ROOT)
    if generate.returncode != 0:
        return generate.returncode
    test = subprocess.run([
        "xcodebuild", "test",
        "-project", "AgentOS.xcodeproj",
        "-scheme", SCHEME,
        "-destination", f"platform=iOS Simulator,name={SIMULATOR}",
        "-derivedDataPath", ".build",
        "CODE_SIGNING_ALLOWED=NO",
    ], cwd=IOS_ROOT)
    return test.returncode


def evaluate(paths, *, runner=run_native_proof) -> int:
    """Run the native proof only when ``paths`` touch the contract surface."""
    hits = relevant_paths(paths)
    if not hits:
        print("iOS contract proof: skipped (no iOS-relevant surface changed)")
        return 0
    print(f"iOS contract proof: relevant paths changed: {hits}")
    return runner()


# --- Fixture capture -------------------------------------------------------

def _fetch_json(port: int, path: str) -> object:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        headers={"Authorization": f"Bearer {FIXTURE_TOKEN}"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def capture_live_payloads() -> tuple[dict, list]:
    """Return the live (/api/agent/v1/missions, /api/agent/v1/decisions)
    JSON payloads from a throwaway native store + server, mirroring the
    fixture mission/decision built in tests/test_response_shape_parity.py.

    The store is a fresh database on this process's disposable PostgreSQL
    cluster (tests/native_case.py), dropped on return."""
    from psycopg.conninfo import make_conninfo

    from agentos import policy as policy_api
    from agentos.oracle.jobs import Jobs
    from agentos.server import make_handler
    from agentos.service import MissionService
    from agentos.storage.bearer import CredentialAdmin
    from agentos.storage.blobs import BlobStore
    from agentos.storage.database import Database
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.runtime import http_authority
    from agentos.storage.service import PostgresServicePersistence
    from agentos.storage.workflow import WorkflowStore
    from agentos.workflow import ObservedEvent, WorkflowCommand
    from tests.native_case import native_database
    from tools.postgres_rehearsal import scoped_identity

    with ExitStack() as resources:
        root = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        dsn, admin = resources.enter_context(native_database())
        resources.enter_context(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(root)}))
        policy_api.reset_store()
        resources.callback(policy_api.reset_store)
        scope, _reader, project, private = scoped_identity(admin, "ios contract fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        resources.callback(database.close)
        graph = ProjectGraph(database, scope, project)
        identities = IdentityAdmin(admin)
        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(root / "blobs"),
            host=identities.host(scope.workspace, "ios contract fixture"),
            notification_channels=[])
        resources.callback(persistence.notifier.close)
        service = MissionService(
            graph, state_root=root, oracle_transports={},
            engines={"codex": object()}, engine_slots={"codex": 2},
            persistence=persistence)
        # The agent bearer is an enrolled owner and a member of every
        # project: a principal that cannot see the whole workspace gets
        # "workspace_visibility_incomplete" instead of the integrity proof.
        agent = identities.principal(
            scope.workspace, identities.person(scope.workspace, "agent"),
            provider="legacy-agent-api", subject="ios-contract-agent")
        for member_of in (project, private):
            identities.membership(scope.workspace, member_of, agent, "owner")
        issuer = CredentialAdmin(admin, scope.workspace)
        issuer.enroll("ios-contract-agent", FIXTURE_TOKEN)
        issuer.set_owner("ios-contract-agent", True)

        mission_id = "mission-ios-contract"
        goal = "prove native clients decode the agent payloads"
        workflow = WorkflowStore(database)
        workflow.create(scope, project, mission_id=mission_id, goal=goal,
                        key=mission_id, mission_payload={
            "goal": goal,
            "outcome": "MissionPage and Decision decode without loss",
            "expected_outcome": "typed decode succeeds",
            "engine": "codex",
            "repository": {
                "root": "/work/repo", "base_branch": "main",
                "base_commit": "a" * 40, "slug": "acme/repo"},
            "writable_paths": ["apps/ios/AgentOSContractTests/Fixtures"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "limits": {"timeout_seconds": 60, "max_files": 5,
                       "max_diff_lines": 500},
        })
        # The native store reaches RUNNING only through the workflow.
        for version, (state, trigger) in enumerate((
                ("APPROVED", "approve"), ("RUNNING", "launch"))):
            request = WorkflowCommand if version == 0 else ObservedEvent
            workflow.apply(scope, project, request(
                mission_id=mission_id, to_state=state, trigger=trigger,
                expected_version=version), key=f"{mission_id}:{version}")
        mission = graph.require(mission_id)
        decision = graph.put_node("Decision", {
            "kind": "approval",
            "title": "Approve the iOS contract fixture capture",
            "question": "Ship it?", "rationale": "native clients decode",
            "why_now": "before deploy", "options": ["approve", "reject"],
            "default": "reject",
            "consequence_if_ignored": "mission waits",
            "mission_goal": "prove native clients decode the agent payloads",
            "changed_files": ["apps/ios/AgentOSContractTests/Fixtures"],
            "original_limits": {"max_files": 4, "max_diff_lines": 400},
            "proposed_limits": {"max_files": 5, "max_diff_lines": 500},
            "stats": {"changed_files": 1, "diff_lines": 10},
            "original_digest": "old", "effective_digest": "new",
            "base_commit": "a" * 40, "run_id": "run-fixture",
            "head_commit": "b" * 40,
            "evidence_pack": {
                "goal": "prove native clients decode the agent payloads",
                "expected_outcome": "typed decode succeeds",
                "repository": "/work/repo",
                "writable_paths": ["apps/ios/AgentOSContractTests/Fixtures"],
                "max_files": 5, "max_diff_lines": 500,
                "engine": "codex", "size": "small",
                "containment": "bounded",
                "execution_role": {
                    "id": "implementer", "phase": "execute",
                    "version": "1", "label": "Implementer",
                    "description": "implements", "digest": "role-digest"},
                "routing": {
                    "risk_tier": "medium", "size": "small",
                    "selected": {"planning": "codex", "execution": "codex",
                                 "review": "reviewer"},
                    "recommended": {"planning": "codex", "execution": "codex",
                                    "review": "reviewer"},
                    "overrides": {}},
                "blast_radius": {
                    "writable_paths": ["apps/ios/AgentOSContractTests/Fixtures"],
                    "repository": "/work/repo", "engine": "codex",
                    "max_files": 5, "max_diff_lines": 500,
                    "network": False},
                "verification_commands": [["python3", "-m", "unittest"]],
                "risk_tier": "medium",
                "engine_mix": {"planning": "codex", "execution": "codex",
                               "review": "reviewer"},
            },
        }, {"creator": "ios-contract-fixture"})
        graph.put_edge(decision.id, mission.id, "decides")

        jobs = Jobs()
        handler = make_handler(
            service, jobs, ts_identity="ios-contract-fixture@example.test",
            **http_authority(graph))
        resources.callback(handler.close_contexts)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        resources.callback(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        resources.callback(thread.join, timeout=5)
        resources.callback(server.shutdown)
        port = server.server_address[1]
        # Record one verified integrity observation first, so the payload
        # describes a verified proof instead of racing the background walk.
        graph.verify_integrity()
        missions = _fetch_json(port, "/api/agent/v1/missions")
        decisions = _fetch_json(port, "/api/agent/v1/decisions")
    return missions, decisions


def break_missions_payload(payload: dict) -> dict:
    """Drop MissionDetail's one required, non-optional, non-lossy field."""
    broken = json.loads(json.dumps(payload))
    for row in broken.get("missions") or []:
        row.pop("mission_id", None)
        break
    return broken


def break_decisions_payload(payload: list) -> list:
    """Drop Decision's one required, non-optional, non-lossy field."""
    broken = json.loads(json.dumps(payload))
    for row in broken[:1]:
        row.pop("decision_id", None)
    return broken


def _write(name: str, value: object) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    (FIXTURES / name).write_text(
        json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def regenerate_fixtures() -> int:
    missions, decisions = capture_live_payloads()
    _write("missions_valid.json", missions)
    _write("missions_shape_broken.json", break_missions_payload(missions))
    _write("decisions_valid.json", decisions)
    _write("decisions_shape_broken.json", break_decisions_payload(decisions))
    print(f"regenerated iOS contract fixtures in {FIXTURES}")
    return 0


def main(argv: list[str]) -> int:
    if "--regenerate-fixtures" in argv:
        return regenerate_fixtures()
    return evaluate(detect_changed_paths())


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
