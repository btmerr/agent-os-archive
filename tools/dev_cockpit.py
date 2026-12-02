"""Dev-only cockpit with stub engines and seeded data.

This is never the product path: every planning, execution, review, and health
operation is handled by an in-process test stub.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, Path(__file__).resolve().parent.parent.as_posix())
sys.path.insert(0, (Path(__file__).resolve().parent.parent / "tests").as_posix())

from agentos.engine_health import CANARY_ACK, record_canary_event
from agentos.flight_recorder import close_recorders
from agentos.runner.adapter import StreamSummary
from agentos.server import TS_LOGIN_HEADER, serve
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, _git, proposal,
)
from tests.native_case import native_database
from tools.postgres_rehearsal import scoped_identity


#: The one browser login the disposable graph links to its owner principal.
DEV_BROWSER_LOGIN = "dev-cockpit@localhost"


class DevCodexStub(StubEngine):
    """Execution stub that also satisfies Codex's health-canary contract."""

    engine_id = "codex"

    @staticmethod
    def effective_model(model):
        return model

    @staticmethod
    def effective_effort(effort):
        return effort

    def build_argv(self, *, worktree, model=None, network=False,
                   prompt_path=None):
        if prompt_path and CANARY_ACK in prompt_path.read_text(encoding="utf-8"):
            return ["/bin/sh", "-c", f"printf '%s\\n' {CANARY_ACK}"]
        return super().build_argv(
            worktree=worktree, model=model, network=network,
            prompt_path=prompt_path)

    def parse_stream(self, stdout_text):
        return StreamSummary(final_message=stdout_text.strip())


@dataclass
class DevCockpitHarness:
    resources: ExitStack
    root: Path
    repo: Path
    service: MissionService

    def close(self) -> None:
        self.resources.close()


def _native_graph(resources: ExitStack, root: Path, repo: Path):
    """A ProjectGraph on a disposable PostgreSQL database, with the demo
    checkout bound to its project so native admission can launch from it.
    Returns (graph, persistence); both close with resources."""
    from psycopg.conninfo import make_conninfo

    dsn, admin = resources.enter_context(native_database())
    scope, _reader, project, _private = scoped_identity(admin, "dev-cockpit")
    identities = IdentityAdmin(admin)
    host = identities.host(scope.workspace, "dev cockpit host")
    identities.bind_checkout(scope.workspace, host, repo.as_posix(), project)
    database = Database(make_conninfo(dsn, user="aos_runtime"))
    resources.callback(database.close)
    blobs = BlobStore(root / "blobs")
    graph = ProjectGraph(database, scope, project, blobs=blobs)
    graph.state_root = root / "state"
    # The keys agentos.storage.runtime.open_graph would read from a private
    # postgres.json. browser_login links the dev browser to the owner.
    graph.runtime_config = {"host": host, "blobs_dir": (root / "blobs").as_posix(),
                            "browser_login": DEV_BROWSER_LOGIN}
    persistence = PostgresServicePersistence(
        graph, host=host, notification_channels=[], blobs=blobs)
    resources.callback(persistence.notifier.close)
    resources.callback(persistence.artifact_recorder.close)
    # The service's prompt flight recorders park writer threads in a
    # process-global registry keyed by this disposable state root.
    resources.callback(close_recorders)
    return graph, persistence


def construct_harness() -> DevCockpitHarness:
    """Construct an unseeded, temporary cockpit service using only stubs.

    The graph is native PostgreSQL on a disposable cluster that this process
    starts and removes; the live state root and its DSN are never read."""
    resources = ExitStack()
    try:
        return _construct_harness(resources)
    except BaseException:
        resources.close()
        raise


def _construct_harness(resources: ExitStack) -> DevCockpitHarness:
    temporary_directory = resources.enter_context(tempfile.TemporaryDirectory())
    # macOS temporary directories sit behind /var -> /private/var, and the
    # checkout binding must match the resolved path admission reads.
    root = Path(temporary_directory).resolve()
    repo = root / "demo-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("demo\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-qm", "init")

    demo_proposal = proposal(goal="add a friendly greeting file")
    demo_proposal["mission"]["engine"] = "codex"
    settled_proposal = proposal(
        goal="add a friendly greeting file for new users")
    settled_proposal["mission"]["engine"] = "codex"

    graph, persistence = _native_graph(resources, root, repo)
    service = MissionService(
        graph,
        state_root=root / "state",
        persistence=persistence,
        oracle_transports={
            "codex": StubOracle("codex", [
                settled_proposal,
                {"kind": "message",
                 "text": "1. Should the greeting be user-visible in the README "
                         "or a new file?\n2. Is localization needed?"},
                demo_proposal,
                # The planner may request one corrected proposal when another
                # test in the canonical shard tightens policy before this
                # smoke test runs. Keep that bounded correction deterministic.
                demo_proposal,
            ]),
            "claude": StubOracle(
                "claude", [APPROVE_REVIEW, APPROVE_REVIEW]),
        },
        engines={"codex": DevCodexStub(GOOD_SCRIPT)},
    )
    # This observation belongs only to the disposable harness graph. It makes
    # the harness-owned Codex stub eligible without probing a real provider.
    record_canary_event(graph, {
        "engine": "codex",
        "passed": True,
        "latency_ms": 0,
        "observed_at": time.time(),
    })
    service.startup_canaries_ready = True
    return DevCockpitHarness(resources, root, repo, service)


def seed_harness(harness: DevCockpitHarness) -> dict[str, object]:
    """Run the existing three-scenario demo seed flow and return its handles."""
    service = harness.service
    repo = harness.repo

    settled = service.new_idea(
        idea_text="greet new users when they open the repo",
        repo_root=repo.as_posix(), engine="codex",
    )
    service.approve(
        mission_id=settled["mission_id"], digest=settled["mission_digest"],
        base_commit=settled["mission"]["repository"]["base_commit"],
    )
    service.start_run(mission_id=settled["mission_id"])
    deadline = time.monotonic() + 60
    state = service.poll(mission_id=settled["mission_id"])["state"]
    while time.monotonic() < deadline:
        state = service.poll(mission_id=settled["mission_id"])["state"]
        if state in ("WAITING", "FAILED", "DRAFT_READY"):
            break
        time.sleep(0.2)
    if state == "WAITING":
        service._observe(
            settled["mission_id"], "DRAFT_READY", trigger="delivered")
        state = "DRAFT_READY"
    print("seeded settled mission:", settled["mission_id"], "→", state)

    view = service.new_idea(
        idea_text="the repo needs a nicer greeting for new users",
        repo_root=repo.as_posix(), engine="codex",
    )
    print("seeded conversation:", view["conversation_id"])

    similar = service.reply(
        conversation_id=view["conversation_id"],
        message="make it a new file, no localization",
    )
    print("seeded decision with memory:", similar.get("decision_id"))
    return {"settled": settled, "conversation": view, "similar": similar}


class DevLoginGateway:
    """Stands in for the Tailscale proxy in front of a native server.

    The native store grants a browser no ambient loopback access: a request
    needs the linked proxy login. Production gets it from Tailscale serve;
    here every loopback request without a bearer token carries the
    disposable graph's own login. It never handles a request itself."""

    def handles(self, request) -> bool:
        if not request.headers.get("Authorization"):
            del request.headers[TS_LOGIN_HEADER]
            request.headers[TS_LOGIN_HEADER] = DEV_BROWSER_LOGIN
        return False


def main() -> None:
    harness = construct_harness()
    try:
        seed_harness(harness)
        serve(harness.service, port=int(os.environ.get("PORT", "4747")),
              ts_identity=DEV_BROWSER_LOGIN, auth_gateway=DevLoginGateway())
    finally:
        harness.close()


if __name__ == "__main__":
    main()
