"""AdmissionController verdicts and evidence on disposable native storage."""
from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
import unittest
from unittest import mock

from agentos import admission as admission_mod
from agentos import policy as policy_mod
from agentos.ids import ulid
from agentos.runner.remote import HostConfigError, RemoteHost
from agentos.storage.admission_assessments import AdmissionAssessmentStore
from agentos.storage.capacity import CapacityStore
from agentos.storage.database import StorageError
from agentos.storage.launch_reservations import LaunchReservationStore
from agentos.storage.process_registry import PostgresProcessRegistry
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service_launch import placement_blocker
from tests.native_case import refuse_sqlite_graph
from agentos.service import (
    AdmissionController,
    MissionService,
    select_least_loaded_host,
)
try:
    from factories import NativeGraphCase, make_application_context
except ModuleNotFoundError:
    from tests.factories import NativeGraphCase, make_application_context


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


RATCHET_PATH = "tools/slopcheck_baselines.json"
PROTECTED_RATCHET_PATHS = ("agentos/service.py", RATCHET_PATH)
ORDINARY_RATCHET_PATHS = ("agentos/oracle/planner.py", RATCHET_PATH)


def _capabilities(states: dict[str, str]):
    def fn() -> dict[str, dict]:
        return {engine: {"state": state} for engine, state in states.items()}
    return fn


def _identity_by_root(repository: dict | str) -> str:
    if isinstance(repository, dict):
        return str(repository.get("root") or "")
    return str(repository or "")


def _disposable_policy(case: unittest.TestCase) -> None:
    store = policy_mod.PolicyStore(
        Path(case.tmp.name) / "policy.json", graph=case.graph)
    case.enterContext(mock.patch.object(policy_mod, "_store", return_value=store))


def _native_placement_context(case, **options):
    """A real MissionService on the case's native graph, hosts in its state root."""
    from agentos.storage.blobs import BlobStore
    from agentos.storage.service import PostgresServicePersistence
    persistence = PostgresServicePersistence(
        case.graph, blobs=BlobStore(case.root / "blobs"),
        host=case.identities.host(case.scope.workspace, "placement fixture"),
        notification_channels=[])
    case.addCleanup(persistence.notifier.close)
    return make_application_context(case.graph, case.root, persistence=persistence, **options)


class AdmissionControllerTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        # Pin the host floor independently of the gate shard's free space.
        self.enterContext(mock.patch(
            "agentos.storage.runtime_health.disk_floor_bytes", return_value=0))
        self.configure_native_state()
        _disposable_policy(self)
        self.host = self.identities.host(self.scope.workspace, "local")
        self.assessments = AdmissionAssessmentStore(self.graph)
        self.capacity = CapacityStore(self.graph, host=self.host)
        self.reservations = self.capacity.reservations
        self.assertIsInstance(self.reservations, LaunchReservationStore)
        self.other_graph = ProjectGraph(self.database, self.scope, self.private)
        self.mission_graphs = {}
        self.bound_checkouts = set()

    def _mission(
        self, *, repository: dict, writable_paths, engine="stub",
        platform_requirement=None, graph=None,
    ):
        graph = graph or self.graph
        payload = {
            "goal": "fixture", "engine": engine, "repository": repository,
            "writable_paths": list(writable_paths),
        }
        if platform_requirement is not None:
            payload["platform_requirement"] = platform_requirement
        binding = (graph.project, repository.get("root"))
        if binding[1] and binding not in self.bound_checkouts:
            self.identities.bind_checkout(self.scope.workspace, self.host,
                                          binding[1], graph.project)
            self.bound_checkouts.add(binding)
        mission = self.mission(ulid().lower(), goal="fixture", payload=payload, graph=graph)
        self.advance(mission.id, ("APPROVED", "approve"), graph=graph)
        self.mission_graphs[mission.id] = graph
        return graph.require(mission.id)

    def _seed_running(self, mission_id: str):
        from agentos.runner.process import ProcessHandle, RunPaths

        graph = self.mission_graphs[mission_id]
        paths = RunPaths(self.root / "runs" / mission_id)
        run = graph.put_node(
            "Run", {"engine": graph.require(mission_id).payload["engine"],
                    "execution_host": "local", "supervisor_pid": 4242,
                    "run_dir": str(paths.run_dir)},
            {"creator": "test", "mission": mission_id})
        graph.put_edge(mission_id, run.id, "executed_as")
        registry = PostgresProcessRegistry(
            self.database, self.scope, graph.project, host=self.host)
        registry.record(ProcessHandle(run.id, 4242, paths))
        self.advance(mission_id, ("RUNNING", "launch"), graph=graph, run_id=run.id)
        return run

    def _controller(
        self, *, engines, capability_states, engine_slots=None,
        repo_slots=None, mission_row=None, placement=None, capacity=None,
    ) -> AdmissionController:
        return AdmissionController(
            graph=self.graph,
            engines=engines,
            engine_capabilities=_capabilities(capability_states),
            engine_health_reason=lambda engine_id, *, capability=None: None,
            canonical_repository_identity=_identity_by_root,
            repository_dispatch_identity=_identity_by_root,
            mission_row=(mission_row or (lambda mission_id: {"run_id": None})),
            eligible_remote=lambda engine_id, running_by_host: None,
            engine_slots=engine_slots or {},
            repo_slots=repo_slots or {},
            active_states=MissionService._ACTIVE_STATES,
            require_durable_storage=True,
            capacity_store=capacity or self.capacity,
            assessment_store=self.assessments,
            launch_reservations=(capacity or self.capacity).reservations,
            placement_blocker=placement or (lambda payload: AdmissionController._disk_blocker()),
        )

    def _admission_evidence(self, kind="admission.assessment"):
        return [
            node for node in self.graph.nodes_of_type(
                "Evidence", limit=1000)
            if node.payload.get("kind") == kind
        ]

    def _assessment_row(self, mission_id):
        with self.database.transaction(self.scope) as conn:
            return conn.execute(
                "SELECT * FROM admission_assessments WHERE project_id=%s AND mission_id=%s",
                (self.project, mission_id)).fetchone()

    def test_canonical_fingerprint_has_exact_fields_and_ordering(self) -> None:
        fields = {
            "kind": "admission.assessment", "mission_id": "M1",
            "run_or_attempt_id": "A1", "repository_identity": "repo",
            "requested_engine": "stub",
            "eligible_placements": [
                {"host": "z", "engine": "stub"},
                {"engine": "stub", "host": "a"},
            ],
            "repository_cap": 2, "engine_caps": {"z": 1, "a": 2},
            "host_caps": {"z": 1, "a": 2},
            "repository_occupancy": 1,
            "engine_occupancy": {"stub": 1},
            "host_occupancy": {"z": 0, "a": 1},
            "blocker_code": "repository_capacity",
            "ready_since": "2026-08-27T00:00:00.000Z",
            "policy_digest": "sha256:policy",
            "chosen_placement": {"slot_identity": "s1", "host": "a",
                                 "engine": "stub"},
        }
        canonical = admission_mod.canonical_admission_payload(**fields)
        self.assertEqual(
            tuple(canonical), admission_mod.ADMISSION_FINGERPRINT_FIELDS)
        reversed_fields = dict(fields)
        reversed_fields["eligible_placements"] = list(reversed(
            fields["eligible_placements"]))
        reversed_fields["engine_caps"] = {"a": 2, "z": 1}
        fingerprint = admission_mod.admission_fingerprint(canonical)
        self.assertEqual(
            fingerprint,
            admission_mod.admission_fingerprint(reversed_fields))
        self.assertEqual(
            fingerprint,
            admission_mod.admission_fingerprint({
                **fields, "observed_at": "ignored", "diagnostic": "ignored"}))
        for name in admission_mod.ADMISSION_FINGERPRINT_FIELDS:
            changed = dict(fields)
            changed[name] = {"changed": name}
            self.assertNotEqual(
                fingerprint, admission_mod.admission_fingerprint(changed),
                name)

    def test_identical_polls_restart_and_consecutive_changes_are_deduped(
        self,
    ) -> None:
        states = {"stub": "disabled"}
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        controller = self._controller(
            engines={"stub": object()}, capability_states=states)

        for _ in range(100):
            controller._admission_assessment(
                mission.id, mission.payload, "stub")
        self.assertEqual(len(self._admission_evidence()), 1)
        original = self._assessment_row(mission.id)
        self.assertEqual(original["version"], 0)

        self.assessments = AdmissionAssessmentStore(self.graph)
        replacement = self._controller(
            engines={"stub": object()}, capability_states=states)
        replacement._admission_assessment(mission.id, mission.payload, "stub")
        self.assertEqual(len(self._admission_evidence()), 1)
        self.assertEqual(self._assessment_row(mission.id), original)

        states["stub"] = "healthy"
        replacement._admission_assessment(mission.id, mission.payload, "stub")
        states["stub"] = "disabled"
        replacement._admission_assessment(mission.id, mission.payload, "stub")
        facts = self._admission_evidence()
        self.assertEqual(len(facts), 3)
        self.assertEqual(facts[0].digest, facts[2].digest)
        current = self._assessment_row(mission.id)
        self.assertEqual(current["version"], 2)
        self.assertEqual(current["fingerprint"], original["fingerprint"])
        self.assertNotEqual(current["evidence_id"], original["evidence_id"])
        self.assertEqual(current["ready_since"], original["ready_since"])

    def test_wait_fact_reconstructs_caps_occupancy_and_unknowns(self) -> None:
        controller = self._controller(
            engines={"stub": object()}, capability_states={"stub": "healthy"},
            engine_slots={"stub": 2}, repo_slots={"default": 1})
        other = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"],
            engine="stub")
        run = self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["src/"])
        controller.mission_row = lambda mission_id: (
            {"run_id": run.id,
             "updated_at": "2026-08-27T00:00:00.000Z"}
            if mission_id in {other.id, mission.id}
            else {"run_id": None})

        assessment = controller._admission_assessment(
            mission.id, mission.payload, "stub")
        fact = self._admission_evidence()[-1].payload
        self.assertEqual(assessment.blocker.split(" (")[0],
                         "queued: repo concurrency cap")
        self.assertEqual(fact["repository_identity"], str(self.project))
        self.assertEqual(fact["requested_engine"], "stub")
        self.assertEqual(fact["repository_cap"], 1)
        self.assertEqual(fact["engine_caps"], {"stub": 2})
        self.assertEqual(fact["host_caps"], {str(self.host): 2})
        self.assertEqual(fact["repository_occupancy"], 1)
        self.assertEqual(fact["engine_occupancy"], 1)
        self.assertEqual(fact["host_occupancy"], {str(self.host): 1})
        self.assertEqual(fact["blocker_code"], "repository_capacity")
        self.assertEqual(
            fact["ready_since"], "2026-08-27T00:00:00.000Z")
        self.assertTrue(str(fact["policy_digest"]).startswith("sha256:"))

        missing = self._mission(repository={}, writable_paths=[])
        unavailable = controller._admission_assessment(
            missing.id, missing.payload, "not-configured")
        for name in (
            "run_or_attempt_id", "repository_identity", "repository_cap",
            "engine_caps", "host_caps", "repository_occupancy",
            "engine_occupancy", "host_occupancy", "ready_since",
            "chosen_placement",
        ):
            self.assertEqual(
                unavailable.evidence_payload[name], {"status": "unknown"},
                name)

    # -- representative _admission_blocker verdicts -------------------------

    def test_engine_unavailable_blocks(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "disabled"},
        )
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertEqual(
            blocker, "queued: engine stub disabled or unavailable")

    def test_protected_prefix_overlap_blocks(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
        )
        other = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["agentos/service.py"])
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["agentos/service.py"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNotNone(blocker)
        self.assertIn("queued: writable-path lease held by", blocker)
        self.assertIn(other.id, blocker)
        self.assertTrue(controller._listed_path_overlap(
            ["agentos/"], ["agentos/service.py"],
            controller.PROTECTED_ADMISSION_PREFIXES))

    def test_protected_path_does_not_taint_shared_ratchet_file(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 4},
            repo_slots={"default": 4},
        )
        other = self._mission(
            repository={"root": "/repo/protected-ratchet"},
            writable_paths=PROTECTED_RATCHET_PATHS)
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/protected-ratchet"},
            writable_paths=ORDINARY_RATCHET_PATHS)
        self.assertIsNone(controller._admission_blocker(
            mission.id, mission.payload, "stub"))

    def test_disk_below_floor_holds_new_execution(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
        )
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        self.assertIsNone(controller._admission_blocker(
            mission.id, mission.payload, "stub"))
        # The class disables the floor; this test pins the default floor.
        floor = mock.patch("agentos.storage.runtime_health.disk_floor_bytes",
                           return_value=10 * 1024 ** 3)
        with floor, mock.patch(
                "agentos.storage.runtime_health.shutil.disk_usage",
                return_value=mock.Mock(free=1024 ** 3)):
            blocker = controller._admission_blocker(
                mission.id, mission.payload, "stub")
        self.assertEqual(
            blocker, "queued: disk below floor (1.0 GiB free < 10 GiB)")
        self.assertEqual(controller._blocker_code(blocker), "disk_floor")
        with floor, mock.patch(
                "agentos.storage.runtime_health.shutil.disk_usage",
                side_effect=OSError("probe unavailable")):
            self.assertIsNone(controller._admission_blocker(
                mission.id, mission.payload, "stub"))

    def test_a_draining_core_release_holds_new_launches(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
        )
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        with mock.patch("agentos.core_release.release_draining", return_value=True):
            blocker = controller._admission_blocker(mission.id, mission.payload, "stub")
        self.assertEqual(blocker, "queued: core release draining (running work finishes first)")
        self.assertEqual(controller._blocker_code(blocker), "release_drain")
        with mock.patch("agentos.core_release.release_draining", return_value=False):
            self.assertIsNone(controller._admission_blocker(mission.id, mission.payload, "stub"))

    def test_a_draining_core_release_holds_native_launches(self) -> None:
        # The native preview once returned before checking the drain.
        controller = self._controller(
            engines={"stub": object()}, capability_states={"stub": "healthy"})
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])

        def blocker():
            return controller._admission_assessment(
                mission.id, mission.payload, "stub", persist=False).blocker
        with mock.patch("agentos.core_release.release_draining", return_value=True):
            self.assertEqual(blocker(), "queued: core release draining (running work finishes first)")
        with mock.patch("agentos.core_release.release_draining", return_value=False):
            self.assertIsNone(blocker())

    def test_repo_cap_blocks(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            repo_slots={"default": 1},
        )
        other = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["src/"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNotNone(blocker)
        self.assertIn("repo concurrency cap (1) held by", blocker)
        self.assertIn(other.id, blocker)

    def test_engine_at_capacity_blocks(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 1},
        )
        other = self._mission(
            repository={"root": "/repo/other"}, writable_paths=["docs/"],
            engine="stub", graph=self.other_graph)
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/mine"}, writable_paths=["src/"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertEqual(blocker, "queued: engine stub at capacity (1)")

    def test_agents_md_hot_file_overlap_blocks(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
        )
        other = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["AGENTS.md"])
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["AGENTS.md"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNotNone(blocker)
        self.assertIn("queued: writable-path lease held by", blocker)
        self.assertIn(other.id, blocker)

    def test_baselines_only_overlap_admits_concurrently(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 2},
        )
        other = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["tools/slopcheck_baselines.json"])
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["tools/slopcheck_baselines.json"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNone(blocker)

    def test_disjoint_hot_file_usage_does_not_serialize(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 5},
        )
        other = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=["tools/slopcheck_baselines.json"])
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["AGENTS.md"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNone(blocker)

    def test_disjoint_product_surfaces_sharing_ratchet_files_admit_concurrently(
        self,
    ) -> None:
        """Two same-repo missions on entirely disjoint product surfaces
        both also declare the ratchet-carrying files
        ``tools/slopcheck_baselines.json`` and ``tools/test_gate.py`` as
        writable (every ratchet-moving mission does) — that shared
        authoring convention must not serialize them."""
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 5},
            repo_slots={"default": 5},
        )
        other = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=[
                "agentos/foo.py", "tests/test_foo.py",
                "tools/slopcheck_baselines.json", "tools/test_gate.py",
            ])
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/one"},
            writable_paths=[
                "agentos/bar.py", "tests/test_bar.py",
                "tools/slopcheck_baselines.json", "tools/test_gate.py",
            ])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNone(blocker)

    def test_guarded_paths_default_includes_admission_module(self) -> None:
        self.assertIn(
            "agentos/admission.py",
            policy_mod.REGISTRY["workflow.guarded_paths"].default)

    def test_clear_verdict_is_none(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
        )
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNone(blocker)

    # -- slot-cap resolution, without a MissionService instance -------------

    def test_repo_slot_cap_resolution(self) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            repo_slots={"default": 2, "github:acme/widget": 5},
        )
        self.assertEqual(
            controller._repo_slot_cap({"slug": "acme/widget"}), 5)
        self.assertEqual(
            controller._repo_slot_cap({"slug": "other/repo"}), 2)

    # -- native capacity is bound to the selected execution host -----------

    def test_engine_at_local_capacity_not_blocked_when_remote_eligible(
        self,
    ) -> None:
        remote = self.identities.host(self.scope.workspace, "studio")
        self.identities.bind_checkout(
            self.scope.workspace, remote, "/repo/mine", self.project)
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 1},
            capacity=CapacityStore(self.graph, host=remote),
        )
        other = self._mission(
            repository={"root": "/repo/other"}, writable_paths=["docs/"],
            engine="stub", graph=self.other_graph)
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/mine"}, writable_paths=["src/"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertIsNone(blocker)

    def test_engine_at_local_capacity_blocked_when_no_remote_eligible(
        self,
    ) -> None:
        controller = self._controller(
            engines={"stub": object()},
            capability_states={"stub": "healthy"},
            engine_slots={"stub": 1},
        )
        other = self._mission(
            repository={"root": "/repo/other"}, writable_paths=["docs/"],
            engine="stub", graph=self.other_graph)
        self._seed_running(other.id)
        mission = self._mission(
            repository={"root": "/repo/mine"}, writable_paths=["src/"])
        blocker = controller._admission_blocker(
            mission.id, mission.payload, "stub")
        self.assertEqual(blocker, "queued: engine stub at capacity (1)")

    def test_darwin_without_compatible_owner_mac_is_stably_unresolved(
        self,
    ) -> None:
        requirement = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": "15.0",
            "capabilities": ["simulator", "xcode"],
        }
        service = _native_placement_context(self, engines={"stub": object()}).service
        service.local_platform = RemoteHost(
            "local", "", "", (), os="linux", architecture="x86_64")
        controller = self._controller(
            engines=service.engines,
            capability_states={"stub": "healthy"},
            placement=lambda payload: placement_blocker(service, payload),
        )
        probe = self.enterContext(mock.patch.object(
            service, "_runs_locally", wraps=service._runs_locally))
        mission = self._mission(
            repository={"root": "/repo/mine"}, writable_paths=["src/"],
            platform_requirement=requirement)

        assessment = controller._admission_assessment(
            mission.id, mission.payload, "stub")

        self.assertEqual(assessment.blocker, (
            "queued: no host advertises os=darwin "
            "architecture=arm64 minimum_version=15.0 "
            "capabilities=simulator,xcode"))
        probe.assert_called_once_with("stub", requirement)
        self.assertEqual(assessment.evidence_payload["eligible_placements"], [])
        self.assertEqual(
            assessment.evidence_payload["blocker_code"],
            "platform_infrastructure_unresolved")

    def test_local_host_advertising_the_platform_is_a_placement(self) -> None:
        from agentos.runner.remote import RemoteHost
        requirement = {"os": "darwin", "architecture": "arm64",
                       "minimum_version": None, "capabilities": ["xcode"]}
        service = _native_placement_context(self, engines={"stub": object()}).service
        controller = self._controller(
            engines=service.engines,
            capability_states={"stub": "healthy"},
            placement=lambda payload: placement_blocker(service, payload),
        )
        service.local_platform = RemoteHost(
            "local", "", "", (), os="darwin", architecture="arm64",
            version="26.4", capabilities=("macos", "xcode"))
        mission = self._mission(
            repository={"root": "/repo/mine"}, writable_paths=["src/"],
            platform_requirement=requirement)

        assessment = controller._admission_assessment(
            mission.id, mission.payload, "stub")

        self.assertIsNone(assessment.blocker)
        self.assertEqual(assessment.evidence_payload["eligible_placements"],
                         [{"engine": "stub", "host": "local"}])

    def test_capacity_admission_reports_the_native_snapshot(self) -> None:
        other = self._mission(
            repository={"root": "/repo/other"}, writable_paths=["docs/"],
            engine="stub", graph=self.other_graph)
        self._seed_running(other.id)
        controller = self._controller(
            engines={"stub": object()}, capability_states={"stub": "healthy"},
            engine_slots={"stub": 2}, repo_slots={"default": 5})
        mission = self._mission(
            repository={"root": "/repo/mine"}, writable_paths=["src/"])

        with mock.patch.object(self.capacity, "preview", wraps=self.capacity.preview) as preview:
            assessment = controller._admission_assessment(
                mission.id, mission.payload, "stub")

        self.assertIsNone(assessment.blocker)
        preview.assert_called_once_with(mission.id, engine_cap=2, repository_cap=5)
        self.assertEqual(assessment.evidence_payload["engine_occupancy"], 1)
        self.assertEqual(assessment.evidence_payload["repository_occupancy"], 0)
        self.assertEqual(assessment.evidence_payload["host_occupancy"], {str(self.host): 1})
        with self.assertRaises(TypeError):
            assessment.evidence_payload["engine_occupancy"] = 99

    # -- native launch reservation identity and resolution -----------------

    def _reservation_row(self, reservation):
        with self.database.transaction(self.scope) as conn:
            return conn.execute(
                "SELECT * FROM launch_reservations WHERE project_id=%s AND reservation_id=%s",
                (self.project, reservation["reservation_id"])).fetchone()

    def test_reserve_mission_launch_is_idempotent_per_mission_version(self) -> None:
        controller = self._controller(
            engines={"stub": object()}, capability_states={"stub": "healthy"})
        self.assertIs(controller._launch_reservations, self.reservations)
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        version = self._version(mission.id, self.graph)
        first, created_first = controller._reserve_mission_launch(
            mission.id, version, owner="owner-a")
        second, created_second = self.reservations.reserve(
            mission.id, version, owner="owner-b")

        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(second["reservation_id"], first["reservation_id"])
        self.assertEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["owner"], first["owner"])
        with self.database.transaction(self.scope) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM launch_reservations"
                " WHERE mission_id=%s AND workflow_version=%s",
                (mission.id, version)).fetchone()
        self.assertEqual(row["n"], 1)

        self.advance(mission.id, ("APPROVED", "admission"))
        newer, created = self.reservations.reserve(mission.id, version + 1, owner="owner-b")
        self.assertTrue(created)
        self.assertNotEqual(newer["reservation_id"], first["reservation_id"])
        self.assertNotEqual(newer["run_id"], first["run_id"])
        self.assertEqual(self._reservation_row(first)["status"], "aborted")
        self.assertEqual(self.reservations.reserve(
            mission.id, version + 1, owner="owner-c"), (newer, False))
        other = self._mission(repository={"root": "/repo/one"}, writable_paths=["src/"])
        distinct, created = self.reservations.reserve(other.id, version, owner="owner-a")
        self.assertTrue(created)
        self.assertNotEqual(distinct["reservation_id"], newer["reservation_id"])
        self.assertNotEqual(distinct["run_id"], newer["run_id"])

    def test_resolve_mission_launch_requires_matching_run_and_unresolved(self) -> None:
        controller = self._controller(
            engines={"stub": object()}, capability_states={"stub": "healthy"})
        mission = self._mission(
            repository={"root": "/repo/one"}, writable_paths=["docs/"])
        reservation, _created = self.reservations.reserve(
            mission.id, self._version(mission.id, self.graph), owner="owner-a")
        identity, run_id = reservation["reservation_id"], reservation["run_id"]
        original = self._reservation_row(reservation)

        # A matching Run and asserted mission edge must exist before resolution.
        with self.assertRaisesRegex(StorageError, "storage.launch_run_unavailable"):
            self.reservations.resolve(identity, run_id)
        self.graph.put_node("Run", {}, {"creator": "test", "mission": mission.id}, node_id=run_id)
        with self.assertRaisesRegex(StorageError, "storage.launch_run_unavailable"):
            self.reservations.resolve(identity, run_id)
        self.graph.put_edge(mission.id, run_id, "executed_as")
        for actual, expected in ((run_id, "not-the-run-id"), ("some-other-run-id", None)):
            with self.assertRaisesRegex(StorageError, "storage.launch_identity_unavailable"):
                self.reservations.resolve(identity, actual, expected_run_id=expected)
            self.assertEqual(self._reservation_row(reservation), original)
        self.assertIsNone(original["resolved_at"])

        controller._resolve_mission_launch(identity, run_id, expected_run_id=run_id)
        row = self._reservation_row(reservation)
        self.assertIsNotNone(row["resolved_at"])
        self.assertEqual(row["run_id"], run_id)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["version"], original["version"] + 1)

        # A repeated matching resolve does not update the already resolved row.
        self.reservations.resolve(identity, run_id)
        self.assertEqual(self._reservation_row(reservation), row)
        with self.assertRaisesRegex(StorageError, "storage.launch_identity_unavailable"):
            self.reservations.resolve(identity, "some-other-run-id")
        self.assertEqual(self._reservation_row(reservation), row)



class RemoteHostSlotDeclarationTest(unittest.TestCase):
    """hosts.json's per-engine slot capacity declarations, fail-closed."""

    def _entry(self, **overrides):
        entry = {
            "name": "studio", "destination": "runner@studio.tailnet",
            "repository_path": "/srv/agent-os", "engines": ["codex", "claude"],
            "os": "darwin", "architecture": "arm64", "version": "15.6",
            "capabilities": ["git", "simulator", "xcode"],
        }
        entry.update(overrides)
        return entry

    def test_absent_engine_slots_defaults_every_declared_engine_to_one(
        self,
    ) -> None:
        host = RemoteHost.from_dict(self._entry())
        self.assertEqual(host.engine_slots, ())
        self.assertEqual(host.engine_slot_cap("codex"), 1)
        self.assertEqual(host.engine_slot_cap("claude"), 1)

    def test_declared_slots_parsed_and_override_the_default(self) -> None:
        host = RemoteHost.from_dict(
            self._entry(engine_slots={"codex": 3, "claude": 1}))
        self.assertEqual(host.engine_slot_cap("codex"), 3)
        self.assertEqual(host.engine_slot_cap("claude"), 1)

    def test_non_dict_engine_slots_rejected(self) -> None:
        with self.assertRaises(HostConfigError) as ctx:
            RemoteHost.from_dict(self._entry(engine_slots=["codex", 3]))
        self.assertEqual(ctx.exception.code, "hosts.engine_slots_invalid")

    def test_engine_id_absent_from_host_engines_rejected(self) -> None:
        with self.assertRaises(HostConfigError) as ctx:
            RemoteHost.from_dict(self._entry(engine_slots={"grok": 2}))
        self.assertEqual(ctx.exception.code, "hosts.engine_slots_engine_unknown")

    def test_zero_and_negative_slot_values_rejected(self) -> None:
        for bad in (0, -1):
            with self.assertRaises(HostConfigError) as ctx:
                RemoteHost.from_dict(self._entry(engine_slots={"codex": bad}))
            self.assertEqual(ctx.exception.code, "hosts.engine_slots_value_invalid")

    def test_non_integer_slot_values_rejected(self) -> None:
        for bad in (1.5, "3", True, None):
            with self.assertRaises(HostConfigError) as ctx:
                RemoteHost.from_dict(self._entry(engine_slots={"codex": bad}))
            self.assertEqual(ctx.exception.code, "hosts.engine_slots_value_invalid")

    def test_credential_substring_ban_still_covers_the_whole_payload(
        self,
    ) -> None:
        with self.assertRaises(HostConfigError) as ctx:
            RemoteHost.from_dict(self._entry(
                repository_path="/srv/agent-os-secret-token"))
        self.assertEqual(ctx.exception.code, "hosts.credentials_forbidden")


class PlacementScorerTest(NativeGraphCase):
    """``select_least_loaded_host`` — the pure fraction-based scorer behind
    ``MissionService._eligible_remote`` — exercised standalone, and through
    a real service on a native graph."""

    def setUp(self) -> None:
        super().setUp()
        _disposable_policy(self)

    @staticmethod
    def _always_reachable(_host) -> bool:
        return True

    def test_no_candidates_means_local_only_unchanged_behavior(self) -> None:
        # The common case today: no hosts.json, so no remote candidates at
        # all — local always runs, regardless of its own load.
        self.assertIsNone(
            select_least_loaded_host(
                0.9, [], self._always_reachable, bonus=0.15))
        self.assertIsNone(
            select_least_loaded_host(
                1.0, [], self._always_reachable, bonus=0.15))

    def test_local_full_selects_least_loaded_of_two_remote_hosts(self) -> None:
        chosen = select_least_loaded_host(
            1.0, [(0.75, "busy-host"), (0.2, "quiet-host")],
            self._always_reachable, bonus=0.15)
        self.assertEqual(chosen, "quiet-host")

    def test_ties_broken_by_declared_order(self) -> None:
        chosen = select_least_loaded_host(
            1.0, [(0.5, "declared-first"), (0.5, "declared-second")],
            self._always_reachable, bonus=0.15)
        self.assertEqual(chosen, "declared-first")

    def test_bounded_bonus_lets_local_win_a_near_tie(self) -> None:
        # local_fraction 0.5 - bonus 0.15 = 0.35, still <= the remote's 0.4.
        chosen = select_least_loaded_host(
            0.5, [(0.4, "remote")], self._always_reachable, bonus=0.15)
        self.assertIsNone(chosen)

    def test_sufficiently_less_loaded_remote_still_beats_the_bonus(self) -> None:
        # local_fraction 0.5 - bonus 0.15 = 0.35, and 0.2 < 0.35.
        chosen = select_least_loaded_host(
            0.5, [(0.2, "remote")], self._always_reachable, bonus=0.15)
        self.assertEqual(chosen, "remote")

    def test_bonus_never_rescues_a_fully_loaded_local_host(self) -> None:
        # Even a huge bonus cannot make a saturated local host (fraction
        # >= 1) beat any remote host that has spare capacity at all.
        chosen = select_least_loaded_host(
            1.0, [(0.99, "remote")], self._always_reachable, bonus=10.0)
        self.assertEqual(chosen, "remote")

    def test_probe_failure_falls_back_to_the_next_winning_candidate(self) -> None:
        attempted = []

        def probe(host: str) -> bool:
            attempted.append(host)
            return host != "unreachable-host"

        chosen = select_least_loaded_host(
            1.0, [(0.1, "unreachable-host"), (0.3, "reachable-host")],
            probe, bonus=0.15)
        self.assertEqual(chosen, "reachable-host")
        self.assertEqual(attempted, ["unreachable-host", "reachable-host"])

    def test_probe_failure_on_the_only_winning_candidate_yields_local(
        self,
    ) -> None:
        chosen = select_least_loaded_host(
            0.5, [(0.1, "unreachable-host")], lambda h: False, bonus=0.15)
        self.assertIsNone(chosen)

    def test_service_placement_uses_constructed_registry_snapshot(self) -> None:
        first = RemoteHost("first", "first.local", "/srv/first",
                           ("stub",), (("stub", 2),))
        second = RemoteHost("second", "second.local", "/srv/second",
                            ("stub",), (("stub", 4),))
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 2}, remote_transport=mock.Mock(),
            remote_hosts=(first, second))
        service = context.service
        snapshot = MappingProxyType({"local": 1, "first": 1, "second": 1})

        chosen = service._eligible_remote("stub", snapshot)

        self.assertEqual(chosen, second)
        service.remote_transport.probe.assert_called_once_with(second)

    def test_darwin_requirement_scores_only_a_compatible_owner_mac(self) -> None:
        linux = RemoteHost(
            "linux", "linux.local", "/srv/linux", ("stub",),
            (("stub", 4),), "linux", "x86_64", "6.8", ("git", "xcode"))
        old_mac = RemoteHost(
            "old-mac", "old.local", "/srv/old", ("stub",),
            (("stub", 4),), "darwin", "arm64", "14.7", ("git", "xcode"))
        owner_mac = RemoteHost(
            "owner-mac", "mac.local", "/srv/mac", ("stub",),
            (("stub", 4),), "darwin", "arm64", "15.6",
            ("git", "simulator", "xcode"))
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 2}, remote_transport=mock.Mock(),
            remote_hosts=(linux, old_mac, owner_mac))
        service = context.service
        requirement = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": "15.0",
            "capabilities": ["xcode", "simulator"],
        }

        chosen = service._eligible_remote(
            "stub", MappingProxyType({}),
            platform_requirement=requirement)

        self.assertEqual(chosen, owner_mac)
        service.remote_transport.probe.assert_called_once_with(owner_mac)

    def test_mismatch_never_probes_or_falls_back_to_linux(self) -> None:
        mismatches = (
            RemoteHost("linux", "linux.local", "/srv/linux", ("stub",),
                       (), "linux", "arm64", "15.6", ("xcode",)),
            RemoteHost("old", "old.local", "/srv/old", ("stub",),
                       (), "darwin", "arm64", "14.7", ("xcode",)),
            RemoteHost("no-sim", "mac.local", "/srv/mac", ("stub",),
                       (), "darwin", "arm64", "15.6", ("xcode",)),
        )
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 2}, remote_transport=mock.Mock(),
            remote_hosts=mismatches)
        service = context.service
        requirement = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": "15.0",
            "capabilities": ["xcode", "simulator"],
        }
        self.assertIsNone(service._eligible_remote(
            "stub", MappingProxyType({}),
            platform_requirement=requirement))
        service.remote_transport.probe.assert_not_called()

    def test_fly_worker_takes_only_declared_linux_clean_missions(self) -> None:
        from agentos.runner.fly_exec import (
            ENABLED_KEY, MINUTES_KEY, FlyExecTransport, HostRoutingTransport)
        from tests.test_fly_exec import fly_entry
        fly = RemoteHost.from_dict(fly_entry(
            "/srv/repo", engines=["stub"], engine_slots={"stub": 2}))
        enabled = {ENABLED_KEY: False, MINUTES_KEY: 120}
        # Exercise the real placement guard and probe with inert collaborators;
        # constructing the full transport would also initialize its cost ledger.
        worker = object.__new__(FlyExecTransport)
        worker._policy = enabled.__getitem__
        worker._repository_access = lambda: None
        worker.ledger = mock.Mock(used_minutes=mock.Mock(return_value=0))
        machines = mock.Mock(return_value=None)
        worker._find_machine = machines
        transport = HostRoutingTransport(mock.Mock(), lambda: worker)
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 1}, remote_transport=transport,
            remote_hosts=(fly,))
        service = context.service
        busy = MappingProxyType({"local": 1})
        linux = {"os": "linux", "architecture": "x86_64",
                 "minimum_version": None, "capabilities": []}
        darwin = {**linux, "os": "darwin"}
        # Undeclared (legacy) and darwin-required missions are never offered.
        for requirement in (None, darwin, {**linux, "capabilities": ["xcode"]}):
            self.assertIsNone(service._eligible_remote(
                "stub", busy, platform_requirement=requirement))
        machines.assert_not_called()
        # Linux-clean, but fly_exec.enabled is false: refused before any API call.
        self.assertIsNone(service._eligible_remote(
            "stub", busy, platform_requirement=linux))
        self.assertEqual(service._remote_parking[("fly-claude", "stub")],
                         "fly_exec.disabled")
        machines.assert_not_called()
        enabled[ENABLED_KEY] = True
        self.assertEqual(service._eligible_remote(
            "stub", busy, platform_requirement=linux), fly)

    def test_legacy_linux_placement_scoring_is_unchanged(self) -> None:
        remote = RemoteHost(
            "linux", "linux.local", "/srv/linux", ("stub",),
            (("stub", 2),), "linux", "x86_64", "6.8", ("git",))
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 2}, remote_transport=mock.Mock(),
            remote_hosts=(remote,))
        service = context.service

        self.assertIsNone(service._eligible_remote(
            "stub", MappingProxyType({"local": 1, "linux": 1})))
        service.remote_transport.probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class OracleHostLastTest(NativeGraphCase):
    """Builds leave the Oracle's host (the first fly host advertising the
    engine, where ``select_cli_transport`` sends every Brain and planning
    turn) to the Brain when another host ties on load."""

    def setUp(self) -> None:
        super().setUp()
        _disposable_policy(self)

    def hosts(self):
        from tests.test_fly_exec import fly_entry
        # Two Machines of one Fly app: distinct machine and volume ids.
        brain = fly_entry("/srv/repo", name="fly-stub-brain", engines=["stub"],
                          engine_slots={"stub": 1}, machine="m-brain")
        brain["fly"]["volume"] = "vol_stubbrain0001"
        worker = fly_entry("/srv/repo", name="fly-stub", engines=["stub"],
                           engine_slots={"stub": 1}, machine="m-work")
        worker["fly"]["volume"] = "vol_stubworker001"
        return RemoteHost.from_dict(brain), RemoteHost.from_dict(worker)

    def test_the_first_fly_host_for_the_engine_goes_last(self) -> None:
        from agentos.service import oracle_host_last
        brain, worker = self.hosts()
        ssh = RemoteHost("studio", "runner@studio", "/srv/agent-os", ("stub",))
        self.assertEqual(oracle_host_last([brain, worker], "stub"), [worker, brain])
        self.assertEqual(oracle_host_last([ssh, brain, worker], "stub"), [ssh, worker, brain],
                         "an SSH host first in the declaration is not the Oracle's")
        self.assertEqual(oracle_host_last([brain, worker], "other"), [brain, worker],
                         "no fly host advertises the engine: declared order")
        self.assertEqual(oracle_host_last([], "stub"), [])

    def test_a_build_with_both_hosts_free_lands_off_the_brain_host(self) -> None:
        brain, worker = self.hosts()
        transport = mock.Mock()
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 1}, remote_transport=transport,
            remote_hosts=(brain, worker))
        linux = {"os": "linux", "architecture": "x86_64",
                 "minimum_version": None, "capabilities": []}
        busy_local = MappingProxyType({"local": 1})
        self.assertEqual(context.service._eligible_remote(
            "stub", busy_local, platform_requirement=linux), worker)
        self.assertEqual(context.service._eligible_remote(
            "stub", MappingProxyType({"local": 1, "fly-stub": 1}),
            platform_requirement=linux), brain, "a full worker still yields the Brain's host")


class OracleRoleHostTest(NativeGraphCase):
    """A host declaring ``"roles": ["oracle"]`` is reserved for Oracle turns:
    Build placement skips it, however lightly loaded it is, only while a
    declared host without the role advertises the engine."""

    def setUp(self) -> None:
        super().setUp()
        _disposable_policy(self)

    def role_hosts(self):
        from tests.test_fly_exec import fly_entry
        brain, worker = OracleHostLastTest.hosts(self)
        entry = fly_entry("/srv/repo", name="fly-stub-oracle", engines=["stub"],
                          engine_slots={"stub": 4}, machine="m-oracle", roles=["oracle"])
        entry["fly"]["volume"] = "vol_stuboracle001"
        return RemoteHost.from_dict(entry), brain, worker

    def test_an_oracle_role_host_is_excluded_while_another_host_advertises(self) -> None:
        from agentos.service import oracle_host_last
        oracle, brain, worker = self.role_hosts()
        ssh = RemoteHost("studio", "runner@studio", "/srv/agent-os", ("stub",))
        self.assertEqual(oracle_host_last([brain, oracle, worker], "stub"), [brain, worker],
                         "no first-fly-last tie-break once the Oracle has its own host")
        self.assertEqual(oracle_host_last([oracle, ssh], "stub"), [ssh])
        self.assertEqual(oracle_host_last([oracle], "stub"), [oracle],
                         "the sole host for the engine is still offered")
        self.assertEqual(oracle_host_last([oracle, worker], "other"), [oracle, worker])

    def test_oracle_role_hosts_are_withheld_only_while_a_plain_host_advertises(self) -> None:
        from tests.test_fly_exec import fly_entry
        from agentos.service import oracle_host_last
        oracle, _, _ = self.role_hosts()
        entry = fly_entry("/srv/repo", name="fly-stub-oracle-2", engines=["stub"],
                          engine_slots={"stub": 4}, machine="m-oracle-2", roles=["oracle"])
        entry["fly"]["volume"] = "vol_stuboracle002"
        second = RemoteHost.from_dict(entry)
        plain = RemoteHost("studio", "runner@studio", "/srv/agent-os", ("stub",))
        self.assertEqual(oracle_host_last([oracle, second], "stub"), [oracle, second],
                         "with no plain host both Oracle hosts stay offered, in declared order")
        self.assertEqual(oracle_host_last([oracle, plain], "stub"), [plain],
                         "a plain host advertising the engine withholds the Oracle host")

    def test_a_build_never_lands_on_a_lighter_oracle_role_host(self) -> None:
        oracle, brain, worker = self.role_hosts()
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 1}, remote_transport=mock.Mock(),
            remote_hosts=(oracle, worker))
        linux = {"os": "linux", "architecture": "x86_64",
                 "minimum_version": None, "capabilities": []}
        self.assertEqual(context.service._eligible_remote(
            "stub", MappingProxyType({"local": 1}), platform_requirement=linux), worker)
        self.assertIsNone(context.service._eligible_remote(
            "stub", MappingProxyType({"local": 1, "fly-stub": 1}),
            platform_requirement=linux), "a full worker does not open the Oracle's host")

    def test_a_sole_oracle_role_host_is_still_offered(self) -> None:
        oracle, _, _ = self.role_hosts()
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 1}, remote_transport=mock.Mock(),
            remote_hosts=(oracle,))
        linux = {"os": "linux", "architecture": "x86_64",
                 "minimum_version": None, "capabilities": []}
        self.assertEqual(context.service._eligible_remote(
            "stub", MappingProxyType({"local": 1}), platform_requirement=linux), oracle)


class LeasedFlyHostPlacementTest(NativeGraphCase):
    """A Fly host whose Machine lease is held is not offered a run: the
    Machine admits one sandboxed identity, and a run placed there is lost."""

    def setUp(self) -> None:
        super().setUp()
        _disposable_policy(self)

    def test_leased_fly_host_is_skipped_until_released(self) -> None:
        from agentos.runner.host_lease import HostLease
        from tests.test_fly_exec import fly_entry
        fly = RemoteHost.from_dict(fly_entry(
            "/srv/repo", engines=["stub"], engine_slots={"stub": 2}))
        transport = mock.Mock()
        context = _native_placement_context(
            self, engines={"stub": object()},
            engine_slots={"stub": 1}, remote_transport=transport,
            remote_hosts=(fly,))
        service = context.service
        busy = MappingProxyType({"local": 1})
        linux = {"os": "linux", "architecture": "x86_64",
                 "minimum_version": None, "capabilities": []}
        lease = HostLease(self.tmp.name, fly.name)  # the context's state lives in self.tmp
        self.assertTrue(lease.acquire(0.0))
        self.addCleanup(lease.release)
        self.assertIsNone(service._eligible_remote(
            "stub", busy, platform_requirement=linux))
        transport.probe.assert_not_called()
        lease.release()
        self.assertEqual(service._eligible_remote(
            "stub", busy, platform_requirement=linux), fly)
