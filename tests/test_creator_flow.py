"""Focused recovery contracts for the creator-facing Agent OS path."""

from __future__ import annotations

import subprocess
import tempfile
import threading
import time
import types
import unittest
import os
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agentos.bundles import collect_mission_bundle
from agentos.ids import ulid
from agentos.outcome import (
    CERTIFICATE_CLASSIFICATIONS, completion_certificate, outcome_receipt,
)
from agentos.oracle.planner import Planner, observe_repository
from agentos.oracle.transport import OracleTurn
from agentos.policy import PolicyStore
from agentos.repositories import (
    RepositoryError, RepositoryRegistry, github_slug,
)
from agentos.server import BrainRuntime
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.jobs import JobStore
from agentos.storage.project_graph import ProjectGraph
from agentos import workflow as wf
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph
from tools.postgres_rehearsal import scoped_identity


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BrainPolicyTest(NativeGraphCase):
    def test_brain_configuration_is_hot_policy_not_restart_configuration(self):
        # A policy write records its change in the state root's native graph.
        root = self.configure_native_state()
        store = PolicyStore(root / "policy.json")
        self.assertFalse(store.get_bool("brain.enabled"))
        self.assertEqual(store.get_enum("brain.transport"), "claude")
        self.assertEqual(store.get_string("brain.conversation_model"),
                         "claude-fable-5-1")
        self.assertEqual(store.get_string("brain.monitor_model"),
                         "claude-opus-5-5")
        self.assertEqual(store.get_string("brain.model"), "")
        registry = __import__("agentos.policy", fromlist=["REGISTRY"]).REGISTRY
        self.assertEqual(
            set(registry["brain.transport"].bounds),
            {"codex", "claude", "grok", "kimi", "opencode", "muse"},
        )
        self.assertEqual(store.get_enum("brain.mode"), "interactive")
        self.assertFalse(
            registry["brain.model"].requires_restart)
        store.set_value("brain.model", "gpt-5.6", "test")
        self.assertEqual(store.get_string("brain.model"), "gpt-5.6")

    def test_runtime_replaces_provider_without_server_restart(self):
        service = mock.Mock()
        service.transports = {"codex": object(), "claude": object()}
        service.graph.lock = threading.RLock()
        service.graph.nodes_of_type.return_value = []
        service.graph.events_matching.return_value = []
        service.graph.events_with_kind_prefix.return_value = []
        service.graph.operational.return_value.execute.return_value \
            .fetchall.return_value = []
        jobs = mock.Mock()
        values = {
            "enabled": True, "mode": "interactive", "transport": "codex",
            "model": "", "effort": "medium", "interval": 45.0,
        }
        with mock.patch(
            "agentos.server.policy_api.get_bool",
            side_effect=lambda _key: values["enabled"],
        ), mock.patch(
            "agentos.server.policy_api.get_enum",
            side_effect=lambda key: values[key.split(".")[-1]],
        ), mock.patch(
            "agentos.server.policy_api.get_string",
            side_effect=lambda _key: values["model"],
        ), mock.patch(
            "agentos.server.policy_api.get_float",
            side_effect=lambda _key: values["interval"],
        ), mock.patch(
            # The runtime binds native storage at start; this mock service has
            # none, and bind stopped skipping non-ProjectGraph graphs with the
            # Brain SQLite removal (2026-11-22), so the driver never started.
            "agentos.storage.brain_binding.bind",
        ):
            runtime = BrainRuntime(service, jobs, Path.cwd())
            try:
                self.assertIsNot(runtime.assistant, runtime.operator)
                self.assertEqual(runtime.assistant.role, "assistant")
                self.assertEqual(runtime.operator.role, "operator")
                self.assertIsNot(
                    runtime.assistant._session_threads,
                    runtime.operator._session_threads)
                self.assertIsNot(
                    runtime.assistant_driver, runtime.operator_driver)
                status = runtime.status()
                self.assertEqual(
                    status["roles"]["assistant"]["transport"], "codex")
                self.assertEqual(
                    status["roles"]["operator"]["transport"], "codex")
                values["transport"] = "claude"
                runtime.reconfigure(force=True)
                status = runtime.status()
                self.assertEqual(
                    status["roles"]["assistant"]["transport"], "claude")
                self.assertEqual(
                    status["roles"]["operator"]["transport"], "claude")
            finally:
                runtime.close()

    def test_runtime_never_overlaps_replacement_with_stuck_provider_turn(self):
        class StuckDriver:
            ident = 1

            def __init__(self):
                self.stopped = False

            def stop(self):
                self.stopped = True

            def join(self, timeout=None):
                return None

            def is_alive(self):
                return True

        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime.service = mock.Mock()
        runtime.jobs = mock.Mock()
        runtime.repo_root = str(Path.cwd())
        runtime._lock = threading.RLock()
        runtime._signature = ("old",)
        runtime.assistant = object()
        runtime.operator = object()
        stuck = StuckDriver()
        runtime.assistant_driver = stuck
        runtime.operator_driver = None
        runtime._retiring_drivers = []
        runtime.error = None
        values = {
            "enabled": True, "mode": "interactive", "transport": "codex",
            "model": "", "effort": "medium", "interval": 45.0,
        }
        with mock.patch(
            "agentos.server.policy_api.get_bool", return_value=True,
        ), mock.patch(
            "agentos.server.policy_api.get_enum",
            side_effect=lambda key: values[key.split(".")[-1]],
        ), mock.patch(
            "agentos.server.policy_api.get_string", return_value="",
        ), mock.patch(
            "agentos.server.policy_api.get_float", return_value=45.0,
        ):
            runtime.reconfigure(force=True)

        self.assertTrue(stuck.stopped)
        self.assertIsNone(runtime.assistant)
        self.assertIsNone(runtime.operator)
        self.assertIsNone(runtime.assistant_driver)
        self.assertEqual(runtime._retiring_drivers, [stuck])
        self.assertEqual(runtime.error, "brain.reconfigure_in_flight")

    def test_disabling_runtime_retires_in_flight_provider_effects(self):
        class BlockingTransport:
            engine_id = "codex"
            model = "test-model"

            def __init__(self):
                self.started = threading.Event()
                self.release = threading.Event()

            def run_turn(self, **kwargs):
                on_launch = kwargs.get("on_launch")
                if callable(on_launch):
                    on_launch()
                self.started.set()
                self.release.wait(timeout=5.0)
                return OracleTurn(
                    "codex", "blocked-thread",
                    json.dumps({
                        "action": "report_only",
                        "target": {"message": "Late reply"},
                        "rationale": "Answer the question.",
                        "ask_first": False,
                        "message": None,
                    }),
                    1, "",
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            graph = self.graph
            transport = BlockingTransport()
            service = mock.Mock()
            service.graph = graph
            # The resident Brain binds to the project this host enrolled
            # for its checkout.
            host = self.identities.host(self.scope.workspace, "brain fixture")
            self.identities.bind_checkout(self.scope.workspace, host, str(repo.resolve()), self.project)
            service._native_reconcile = types.SimpleNamespace(
                __self__=types.SimpleNamespace(registry=types.SimpleNamespace(host=host)))
            service.transports = {"codex": transport}
            service.engine_capabilities.return_value = {}
            service.list_missions.return_value = []
            service.operator_board.return_value = {
                "repository_root": str(repo),
                "missions": [], "open_decisions": [], "planning_jobs": [],
                "queued_idea_depth": 0, "deploy": {"status": "unavailable"},
                "canonical_gate": {"status": "unknown"},
                "recent_history": [],
            }
            jobs = mock.Mock()
            jobs.snapshot.return_value = []
            values = {
                "enabled": True, "mode": "interactive",
                "transport": "codex", "model": "", "effort": "medium",
                "interval": 3600.0,
            }
            try:
                with mock.patch(
                    "agentos.server.policy_api.get_bool",
                    side_effect=lambda _key: values["enabled"],
                ), mock.patch(
                    "agentos.server.policy_api.get_enum",
                    side_effect=lambda key: (
                        "ask_all" if key == "brain.autonomy"
                        else values[key.split(".")[-1]]),
                ), mock.patch(
                    "agentos.server.policy_api.get_string", return_value="",
                ), mock.patch(
                    "agentos.server.policy_api.get_float",
                    side_effect=lambda _key: values["interval"],
                ):
                    runtime = BrainRuntime(service, jobs, repo)
                    runtime.message(
                        "What is happening?", agent_role="assistant")
                    self.assertTrue(transport.started.wait(timeout=2.0))
                    old_driver = runtime.assistant_driver
                    values["enabled"] = False
                    releaser = threading.Thread(target=lambda: (
                        old_driver._stop_event.wait(timeout=2.0),
                        transport.release.set(),
                    ))
                    releaser.start()

                    runtime.reconfigure(force=True)
                    releaser.join(timeout=2.0)

                    self.assertIsNone(runtime.assistant)
                    self.assertIsNone(runtime.operator)
                    self.assertFalse(old_driver.is_alive())
                    self.assertEqual(graph.nodes_of_type("Decision"), [])
                    operational = [
                        node for node in graph.nodes_of_type("Event")
                        if node.payload.get("kind") in {
                            "operator_brain.chat_reply",
                            "operator_brain.decision",
                            "operator_brain.action",
                        }
                    ]
                    self.assertEqual(operational, [])
                    runtime.close()
            finally:
                transport.release.set()


class StaleInboxTest(NativeCase):
    def test_fix_exhausted_card_is_withdrawn_after_mission_moves_on(self):
        graph = self.graph
        mission = graph.put_node(
            "Mission", {"goal": "keep recovered HAL work"},
            {"creator": "test"})
        decision = graph.put_node(
            "Decision", {
                "kind": "fix_exhausted_disposition",
                "mission_id": mission.id,
                "options": ["continue", "park", "replan"],
            }, {"creator": "test"})
        graph.put_edge(decision.id, mission.id, "decides")
        service = MissionService.__new__(MissionService)
        service.graph = graph
        service._maybe_mission_row = mock.Mock(
            return_value={"state": "DRAFT_READY"})
        self.assertEqual(service.retire_stale_recovery_decisions(), 1)
        answers = graph.neighbors(
            decision.id, edge_type="answers", direction="in")
        self.assertEqual(answers[-1][1].payload["choice"], "withdrawn")
        self.assertEqual(mission.payload["goal"], "keep recovered HAL work")


class RepositoryRegistryTest(NativeCase):
    def test_malformed_registry_structure_fails_closed(self):
        malformed = (
            [],
            {"repositories": []},
            {"repositories": {"acme/widget": "not a repository row"}},
            {"version": 2, "repositories": {}},
            {"version": 1, "repositories": {
                "acme/widget": {
                    "slug": "acme/widget", "root": "/repos/acme/widget",
                    "source": "github", "status": "linkd",
                },
            }},
            {"version": 1, "repositories": {
                "acme/widget": {
                    "slug": "other/widget", "root": "/repos/acme/widget",
                    "source": "github", "status": "linked",
                },
            }},
        )
        for body in malformed:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                (state / "repositories.json").write_text(
                    json.dumps(body), encoding="utf-8")
                registry = RepositoryRegistry(state)
                with self.assertRaises(RepositoryError) as caught:
                    registry.list()
                self.assertEqual(
                    caught.exception.code, "repository.registry_unreadable")

    def test_existing_matching_clone_is_registered_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "repos" / "acme" / "widget"
            destination.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(destination)], check=True)
            subprocess.run([
                "git", "-C", str(destination), "remote", "add", "origin",
                "https://github.com/acme/widget.git",
            ], check=True)
            marker = destination / "KEEP"
            marker.write_text("owned by operator", encoding="utf-8")
            registry = RepositoryRegistry(
                root / "state", clone_root=root / "repos")
            job = registry.start_link("acme/widget")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                current = registry.job(job["id"])
                if current and current["status"] not in {"queued", "cloning"}:
                    break
                time.sleep(.01)
            self.assertEqual(current["status"], "linked")
            self.assertEqual(marker.read_text(encoding="utf-8"),
                             "owned by operator")
            self.assertEqual(registry.list()[0]["slug"], "acme/widget")

    def test_planning_snapshot_is_immutable_without_touching_dirty_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            publisher = root / "publisher"
            selected = root / "selected"
            subprocess.run(["git", "init", "--bare", "-q", remote], check=True)
            subprocess.run(["git", "clone", "-q", str(remote), publisher],
                           check=True)
            subprocess.run(["git", "-C", publisher, "config", "user.name", "t"],
                           check=True)
            subprocess.run(["git", "-C", publisher, "config", "user.email", "t@t"],
                           check=True)
            (publisher / "tracked").write_text("one\n")
            subprocess.run(["git", "-C", publisher, "add", "tracked"], check=True)
            subprocess.run(["git", "-C", publisher, "commit", "-qm", "one"],
                           check=True)
            subprocess.run(["git", "-C", publisher, "push", "-q", "origin", "HEAD"],
                           check=True)
            subprocess.run(["git", "clone", "-q", str(remote), selected],
                           check=True)
            stale = subprocess.run(
                ["git", "-C", selected, "rev-parse", "HEAD"], check=True,
                capture_output=True, text=True).stdout.strip()
            (selected / "tracked").write_text("dirty user work\n")
            (selected / "untracked").write_text("keep me\n")
            (publisher / "tracked").write_text("two\n")
            subprocess.run(["git", "-C", publisher, "commit", "-qam", "two"],
                           check=True)
            subprocess.run(["git", "-C", publisher, "push", "-q"], check=True)
            current = subprocess.run(
                ["git", "-C", publisher, "rev-parse", "HEAD"], check=True,
                capture_output=True, text=True).stdout.strip()
            github_url = "https://github.com/acme/widget.git"
            subprocess.run(
                ["git", "-C", selected, "remote", "set-url", "origin", github_url],
                check=True)
            state = root / "state"
            registry = RepositoryRegistry(state)
            registry._save({"acme/widget": {
                "slug": "acme/widget", "root": str(selected),
                "source": "github", "status": "linked",
            }})
            gitconfig = root / "gitconfig"
            gitconfig.write_text(
                f'[url "file://{remote}"]\n'
                f'\tinsteadOf = {github_url}\n')
            before = subprocess.run(
                ["git", "-C", selected, "status", "--porcelain"],
                check=True, capture_output=True, text=True).stdout
            with mock.patch.dict(os.environ, {
                    "GIT_CONFIG_GLOBAL": str(gitconfig)}):
                first = registry.prepare_planning_snapshot(
                    selected, "planning-job-0001")
            managed = Path(first["snapshot_root"])
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", managed, "rev-parse", "HEAD"], check=True,
                    capture_output=True, text=True).stdout.strip(),
                current)
            self.assertEqual(subprocess.run(
                ["git", "-C", managed, "status", "--porcelain",
                 "--untracked-files=all", "--ignored=matching"],
                check=True, capture_output=True, text=True).stdout, "")
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", selected, "rev-parse", "HEAD"], check=True,
                    capture_output=True, text=True).stdout.strip(),
                stale)
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", selected, "status", "--porcelain"],
                    check=True, capture_output=True, text=True).stdout,
                before)
            self.assertEqual(first["canonical_root"], str(selected.resolve()))
            self.assertEqual(first["commit"], current)
            with mock.patch.dict(os.environ, {
                    "GIT_CONFIG_GLOBAL": str(gitconfig)}):
                retried = registry.prepare_planning_snapshot(
                    selected, "planning-job-0001")
                with ThreadPoolExecutor(max_workers=2) as pool:
                    second, third = list(pool.map(
                        lambda job: registry.prepare_planning_snapshot(
                            selected, job),
                        ("planning-job-0002", "planning-job-0003")))
            self.assertEqual(retried, first)
            self.assertNotEqual(
                second["snapshot_root"], first["snapshot_root"])
            self.assertEqual(
                len({first["snapshot_root"], second["snapshot_root"],
                     third["snapshot_root"]}), 3)
            self.assertEqual(second["commit"], current)
            # A failed attempt that left its snapshot dirty no longer
            # strands every retry of the same job (idea 01M3SVY87M).
            (managed / "left-by-a-failed-attempt").write_text("dirty\n")
            with mock.patch.dict(os.environ, {
                    "GIT_CONFIG_GLOBAL": str(gitconfig)}):
                fresh = registry.prepare_planning_snapshot(
                    selected, "planning-job-0001")
            self.assertEqual(
                (fresh["snapshot_root"], fresh["commit"]),
                (first["snapshot_root"], current))
            self.assertFalse((managed / "left-by-a-failed-attempt").exists())
            self.assertEqual(subprocess.run(
                ["git", "-C", managed, "status", "--porcelain",
                 "--untracked-files=all", "--ignored=matching"],
                check=True, capture_output=True, text=True).stdout, "")
            real_replace = os.replace
            failures = {"remaining": 1}

            def fail_manifest_once(source, destination):
                if (failures["remaining"]
                        and Path(destination).name == "manifest.json"):
                    failures["remaining"] -= 1
                    raise OSError("injected manifest durability failure")
                return real_replace(source, destination)

            with mock.patch.dict(os.environ, {
                    "GIT_CONFIG_GLOBAL": str(gitconfig)}), mock.patch(
                        "agentos.repositories.os.replace",
                        side_effect=fail_manifest_once):
                with self.assertRaises(OSError):
                    registry.prepare_planning_snapshot(
                        selected, "planning-job-0004")
            failed_root = state / "planning-snapshots" / "planning-job-0004"
            self.assertFalse(failed_root.exists())
            with mock.patch.dict(os.environ, {
                    "GIT_CONFIG_GLOBAL": str(gitconfig)}):
                recovered = registry.prepare_planning_snapshot(
                    selected, "planning-job-0004")
            self.assertEqual(recovered["commit"], current)
            proposal = {"kind": "proposal", "text": "Ready.", "mission": {
                "goal": "Use the immutable planning source",
                "outcome": "The mission is bound to the fetched commit",
                "why": "Planning must not inspect dirty user files",
                "included_scope": ["planning source"],
                "excluded_scope": ["user checkout mutation"],
                "writable_paths": ["agentos/repositories.py"],
                "verification_commands": [[
                    "python3", "-m", "unittest", "tests.test_creator_flow"]],
                "network": False,
                "limits": {"timeout_seconds": 1800, "max_files": 2,
                           "max_diff_lines": 300},
                "delivery": {"title": "Bind planning source"},
                "success_criteria": ["Mission keeps the canonical root"],
                "risks": [], "size_judgment": "small-code", "executor": None,
                "planning_effort": None, "reviewer_tier": None,
            }}

            class Transport:
                engine_id = "stub"

                def __init__(self):
                    self.workdir = None

                def run_turn(self, *, workdir, **_kwargs):
                    self.workdir = workdir
                    return OracleTurn(
                        "stub", "thread", json.dumps(proposal), 5, "")

            graph = self.graph
            transport = Transport()
            planned = Planner(
                graph, {"stub": transport},
                execution_engines={"codex"}).start(
                    idea_text="Plan safely", repo_root=str(selected),
                    engine="stub", planning_snapshot=second)
            mission = graph.require(planned["mission_id"])
            self.assertEqual(
                mission.payload["repository"]["root"],
                str(selected.resolve()))
            self.assertEqual(
                mission.payload["repository"]["base_commit"], current)
            self.assertEqual(
                transport.workdir, Path(second["snapshot_root"]))
            listed = registry.list(discovered=[{
                "root": str(root / "other"), "slug": "acme/widget",
            }, {"root": str(root / "root-only")}])
            self.assertEqual(
                [row["slug"] for row in listed if row.get("slug")],
                ["acme/widget"])
            self.assertTrue(any(
                row["root"] == str(root / "root-only") for row in listed))

    def test_github_remote_forms_share_one_slug_observation(self):
        remotes = (
            "https://github.com/acme/widget.git",
            "git@github.com:acme/widget.git",
            "ssh://git@github.com/acme/widget.git",
            "https://github.com/Acme/Widget.git",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", "-b", "main", root],
                           check=True)
            subprocess.run(["git", "-C", root, "config", "user.name", "t"],
                           check=True)
            subprocess.run(["git", "-C", root, "config", "user.email", "t@t"],
                           check=True)
            (root / "tracked").write_text("one\n")
            subprocess.run(["git", "-C", root, "add", "tracked"], check=True)
            subprocess.run(["git", "-C", root, "commit", "-qm", "one"],
                           check=True)
            for remote in remotes:
                with self.subTest(remote=remote):
                    subprocess.run(
                        ["git", "-C", root, "remote", "remove", "origin"],
                        check=False, capture_output=True)
                    subprocess.run(
                        ["git", "-C", root, "remote", "add", "origin", remote],
                        check=True)
                    self.assertEqual(github_slug(remote), "acme/widget")
                    self.assertEqual(
                        observe_repository(root)["slug"], "acme/widget")

    def test_verified_identity_is_repository_authority_across_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def make_checkout(name, remote=None):
                checkout = root / name
                subprocess.run(
                    ["git", "init", "-q", "-b", "main", checkout], check=True)
                if remote is not None:
                    subprocess.run(
                        ["git", "-C", checkout, "remote", "add", "origin",
                         remote], check=True)
                return checkout

            service = MissionService.__new__(MissionService)
            service.state_root = root
            service._merge_locks = {}
            service._merge_locks_guard = threading.RLock()
            service._repository_alias_map_path = (
                root / "repository-aliases.json")
            service._repository_identity_cache = {}

            # A matching payload slug across two fictitious, non-git roots no
            # longer buys shared authority: canonical identity ignores the
            # unverified slug field and falls back to each distinct root.
            first = {"root": "/checkouts/one", "slug": "Acme/Widget"}
            second = {"root": "/checkouts/two", "slug": "acme/widget"}
            self.assertNotEqual(
                service._repository_authority(first),
                service._repository_authority(second))
            self.assertIsNot(
                service._repo_merge_lock(first),
                service._repo_merge_lock(second))

            # Two real checkouts whose live git origins are different
            # spellings of the same repository still resolve to one
            # canonical identity and share a merge lock, even though their
            # payload slugs disagree.
            https_checkout = make_checkout(
                "https-form", "https://github.com/acme/widget.git")
            scp_checkout = make_checkout(
                "scp-form", "git@github.com:Acme/Widget.git")
            same_origin_a = {
                "root": str(https_checkout), "slug": "unrelated/one"}
            same_origin_b = {
                "root": str(scp_checkout), "slug": "unrelated/two"}
            self.assertEqual(
                service._repository_authority(same_origin_a),
                service._repository_authority(same_origin_b))
            self.assertIs(
                service._repo_merge_lock(same_origin_a),
                service._repo_merge_lock(same_origin_b))

            # Two real checkouts with genuinely different origins do not
            # share a lock merely because a forged payload slug claims they
            # are the same repository.
            forged_checkout_a = make_checkout(
                "forged-a", "https://github.com/acme/widget.git")
            forged_checkout_b = make_checkout(
                "forged-b", "https://github.com/other/project.git")
            forged_a = {"root": str(forged_checkout_a), "slug": "forged/same"}
            forged_b = {"root": str(forged_checkout_b), "slug": "forged/same"}
            self.assertNotEqual(
                service._repository_authority(forged_a),
                service._repository_authority(forged_b))
            self.assertIsNot(
                service._repo_merge_lock(forged_a),
                service._repo_merge_lock(forged_b))


class OutcomeReceiptTest(NativeGraphCase):
    def case_graph(self, label):
        """A graph on a workspace of its own, as each case once had its own file."""
        scope, _reader, project, _private = scoped_identity(self.admin, f"{self.id()}:{label}")
        return ProjectGraph(self.database, scope, project)

    def test_completion_certificate_fixtures(self):
        fixture_path = (Path(__file__).parent / "fixtures"
                        / "completion_certificate" / "cases.json")
        fixture = json.loads(fixture_path.read_text())
        cases = fixture["cases"]
        self.assertEqual(
            [case["name"] for case in cases],
            ["full", "partial", "stale", "fast-lane", "device-required",
             "zero-diff", "binary", "historical"],
        )
        for case in cases:
            with self.subTest(case=case["name"]):
                graph = self.case_graph(case["name"])
                mission = graph.put_node(
                    "Mission", case["mission"], {"creator": "test"},
                    node_id=f"mission-{case['name']}")
                run = graph.put_node(
                    "Run", {"engine": "codex"}, {"creator": "test"},
                    node_id=f"run-{case['name']}")
                graph.put_edge(mission.id, run.id, "executed_as")
                for row in case.get("evidence", []):
                    node = graph.put_node(
                        "Evidence", row["payload"],
                        {"creator": row.get("creator", "agentos")},
                        node_id=row["id"])
                    graph.put_edge(run.id, node.id, "produced")
                for row in case.get("reviews", []):
                    node = graph.put_node(
                        "Review", row["payload"],
                        {"creator": row.get("creator", "overseer")},
                        node_id=row["id"])
                    graph.put_edge(run.id, node.id, "reviewed_by")
                for row in case.get("events", []):
                    node = graph.put_node(
                        "Event", row["payload"],
                        {"creator": row.get("creator", "owner")},
                        node_id=row["id"])
                    graph.put_edge(mission.id, node.id, "produced")
                actual = completion_certificate(
                    graph, collect_mission_bundle(graph, mission.id),
                    mission_snapshot=(case["state"], run.id),
                    candidate_binding=case.get("candidate_binding"))
                self.assertEqual(actual, fixture["expected"][case["name"]])
                self.assertEqual(
                    len(actual["criteria"]),
                    len(case["mission"]["success_criteria"]))
                self.assertEqual(
                    set(row["classification"] for row in actual["criteria"])
                    - CERTIFICATE_CLASSIFICATIONS,
                    set())

    def test_already_satisfied_requires_its_bound_no_change_evidence(self):
        graph = self.graph
        mission = graph.put_node(
            "Mission", {"goal": "keep the existing outcome"},
            {"creator": "test"})
        run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(mission.id, run.id, "executed_as")
        unrelated = graph.put_node(
            "Evidence", {"passed": True}, {"creator": "test"})
        graph.put_edge(run.id, unrelated.id, "produced")

        missing = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=("ALREADY_SATISFIED", run.id))

        self.assertEqual(missing["overall"], "already_satisfied")
        self.assertEqual(
            missing["claims"]["verified"]["status"], "not_recorded")
        self.assertEqual(missing["residual_risk"], ["verified"])

        bound = graph.put_node("Evidence", {
            "passed": True,
            "already_satisfied_claim": {
                "reason": "already present",
                "verified_by": "replayed verification commands",
            },
        }, {"creator": "test"})
        graph.put_edge(run.id, bound.id, "produced")
        confirmed = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=("ALREADY_SATISFIED", run.id))

        self.assertEqual(
            confirmed["claims"]["verified"]["status"], "confirmed")
        # No deploy attestation for the base: not applicable, never
        # unresolved work.
        self.assertEqual(
            confirmed["claims"]["deployed"]["status"], "not_applicable")
        self.assertNotIn("deployed", confirmed["residual_risk"])
        base = "b" * 40
        mission_with_base = graph.put_node(
            "Mission", {"goal": "keep the existing outcome",
                        "repository": {"base_commit": base}},
            {"creator": "test"})
        graph.put_edge(mission_with_base.id, run.id, "executed_as")
        other = graph.put_node("Receipt", {
            "effect": "deploy", "run": "other-run",
            "merge_commit": "c" * 40, "deployed_commit": "d" * 40,
        }, {"creator": "agentos"})
        attested = graph.put_node("Receipt", {
            "effect": "deploy", "run": "other-run",
            "merge_commit": "a" * 40, "deployed_commit": base,
        }, {"creator": "agentos"})
        deployed = outcome_receipt(
            graph, collect_mission_bundle(graph, mission_with_base.id),
            mission_snapshot=("ALREADY_SATISFIED", run.id))
        self.assertEqual(deployed["overall"], "already_satisfied")
        self.assertEqual(
            deployed["claims"]["deployed"]["status"], "confirmed")
        self.assertEqual(
            deployed["claims"]["deployed"]["evidence_refs"], [attested.id])
        self.assertNotIn(other.id, deployed["claims"]["deployed"]["evidence_refs"])
        self.assertEqual(
            deployed["claims"]["merged"]["status"], "not_applicable")
        self.assertEqual(
            confirmed["claims"]["verified"]["evidence_refs"],
            [bound.id])
        self.assertEqual(confirmed["residual_risk"], [])

    def test_closed_unmerged_receipt_is_a_stopped_outcome(self):
        graph = self.graph
        mission = graph.put_node(
            "Mission", {"goal": "ship a useful change"},
            {"creator": "test"})
        run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(mission.id, run.id, "executed_as")
        pull_request = graph.put_node(
            "PullRequest", {
                "url": "https://github.com/acme/widget/pull/1",
            }, {"creator": "test"})
        graph.put_edge(run.id, pull_request.id, "delivered_as")
        closure = graph.put_node(
            "Receipt", {
                "effect": "pull_request_closed",
                "run": run.id,
                "pull_request_state": "CLOSED",
                "merged": False,
            }, {"creator": "test"})
        graph.put_edge(closure.id, pull_request.id, "receipt_of")

        receipt = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=("CANCELLED", run.id))

        self.assertEqual(receipt["overall"], "stopped")
        self.assertEqual(
            receipt["claims"]["merged"]["status"], "not_applicable")
        self.assertEqual(
            receipt["claims"]["deployed"]["status"], "not_applicable")
        self.assertEqual(
            receipt["claims"]["merged"]["evidence_refs"],
            [closure.id])
        self.assertEqual(receipt["unresolved_work"], [])
        self.assertIsNone(receipt["recovery"])

        deploy = graph.put_node(
            "Receipt", {
                "effect": "deploy",
                "run": run.id,
                "status": "healthy",
            }, {"creator": "test"})
        stopped_with_deploy = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=("CANCELLED", run.id))
        self.assertEqual(stopped_with_deploy["overall"], "stopped")
        self.assertEqual(
            stopped_with_deploy["claims"]["deployed"]["status"],
            "confirmed")
        self.assertEqual(
            stopped_with_deploy["claims"]["deployed"]["evidence_refs"],
            [deploy.id])

        merge = graph.put_node(
            "Receipt", {
                "effect": "merge",
                "run": run.id,
                "merge_commit": "abc123",
            }, {"creator": "test"})
        # Canonical MERGED state is the sole merged source (#418); a
        # merge Receipt alone no longer overrides a CANCELLED snapshot.
        merged = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=("MERGED", run.id))
        self.assertEqual(merged["overall"], "merged")
        self.assertEqual(
            merged["claims"]["merged"]["status"], "confirmed")
        self.assertEqual(
            merged["claims"]["merged"]["evidence_refs"], [merge.id])
        self.assertEqual(
            merged["claims"]["deployed"]["status"], "confirmed")

        generic_mission = graph.put_node(
            "Mission", {"goal": "generic cancellation"},
            {"creator": "test"})
        generic_run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(
            generic_mission.id, generic_run.id, "executed_as")
        for malformed in (
            {
                "effect": "pull_request_closed",
                "run": generic_run.id,
                "pull_request_state": "OPEN",
                "merged": False,
            },
            {
                "effect": "pull_request_closed",
                "run": generic_run.id,
                "pull_request_state": "CLOSED",
                "merged": True,
            },
        ):
            graph.put_node("Receipt", malformed, {"creator": "test"})
        generic = outcome_receipt(
            graph,
            collect_mission_bundle(graph, generic_mission.id),
            mission_snapshot=("CANCELLED", generic_run.id))
        self.assertEqual(generic["overall"], "failed")
        self.assertEqual(
            generic["unresolved_work"],
            ["Requested outcome was not completed."])
        self.assertIsNotNone(generic["recovery"])

        unlinked_mission = graph.put_node(
            "Mission", {"goal": "unlinked closure"},
            {"creator": "test"})
        unlinked_run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(
            unlinked_mission.id, unlinked_run.id, "executed_as")
        graph.put_node(
            "Receipt", {
                "effect": "pull_request_closed",
                "run": unlinked_run.id,
                "pull_request_state": "CLOSED",
                "merged": False,
            }, {"creator": "test"})
        unlinked = outcome_receipt(
            graph,
            collect_mission_bundle(graph, unlinked_mission.id),
            mission_snapshot=("CANCELLED", unlinked_run.id))
        self.assertEqual(unlinked["overall"], "failed")

        foreign_mission = graph.put_node(
            "Mission", {"goal": "foreign closure"},
            {"creator": "test"})
        foreign_run = graph.put_node(
            "Run", {"engine": "claude"}, {"creator": "test"})
        graph.put_edge(
            foreign_mission.id, foreign_run.id, "executed_as")
        foreign_pr = graph.put_node(
            "PullRequest", {
                "url": "https://github.com/acme/widget/pull/2",
            }, {"creator": "test"})
        graph.put_edge(
            foreign_run.id, foreign_pr.id, "delivered_as")
        subject_mission = graph.put_node(
            "Mission", {"goal": "subject closure"},
            {"creator": "test"})
        subject_run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(
            subject_mission.id, subject_run.id, "executed_as")
        foreign_closure = graph.put_node(
            "Receipt", {
                "effect": "pull_request_closed",
                "run": subject_run.id,
                "pull_request_state": "CLOSED",
                "merged": False,
            }, {"creator": "test"})
        graph.put_edge(
            foreign_closure.id, foreign_pr.id, "receipt_of")
        foreign_link = outcome_receipt(
            graph,
            collect_mission_bundle(graph, subject_mission.id),
            mission_snapshot=("CANCELLED", subject_run.id))
        self.assertEqual(foreign_link["overall"], "failed")

    def test_receipt_confirms_only_recorded_claims(self):
        graph = self.graph
        mission = graph.put_node(
            "Mission", {"goal": "ship a useful change"},
            {"creator": "test"})
        run = graph.put_node("Run", {"engine": "codex"},
                             {"creator": "test"})
        graph.put_edge(mission.id, run.id, "executed_as")
        evidence = graph.put_node(
            "Evidence", {
                "passed": True,
                "observations": [{"argv": ["python3", "-m", "unittest"],
                                  "exit_code": 0}],
            },
            {"creator": "test"})
        graph.put_edge(run.id, evidence.id, "produced")
        review = graph.put_node(
            "Review", {
                "approve": True,
                "verdict": "approved",
                "reviewer_engine": "claude",
            },
            {"creator": "test"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        pr = graph.put_node(
            "PullRequest", {"url": "https://github.com/acme/widget/pull/1"},
            {"creator": "test"})
        graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=("DRAFT_READY", run.id))
        self.assertEqual(receipt["overall"], "draft_ready")
        self.assertEqual(
            receipt["claims"]["verified"]["status"], "confirmed")
        self.assertEqual(
            receipt["claims"]["pull_request"]["status"], "confirmed")
        self.assertEqual(
            receipt["claims"]["independently_reviewed"]["status"],
            "confirmed")
        self.assertEqual(
            receipt["claims"]["merged"]["status"], "not_recorded")
        self.assertEqual(
            receipt["claims"]["deployed"]["status"], "not_recorded")
        self.assertEqual(
            receipt["claims"]["owner_accepted"]["status"],
            "not_recorded")
        self.assertEqual(receipt["unresolved_work"], [])
        self.assertEqual(receipt["residual_risk"], [])

        skipped_mission = graph.put_node(
            "Mission", {"goal": "fast path"}, {"creator": "test"})
        skipped_run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(
            skipped_mission.id, skipped_run.id, "executed_as")
        skipped = graph.put_node(
            "Evidence", {
                "passed": True,
                "observations": [],
                "skipped": {"verification": True,
                            "review": True,
                            "reason": "workflow.mode=fast"},
            },
            {"creator": "test"})
        graph.put_edge(skipped_run.id, skipped.id, "produced")
        skipped_pr = graph.put_node(
            "PullRequest", {
                "url": "https://github.com/acme/widget/pull/2",
            }, {"creator": "test"})
        graph.put_edge(
            skipped_run.id, skipped_pr.id, "delivered_as")
        skipped_receipt = outcome_receipt(
            graph,
            collect_mission_bundle(graph, skipped_mission.id),
            mission_snapshot=("DRAFT_READY", skipped_run.id))
        self.assertEqual(
            skipped_receipt["claims"]["verified"]["status"],
            "not_recorded")
        self.assertEqual(
            skipped_receipt["claims"]["independently_reviewed"][
                "status"],
            "not_recorded")
        self.assertEqual(
            skipped_receipt["claims"]["pull_request"]["status"],
            "confirmed")
        self.assertEqual(skipped_receipt["unresolved_work"], [])
        self.assertEqual(skipped_receipt["residual_risk"], [])

    def test_receipt_requires_known_distinct_reviewer_for_independence(self):
        graph = self.graph
        for label, review_payload in (
            ("same engine", {
                "approve": True,
                "reviewer_engine": "codex",
                "fallback_from": [{
                    "engine": "claude",
                    "error_code": "oracle.unavailable",
                }],
            }),
            ("unknown reviewer", {"approve": True}),
        ):
            with self.subTest(label=label):
                mission = graph.put_node(
                    "Mission", {"goal": f"ship with {label}"},
                    {"creator": "test"})
                run = graph.put_node(
                    "Run", {"engine": "codex"}, {"creator": "test"})
                graph.put_edge(
                    mission.id, run.id, "executed_as")
                evidence = graph.put_node(
                    "Evidence", {"passed": True},
                    {"creator": "test"})
                graph.put_edge(run.id, evidence.id, "produced")
                review = graph.put_node(
                    "Review", review_payload, {"creator": "test"})
                graph.put_edge(run.id, review.id, "reviewed_by")
                pull_request = graph.put_node(
                    "PullRequest", {
                        "url": f"https://example.test/{label}",
                    }, {"creator": "test"})
                graph.put_edge(
                    run.id, pull_request.id, "delivered_as")

                receipt = outcome_receipt(
                    graph,
                    collect_mission_bundle(graph, mission.id),
                    mission_snapshot=("DRAFT_READY", run.id),
                )

                claim = receipt["claims"]["independently_reviewed"]
                self.assertEqual(claim["status"], "not_recorded")
                self.assertEqual(claim["evidence_refs"], [review.id])
                self.assertEqual(
                    receipt["residual_risk"],
                    ["independently reviewed"],
                )

    def _verified_claim(self, graph, evidence_payloads, *,
                         state="DRAFT_READY", goal="ship a useful change"):
        """Build one mission/run bound to `evidence_payloads` (in the given
        chronological order) and return (receipt, evidence nodes)."""
        mission = graph.put_node("Mission", {"goal": goal}, {"creator": "test"})
        run = graph.put_node("Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(mission.id, run.id, "executed_as")
        nodes = []
        for payload in evidence_payloads:
            node = graph.put_node("Evidence", payload, {"creator": "test"})
            graph.put_edge(run.id, node.id, "produced")
            nodes.append(node)
        receipt = outcome_receipt(
            graph, collect_mission_bundle(graph, mission.id),
            mission_snapshot=(state, run.id))
        return receipt, nodes

    def test_verification_claim_is_decided_by_the_latest_bound_evidence(self):
        graph = self.graph
        with self.subTest("pass_then_fail"):
            receipt, (passing, failing) = self._verified_claim(graph, [
                {"manifest_digest": "m1", "head_commit": "h1",
                 "passed": True},
                {"manifest_digest": "m1", "head_commit": "h1",
                 "passed": False},
            ])
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "failed")
            self.assertEqual(claim["evidence_refs"], [failing.id])

        with self.subTest("fail_then_pass"):
            receipt, (failing, passing) = self._verified_claim(graph, [
                {"manifest_digest": "m1", "head_commit": "h1",
                 "passed": False},
                {"manifest_digest": "m1", "head_commit": "h1",
                 "passed": True},
            ])
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "confirmed")
            self.assertEqual(claim["evidence_refs"], [passing.id])

        with self.subTest("contradictory_single_node_fails_closed"):
            receipt, (contradictory,) = self._verified_claim(
                graph, [{"exit_code": 0, "status": "failed"}])
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "failed")
            self.assertEqual(claim["evidence_refs"], [contradictory.id])

        with self.subTest("non_decisive_evidence_cannot_displace"):
            receipt, (passing, informational) = self._verified_claim(
                graph, [{"passed": True}, {"observations": []}])
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "confirmed")
            self.assertEqual(claim["evidence_refs"], [passing.id])

        with self.subTest("stale_manifest_and_wrong_head_excluded"):
            receipt, (stale_manifest, wrong_head, current, unbound) = (
                self._verified_claim(graph, [
                    {"manifest_digest": "m0", "head_commit": "h1",
                     "passed": False},
                    {"manifest_digest": "m1", "head_commit": "h0",
                     "passed": False},
                    {"manifest_digest": "m1", "head_commit": "h1",
                     "passed": True},
                    {"passed": False},
                ]))
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "confirmed")
            self.assertEqual(claim["evidence_refs"], [current.id])

        with self.subTest("skipped_new_candidate_invalidates_prior"):
            receipt, (stale_pass, skipped_current) = (
                self._verified_claim(graph, [
                    {"manifest_digest": "m1", "head_commit": "h1",
                     "passed": True},
                    {"manifest_digest": "m2", "head_commit": "h2",
                     "passed": True,
                     "skipped": {"verification": True}},
                ]))
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "not_recorded")
            self.assertEqual(claim["evidence_refs"], [])

        with self.subTest("missing_candidate_head_fails_closed"):
            receipt, (old_head, missing_head) = self._verified_claim(
                graph, [
                    {"manifest_digest": "m1", "head_commit": "h1",
                     "passed": True},
                    {"manifest_digest": "m1", "observations": []},
                ])
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "not_recorded")
            self.assertEqual(claim["evidence_refs"], [])

        with self.subTest("already_satisfied_uses_latest_decisive"):
            receipt, (earlier, later) = self._verified_claim(
                graph, [
                    {"passed": True, "already_satisfied_claim": {
                        "reason": "already present",
                        "verified_by": "replayed verification commands"}},
                    {"passed": False, "already_satisfied_claim": {
                        "reason": "reconfirmed after retry",
                        "verified_by": "replayed verification commands"}},
                ],
                state="ALREADY_SATISFIED",
                goal="keep the existing outcome")
            self.assertEqual(receipt["overall"], "already_satisfied")
            claim = receipt["claims"]["verified"]
            self.assertEqual(claim["status"], "failed")
            self.assertEqual(claim["evidence_refs"], [later.id])
            self.assertEqual(receipt["residual_risk"], [])

    def test_latest_decision_preserves_service_evidence_pack_projection(self):
        graph = self.graph
        mission = self.mission(ulid(), goal="ship a useful change")
        run = graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        graph.put_edge(mission.id, run.id, "executed_as")
        earlier = graph.put_node("Evidence", {
            "manifest_digest": "m1", "head_commit": "h1",
            "passed": False,
        }, {"creator": "test"})
        deciding = graph.put_node("Evidence", {
            "manifest_digest": "m1", "head_commit": "h1",
            "passed": True,
        }, {"creator": "test"})
        graph.put_edge(run.id, earlier.id, "produced")
        graph.put_edge(run.id, deciding.id, "produced")
        # The recorded run reaches DRAFT_READY through the workflow.
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                     ("DRAFT_READY", "delivered"), run_id=run.id)
        service = self.make_service()

        pack = service.evidence_pack(mission.id)

        self.assertEqual(pack["format"], "agentos-evidence-pack")
        self.assertEqual(pack["format_version"], 1)
        self.assertEqual(pack["mission"]["state"], "DRAFT_READY")
        self.assertEqual(
            [row["id"] for row in pack["runs"][0]["evidence"]],
            [earlier.id, deciding.id])
        self.assertEqual(
            pack["runs"][0]["changed_file_manifest"]["digest"], "m1")
        claim = pack["outcome_receipt"]["claims"]["verified"]
        self.assertEqual(claim["status"], "confirmed")
        self.assertEqual(claim["evidence_refs"], [deciding.id])


class RetireOriginIdeaTest(NativeGraphCase):
    """ALREADY_SATISFIED (T2's no-op terminal) retires the origin idea it
    proves already delivered, so the backlog stops carrying a completed-work
    twin — best-effort, exactly like the failure-memory writer: it must
    never strand or fail the transition it closes out."""

    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()
        self.versions = {}

    def _idea(self, *, status: str = "queued") -> str:
        idea = self.graph.put_node(
            "Idea", {"statement": "add the widget", "status": status},
            {"creator": "test"},
        )
        return idea.id

    def _mission(self, idea_id: str | None) -> str:
        """A Mission at VERIFYING, reached through the workflow."""
        payload = {"engine": "stub", "repository": {}}
        if idea_id is not None:
            payload["work_binding"] = {"work_id": idea_id}
        mission_id = ulid()
        self.mission(mission_id, goal="widget delivered", payload=payload)
        self.advance(mission_id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"))
        self.versions[mission_id] = self.service.reducer.current(mission_id)[1]
        return mission_id

    def assert_satisfied_once(self, mission_id: str) -> None:
        """ALREADY_SATISFIED, exactly one transition after the fixture state."""
        self.assertEqual(
            self.service.reducer.current(mission_id),
            ("ALREADY_SATISFIED", self.versions[mission_id] + 1))

    def _events(self, kind: str) -> list:
        return [
            node for node in self.graph.nodes_of_type("Event", limit=1000)
            if node.payload.get("kind") == kind
        ]

    def test_already_satisfied_retires_the_origin_idea(self) -> None:
        idea_id = self._idea()
        mission_id = self._mission(idea_id)
        result = self.service._observe(
            mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
            blocked="AGENTOS-NO-CHANGES: already delivered in #42")

        self.assertIn(wf.EFFECT_RETIRE_ORIGIN_IDEA, result.effects)
        head = self.graph.head_of(idea_id)
        self.assertEqual(head.payload["status"], "retired")
        self.assertIn(mission_id, head.payload["retirement_reason"])
        self.assertIn(
            "already delivered in #42", head.payload["retirement_reason"])
        self.assert_satisfied_once(mission_id)

    def test_retirement_is_append_only_superseding(self) -> None:
        idea_id = self._idea()
        mission_id = self._mission(idea_id)
        self.service._observe(
            mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
            blocked="AGENTOS-NO-CHANGES: no-op")

        head = self.graph.head_of(idea_id)
        self.assertNotEqual(head.id, idea_id)
        superseded = [
            node for _, node in self.graph.neighbors(
                head.id, edge_type="supersedes", direction="out")
        ]
        self.assertEqual([node.id for node in superseded], [idea_id])
        original = self.graph.get(idea_id)
        self.assertEqual(original.payload.get("status"), "queued")

    def test_already_retired_origin_does_not_strand_the_transition(self) -> None:
        idea_id = self._idea(status="retired")
        mission_id = self._mission(idea_id)
        self.service._observe(
            mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
            blocked="AGENTOS-NO-CHANGES: no-op")

        self.assert_satisfied_once(mission_id)
        head = self.graph.head_of(idea_id)
        self.assertEqual(head.id, idea_id)
        skipped = self._events("workflow.retire_origin_idea_skipped")
        self.assertEqual(skipped[-1].payload["reason"], "idea.already_retired")

    def test_mid_planning_origin_does_not_strand_the_transition(self) -> None:
        idea_id = self._idea(status="planning")
        mission_id = self._mission(idea_id)
        # A planning job for the Idea whose current attempt is running.
        jobs = JobStore(self.database, BlobStore(self.root / "blobs"))
        jobs.accept(self.scope, self.project, job_id="job-1", kind="plan",
                    request={"idea_id": idea_id})
        jobs.claim(self.scope, self.project, "job-1", expected_version=0)

        self.service._observe(
            mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
            blocked="AGENTOS-NO-CHANGES: no-op")

        self.assert_satisfied_once(mission_id)
        head = self.graph.head_of(idea_id)
        self.assertEqual(head.payload["status"], "planning")
        skipped = self._events("workflow.retire_origin_idea_skipped")
        self.assertEqual(skipped[-1].payload["reason"], "idea.planning_active")

    def test_unresolvable_origin_logs_and_completes(self) -> None:
        mission_id = self._mission(None)
        self.service._observe(
            mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
            blocked="AGENTOS-NO-CHANGES: no-op")

        self.assert_satisfied_once(mission_id)
        skipped = self._events("workflow.retire_origin_idea_skipped")
        self.assertEqual(skipped[-1].payload["reason"], "unresolvable_origin")

    def test_transition_effects_never_raise_out_of_close_out(self) -> None:
        idea_id = self._idea()
        mission_id = self._mission(idea_id)
        with mock.patch.object(
                self.service, "retire_idea",
                side_effect=RuntimeError("unexpected graph error")):
            result = self.service._observe(
                mission_id, "ALREADY_SATISFIED", trigger="already_satisfied",
                blocked="AGENTOS-NO-CHANGES: no-op")

        self.assertEqual(result.state, "ALREADY_SATISFIED")
        self.assert_satisfied_once(mission_id)
        skipped = self._events("workflow.retire_origin_idea_skipped")
        self.assertEqual(skipped[-1].payload["reason"], "RuntimeError")
