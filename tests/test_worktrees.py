from dataclasses import replace
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos import doctor
from agentos.overseer import check_live
from agentos.runner import verify
from agentos.runner.verify import VerificationRunner
from agentos.runner.worktrees import (
    AllocationStatus, WorktreeAllocation, WorktreeError, WorktreeManager,
    historical_status, resolve_worktree_status,
)
from agentos.ids import ulid
from tests.factories import NativeGraphCase
try:
    from test_git_inspection import POISONED_PATHS, poison_git_config
    from support import use_fly_verification_boundary
except ImportError:  # imported as tests.test_worktrees by some gates
    from tests.test_git_inspection import POISONED_PATHS, poison_git_config
    from tests.support import use_fly_verification_boundary


def _git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True, check=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(cwd),
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
             "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@t",
             **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                if os.environ.get("DEVELOPER_DIR") else {})},
    ).stdout.strip()


#: The workflow steps that bring a new Build, launched as its Run, to a state.
STEPS = {
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("FAILED", "provider_failed")),
}


class NativeMissionFixture(NativeGraphCase):
    """A git checkout beside a mission service on the native graph."""

    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        self.root = self.root.resolve()
        self.service = None
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        _git(self.repo, "add", "a.txt")
        _git(self.repo, "commit", "-m", "init")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.manager = WorktreeManager(
            repository_root=self.repo, allocation_root=self.root / "wt",
        )

    def mission_service(self):
        if self.service is None:
            self.service = self.make_service()
        return self.service

    def bound_mission(self, state, run, payload, mission_id=None):
        """A Build driven to ``state`` by real transitions, bound to ``run``."""
        mission = self.mission(mission_id or ulid(), goal=payload["goal"],
                               payload=payload)
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.advance(mission.id, *STEPS[state], run_id=run.id)
        return mission


class WorktreeTest(NativeMissionFixture):
    def allocated_mission(self, state="RUNNING", *, allocation=None):
        service = self.mission_service()
        index = len(self.graph.nodes_of_type("Run", limit=1000)) + 1
        if allocation is None:
            allocation = service._worktree_manager(self.repo).allocate(
                run_id=f"run-{index}", base_commit=self.base,
                branch_name=f"agentos/cancel-{index}",
            )
        run = self.graph.put_node(
            "Run", {"engine": "test", "allocation": allocation.to_dict()},
            {"creator": "test"},
        )
        mission = self.bound_mission(state, run, {
            "goal": "worktree cleanup", "repository": {
                "root": self.repo.as_posix(),
            }})
        return service, mission, run, allocation

    def test_allocate_verify_observe_cleanup(self):
        allocation = self.manager.allocate(
            run_id="r1", base_commit=self.base, branch_name="agentos/r1",
        )
        path = Path(allocation.worktree_path)
        self.assertTrue(path.is_dir())
        self.assertEqual(self.manager.observe_head(allocation), self.base)

        (path / "b.txt").write_text("hello\nworld\n")
        stats = self.manager.observe_diff_stats(allocation)
        self.assertIn("b.txt", stats["files"])

        _git(path, "add", "b.txt")
        _git(path, "commit", "-m", "change")
        stats = self.manager.observe_diff_stats(allocation)
        self.assertIn("b.txt", stats["files"])
        self.assertEqual(stats["lines_added"], 2)

        removed = self.manager.cleanup(allocation, force=True)
        self.assertFalse(path.exists())
        self.assertEqual(removed, allocation)
        self.assertEqual(resolve_worktree_status(removed), AllocationStatus.REMOVED)
        self.assertEqual(removed.to_dict()["status"], "removed")

    def scoped_live(self, name, make):
        """Write `scoped/<name>` with `make`, then judge the real stats."""
        allocation = self.manager.allocate(
            run_id="landing", base_commit=self.base,
            branch_name="agentos/landing")
        scoped = Path(allocation.worktree_path) / "scoped"
        scoped.mkdir()
        (scoped / "ok.txt").write_text("fine\n")
        make(scoped / name)
        stats = self.manager.observe_diff_stats(allocation)
        self.assertEqual(sorted(stats["landing"]), sorted(stats["files"]))
        self.assertEqual(stats["landing"]["scoped/ok.txt"], "scoped/ok.txt")
        return check_live(mission={"writable_paths": ["scoped"]}, stats=stats)

    def test_symlink_landing_outside_the_root_is_an_escape(self):
        outside = self.root / "outside.txt"
        outside.write_text("secret\n")
        live = self.scoped_live("link", lambda link: link.symlink_to(outside))
        self.assertTrue(live.hard_violation)
        self.assertEqual(live.reasons, ["writable_paths.escape:scoped/link"])

    def test_symlink_landing_on_a_repository_file_outside_scope_is_an_escape(self):
        live = self.scoped_live(
            "link", lambda link: link.symlink_to(Path("..") / "a.txt"))
        self.assertTrue(live.hard_violation)
        self.assertEqual(live.reasons, ["writable_paths.escape:scoped/link"])

    def test_symlink_loop_is_unresolved(self):
        live = self.scoped_live("loop", lambda link: link.symlink_to("loop"))
        self.assertTrue(live.hard_violation)
        self.assertEqual(live.reasons, ["writable_paths.unresolved:scoped/loop"])

    def test_resolver_oserror_is_unresolved(self):
        original = Path.resolve

        def failing(path, strict=False):
            if path.name == "flaky.txt":
                raise OSError("unreadable")
            return original(path, strict=strict)

        with mock.patch.object(Path, "resolve", failing):
            live = self.scoped_live(
                "flaky.txt", lambda path: path.write_text("x\n"))
        self.assertTrue(live.hard_violation)
        self.assertEqual(live.reasons,
                         ["writable_paths.unresolved:scoped/flaky.txt"])

    def test_ordinary_in_scope_files_pass_the_landing_check(self):
        live = self.scoped_live("new.txt", lambda path: path.write_text("x\n"))
        self.assertTrue(live.ok)
        self.assertFalse(live.hard_violation)

    def test_repeat_cleanup_on_already_removed_allocation_is_a_noop(self):
        allocation = self.manager.allocate(
            run_id="noop", base_commit=self.base, branch_name="agentos/noop",
        )
        path = Path(allocation.worktree_path)
        first = self.manager.cleanup(allocation, force=True)
        self.assertFalse(path.exists())
        second = self.manager.cleanup(first, force=True)
        self.assertEqual(second, first)
        self.assertFalse(path.exists())

    def test_from_dict_accepts_every_legacy_status_shape(self):
        base = {
            "run_id": "legacy", "repository_root": self.repo.as_posix(),
            "base_commit": self.base, "branch_name": "agentos/legacy",
            "worktree_path": (self.root / "wt" / "legacy").as_posix(),
            "created_at": "2026-01-01T00:00:00Z",
        }
        for shape in ("allocated", "removed", "unknown", None):
            with self.subTest(status=shape):
                payload = dict(base)
                if shape is not None:
                    payload["status"] = shape
                allocation = WorktreeAllocation.from_dict(payload)
                self.assertEqual(allocation.run_id, "legacy")
                self.assertEqual(
                    allocation.worktree_path, base["worktree_path"])
                self.assertFalse(hasattr(allocation, "status"))

    def test_historical_status_reads_legacy_payload_without_restoring_identity(self):
        self.assertEqual(historical_status({"status": "allocated"}), "allocated")
        self.assertEqual(historical_status({"status": "removed"}), "removed")
        self.assertIsNone(historical_status({"status": "unknown"}))
        self.assertIsNone(historical_status({}))

    def test_no_evidence_falls_back_to_the_bounded_live_check(self):
        allocation = self.manager.allocate(
            run_id="live-fallback", base_commit=self.base,
            branch_name="agentos/live-fallback",
        )
        self.assertEqual(
            resolve_worktree_status(allocation), AllocationStatus.ALLOCATED)
        self.manager.cleanup(allocation, force=True)
        self.assertEqual(
            resolve_worktree_status(allocation), AllocationStatus.REMOVED)

    def test_evidence_reader_callable_reports_cleaned(self):
        allocation = self.manager.allocate(
            run_id="callable-evidence", base_commit=self.base,
            branch_name="agentos/callable-evidence",
        )
        self.assertEqual(
            resolve_worktree_status(
                allocation, lambda run_id: run_id == allocation.run_id),
            AllocationStatus.REMOVED)
        self.assertEqual(
            resolve_worktree_status(allocation, lambda run_id: False),
            AllocationStatus.ALLOCATED)

    def test_recorded_cleaned_event_reports_cleaned_even_when_path_is_reused(self):
        self.mission_service()
        allocation = self.manager.allocate(
            run_id="reuse-src", base_commit=self.base,
            branch_name="agentos/reuse-src",
        )
        path = Path(allocation.worktree_path)
        self.graph.put_node(
            "Run", {"engine": "test", "allocation": allocation.to_dict()},
            {"creator": "test"}, node_id=allocation.run_id,
        )
        event = self.graph.put_node(
            "Event",
            {"kind": "worktree.cleaned", "at": "2026-01-01T00:00:00Z",
             "path": allocation.worktree_path, "reason": "test"},
            {"creator": "agentos"},
        )
        self.graph.put_edge(allocation.run_id, event.id, "produced")

        # The directory is still live (e.g. a reused allocation now
        # occupies the same path) -- durable evidence wins regardless.
        self.assertTrue(path.is_dir())
        self.assertEqual(
            resolve_worktree_status(allocation, self.graph),
            AllocationStatus.REMOVED)

        # cleanup() must not touch a path evidence already says is
        # cleaned: actually removing it here would destroy whatever
        # reused it.
        result = self.manager.cleanup(
            allocation, force=True, evidence=self.graph)
        self.assertEqual(result, allocation)
        self.assertTrue(path.is_dir())

    def test_cleanup_proceeds_when_the_allocation_run_is_not_a_graph_node(self):
        # Replays the 2026-10-12 core merge of a remote prepared candidate:
        # its allocation is keyed "prepared-<run>", no graph node carries
        # that id, and the native graph refuses to walk from a missing node.
        # Cleanup must read that as "no cleaned evidence" and remove the
        # live worktree instead of crashing and leaking it.
        from agentos.graph import GraphError

        class NativeEvidence:
            def neighbors(self, node_id, **options):
                raise GraphError("graph.node_missing", node_id)

        class BrokenEvidence:
            def neighbors(self, node_id, **options):
                raise GraphError("graph.integrity_failed", node_id)

        allocation = self.manager.allocate(
            run_id="prepared-01m4rs34gqwq37e2n5vsr5byp7", base_commit=self.base,
            branch_name="agentos/prepared-01m4rs34gqwq37e2n5vsr5byp7",
        )
        path = Path(allocation.worktree_path)
        self.assertTrue(path.is_dir())
        self.assertEqual(
            resolve_worktree_status(allocation, NativeEvidence()),
            AllocationStatus.ALLOCATED)
        with self.assertRaises(GraphError):
            resolve_worktree_status(allocation, BrokenEvidence())
        self.manager.cleanup(allocation, force=True, evidence=NativeEvidence())
        self.assertFalse(path.exists())
        self.assertEqual(
            resolve_worktree_status(allocation, NativeEvidence()),
            AllocationStatus.REMOVED)

    def test_post_create_verification_protections_still_fire(self):
        allocation = self.manager.allocate(
            run_id="verify-guard", base_commit=self.base,
            branch_name="agentos/verify-guard",
        )
        outside_root = replace(allocation, worktree_path=str(self.root))
        with self.assertRaises(WorktreeError) as raised:
            self.manager._verify_allocation(outside_root, require_clean=True)
        self.assertEqual(raised.exception.code, "allocation.path_outside_root")

        foreign = self.manager.allocation_root / "foreign-common-dir"
        foreign.mkdir()
        _git(foreign, "init", "-b", "main")
        (foreign / "seed.txt").write_text("x\n")
        _git(foreign, "add", "seed.txt")
        _git(foreign, "commit", "-m", "seed")
        common_dir_mismatch = replace(allocation, worktree_path=str(foreign))
        with self.assertRaises(WorktreeError) as raised:
            self.manager._verify_allocation(
                common_dir_mismatch, require_clean=True)
        self.assertEqual(
            raised.exception.code, "allocation.git_common_dir_mismatch")

        tampered_branch = replace(allocation, branch_name="agentos/not-real")
        with self.assertRaises(WorktreeError) as raised:
            self.manager._verify_allocation(
                tampered_branch, require_clean=True)
        self.assertEqual(raised.exception.code, "allocation.branch_mismatch")

        tampered_head = replace(allocation, base_commit="0" * 40)
        with self.assertRaises(WorktreeError) as raised:
            self.manager._verify_allocation(tampered_head, require_clean=True)
        self.assertEqual(raised.exception.code, "allocation.head_mismatch")

    def test_invalid_branch_rejected(self):
        with self.assertRaises(WorktreeError):
            self.manager.allocate(
                run_id="r2", base_commit=self.base, branch_name="main",
            )

    def test_duplicate_branch_rejected(self):
        self.manager.allocate(
            run_id="r3", base_commit=self.base, branch_name="agentos/dup",
        )
        with self.assertRaises(WorktreeError):
            self.manager.allocate(
                run_id="r4", base_commit=self.base, branch_name="agentos/dup",
            )

    def test_unknown_base_commit_rejected(self):
        with self.assertRaises(WorktreeError):
            self.manager.allocate(
                run_id="r5", base_commit="0" * 40, branch_name="agentos/r5",
            )

    def test_cancelled_mission_reclaims_worktree_and_records_reason(self):
        service, mission, run, allocation = self.allocated_mission()
        path = Path(allocation.worktree_path)

        with mock.patch.object(service, "_run_effects"):
            service._command(mission.id, "CANCELLED", trigger="cancel")

        self.assertFalse(path.exists())
        events = [
            node for _, node in self.graph.neighbors(
                run.id, edge_type="produced", direction="out")
            if node.payload.get("kind") == "worktree.cleaned"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"],
                         "cancellation_finalized")

    def test_failure_states_retain_recovery_worktrees(self):
        for state, trigger in (
            ("FAILED", "provider_failed"),
            ("RECOVERY_REQUIRED", "supervisor_lost"),
        ):
            with self.subTest(state=state):
                service, mission, run, allocation = self.allocated_mission()
                with mock.patch.object(service, "_run_effects"):
                    service._observe(mission.id, state, trigger=trigger)
                self.assertTrue(Path(allocation.worktree_path).is_dir())
                cleaned = [
                    node for _, node in self.graph.neighbors(
                        run.id, edge_type="produced", direction="out")
                    if node.payload.get("kind") == "worktree.cleaned"
                ]
                self.assertEqual(cleaned, [])

    def test_cancel_cleanup_refuses_path_outside_allocation_root(self):
        allocation = self.manager.allocate(
            run_id="outside", base_commit=self.base,
            branch_name="agentos/outside",
        )
        service, mission, run, _ = self.allocated_mission(
            allocation=allocation)

        with mock.patch.object(service, "_run_effects"):
            service._command(mission.id, "CANCELLED", trigger="cancel")

        self.assertTrue(Path(allocation.worktree_path).is_dir())
        cleaned = [
            node for _, node in self.graph.neighbors(
                run.id, edge_type="produced", direction="out")
            if node.payload.get("kind") == "worktree.cleaned"
        ]
        self.assertEqual(cleaned, [])

    def test_repeat_stuck_cancellation_is_idempotent(self):
        service, mission, _, allocation = self.allocated_mission(state="FAILED")
        with mock.patch.object(service, "_run_effects"):
            first = service.close_out_stuck_mission(
                mission.id, reason="operator retired candidate")
            second = service.close_out_stuck_mission(
                mission.id, reason="operator retired candidate")

        self.assertEqual(first["state"], "CANCELLED")
        self.assertEqual(second["state"], "CANCELLED")
        self.assertFalse(Path(allocation.worktree_path).exists())

    def test_verification_receipts_the_tool_cache_sweep(self):
        if sys.platform == "darwin" and not Path(verify.SANDBOX_EXEC).is_file():
            self.skipTest("requires macOS Seatbelt")
        use_fly_verification_boundary(self)
        worktree = self.root / "candidate"
        worktree.mkdir()
        _git(worktree, "init", "-b", "main")
        (worktree / "tracked.py").write_text("value = 1\n")
        _git(worktree, "add", "tracked.py")
        _git(worktree, "commit", "-m", "init")
        head = _git(worktree, "rev-parse", "HEAD")
        (worktree / ".pytest_cache").mkdir()
        (worktree / ".pytest_cache" / "README.md").write_text("cache\n")
        (worktree / "pkg" / "__pycache__").mkdir(parents=True)
        (worktree / "pkg" / "__pycache__" / "m.pyc").write_bytes(b"\x42")

        observation = VerificationRunner(
            output_root=self.root / "evidence",
        ).run(
            argv=["/bin/cat", "tracked.py"], cwd=worktree,
            base_commit=head, head_commit=head,
            manifest_digest="digest", manifest={},
        )

        # The sweep runs before containment launch, so its receipt is on the
        # observation even where an outer sandbox forbids nested Seatbelt.
        self.assertEqual(
            observation.containment["tool_cache_sweep"],
            {"removed": [".pytest_cache", "pkg/__pycache__"]})
        self.assertEqual(
            observation.to_dict()["containment"]
            ["tool_cache_sweep"]["removed"],
            [".pytest_cache", "pkg/__pycache__"])
        self.assertFalse((worktree / ".pytest_cache").exists())
        self.assertFalse((worktree / "pkg" / "__pycache__").exists())
        if (observation.exit_code == 71
                and "sandbox_apply: Operation not permitted"
                in observation.stderr_tail):
            self.skipTest("outer sandbox forbids nested Seatbelt")
        self.assertEqual(observation.exit_code, 0, observation.stderr_tail)

    def test_doctor_bounds_permission_rows_and_keeps_exact_totals(self):
        rows = [{"path": f"link-{index}"} for index in range(25)]
        compact = doctor._compact_permission_audit({
            "ok": True,
            "checked": 25,
            "observed": [],
            "changed": [],
            "findings": [],
            "refused": [],
            "skipped_symlinks": rows,
        })

        self.assertEqual(compact["checked"], 25)
        self.assertEqual(compact["skipped_symlinks_count"], 25)
        self.assertEqual(compact["skipped_symlinks_truncated_count"], 5)
        self.assertEqual(len(compact["skipped_symlinks"]), 20)


class NativeDeepDoctorWorktreesTest(NativeGraphCase):
    """The native deep doctor enumerates worktrees as the SQLite doctor does."""

    def test_deep_doctor_reports_worktrees_on_disk(self):
        self.graph.state_root = self.root
        created = []
        for index in range(22):
            repository = self.root / "worktrees" / ("repo-a" if index % 2 else "repo-b")
            worktree = repository / f"wt-{index:02d}"
            (worktree / "sub").mkdir(parents=True)
            (worktree / "payload").write_bytes(b"x" * (7 * (index + 1)))
            (worktree / "sub" / "inner").write_bytes(b"abc")
            created.append(worktree)
        # Files beside the worktree directories are neither listed nor sized.
        (self.root / "worktrees" / "repo-a" / "stray.txt").write_bytes(b"y" * 1000)
        (self.root / "worktrees" / "loose.txt").write_bytes(b"z" * 1000)

        from agentos.storage import diagnostics
        with (
            mock.patch.object(doctor, "shallow_diagnose",
                              return_value={"projection": "shallow", "push_delivery": {}}),
            mock.patch.object(diagnostics, "operational", return_value={}),
            mock.patch.object(self.graph, "verify_integrity", return_value={}),
            mock.patch("agentos.usage.lifetime_usage", return_value={}),
            mock.patch("agentos.usage.burn_report", return_value={}),
            mock.patch("agentos.storage.host_inventory.reconcile", return_value={}),
            mock.patch("agentos.storage.backup_diagnostics.report", return_value={}),
            mock.patch.object(doctor, "diagnose_hosts", return_value={}),
            mock.patch.object(doctor, "configuration_health", return_value={}),
            mock.patch.object(doctor, "_analytics_freshness", return_value={}),
            mock.patch.object(doctor, "audit_state_permissions", return_value={}),
            mock.patch.object(doctor, "_compact_permission_audit", return_value={}),
            mock.patch.object(doctor, "worktrees_on_disk_section",
                              wraps=doctor.worktrees_on_disk_section) as section,
        ):
            report = diagnostics.diagnose(
                self.graph, deep=True, mirror=None, probe_hosts=False,
                host_transport=None, engine_capabilities={}, posture_provenance=None,
                present_bootstrap_keys=None, bootstrap_engine_slots=None)

        section.assert_called_once_with(self.root)
        self.assertEqual(report["projection"], "deep")
        self.assertNotIn("worktrees_on_disk", report["deferred_sections"])
        worktrees = report["worktrees_on_disk"]
        self.assertEqual(set(worktrees), {
            "directories", "directory_count", "directories_truncated_count",
            "total_size_bytes"})
        self.assertEqual(worktrees["directory_count"], 22)
        self.assertEqual(worktrees["directories_truncated_count"], 2)
        expected = [path.as_posix() for path in sorted(created)[:20]]
        self.assertEqual(worktrees["directories"], expected)
        self.assertEqual(expected[0], (self.root / "worktrees/repo-a/wt-01").as_posix())
        self.assertEqual(expected[-1], (self.root / "worktrees/repo-b/wt-16").as_posix())
        # 7 * (1 + ... + 22) payload bytes plus 3 nested bytes per worktree.
        self.assertEqual(worktrees["total_size_bytes"], 7 * 253 + 22 * 3)


class PoisonedWorktreeConfigTest(unittest.TestCase):
    """Harness Git on an executor tree runs nothing the tree's config names."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        for name in POISONED_PATHS:
            (self.repo / name).write_text("one\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.manager = WorktreeManager(
            repository_root=self.repo, allocation_root=self.root / "wt")
        self.allocation = self.manager.allocate(
            run_id="run-poisoned", base_commit=self.base,
            branch_name="agentos/poisoned")
        self.worktree = Path(self.allocation.worktree_path)
        self.markers = poison_git_config(self.repo, self.worktree, self.root)
        for name in POISONED_PATHS:
            (self.worktree / name).write_text("two\n")

    def test_status_observation_and_commit_all_leave_no_marker(self):
        self.assertTrue(self.manager.is_dirty(self.allocation))
        head = self.manager.commit_all(
            self.allocation, message="Commit the poisoned candidate")
        self.assertNotEqual(head, self.base)
        self.assertEqual(self.manager.observe_head(self.allocation), head)
        self.assertFalse(self.manager.is_dirty(self.allocation))
        self.assertEqual(os.listdir(self.markers), [])

    def test_verify_git_probes_leave_no_marker(self):
        (self.worktree / ".gitignore").write_text("dist/\n")
        for name in ("dist", "__pycache__"):
            (self.worktree / name).mkdir()
            (self.worktree / name / "dropping").write_text("x")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.worktree),
                         ["__pycache__", "dist"])
        state = verify._git_reference_state(
            self.worktree, tracked_ref_names=("refs/heads/main",))
        self.assertEqual(state["head"], self.base)
        self.assertEqual(state["branch"], "refs/heads/agentos/poisoned")
        self.assertEqual(state["refs"], {
            "refs/heads/agentos/poisoned": self.base,
            "refs/heads/main": self.base})
        self.assertFalse(verify._worktree_clean(self.worktree))
        self.assertEqual(os.listdir(self.markers), [])


class SubjectShapingTest(NativeMissionFixture):
    """Regression for locally finalized candidate subject shaping at harness seam."""


    def _allocated_with_service(self, *, goal="Test goal", delivery_title=None, mission_id=None):
        service = self.mission_service()
        idx = len(self.graph.nodes_of_type("Run", limit=1000)) + 1
        allocation = service._worktree_manager(self.repo).allocate(
            run_id=f"run-shape-{idx}", base_commit=self.base,
            branch_name=f"agentos/shape-{idx}",
        )
        payload = {"goal": goal, "repository": {"root": self.repo.as_posix(), "base_commit": self.base, "base_branch": "main"}}
        if delivery_title is not None:
            payload["delivery"] = {"title": delivery_title}
        # Need a Mission node for fallback resolution
        run = self.graph.put_node(
            "Run", {"engine": "test", "allocation": allocation.to_dict()},
            {"creator": "test"},
        )
        mission = self.bound_mission("RUNNING", run, payload, mission_id)
        return service, mission, run, allocation

    def _commit_direct(self, allocation, message):
        # Bypass manager.commit_all to create an unshaped commit directly
        path = Path(allocation.worktree_path)
        (path / "b.txt").write_text("content\n")
        subprocess.run(["/usr/bin/git", "add", "-A"], cwd=path, check=True, capture_output=True)
        subprocess.run(
            ["/usr/bin/git", "-c", "user.name=Agent OS", "-c", "user.email=agentos@local", "commit", "-m", message],
            cwd=path, check=True, capture_output=True,
        )
        return _git(path, "rev-parse", "HEAD")

    def _record_cohort_launch(self, mission_id, run_id, allocation):
        service = self.mission_service()
        self.graph.put_node(
            "Event",
            {"kind": "best_of_n.cohort_launched",
             "at": "2026-08-28T00:00:00Z", "mission_id": mission_id,
             "run_id": run_id,
             "owner_process": {
                 "pid": os.getpid(),
                 "process_identity": {"pid": os.getpid(), "started_at": "1"},
             },
             "candidates": [{
                 "ordinal": 1, "candidate_id": f"candidate-{mission_id}",
                 "branch_name": allocation.branch_name,
                 "run_dir_name": allocation.run_id,
                 "repository_root": allocation.repository_root,
             }]},
            {"creator": "test", "mission": mission_id},
        )
        return service

    def test_live_cohort_survives_cleanup_through_shape_and_identity_bind(
        self,
    ):
        service, mission, run, allocation = self._allocated_with_service()
        service = self._record_cohort_launch(mission.id, run.id, allocation)
        long_subject = ("candidate ownership " * 8).strip()
        head_before = self._commit_direct(allocation, long_subject)

        with mock.patch(
            "agentos.service.identity_still_matches", return_value=True,
        ):
            findings = service._reconcile_orphaned_cohorts()
        self.assertEqual(findings[0]["action"],
                         "best_of_n_cohort_owner_alive")
        self.assertTrue(Path(allocation.worktree_path).is_dir())

        bound = []
        with mock.patch.object(
            service, "_verify_and_review",
            side_effect=lambda _m, _r, alloc, mgr, **_k: bound.append(
                (alloc.worktree_path, mgr.observe_head(alloc))),
        ):
            service._finalize_succeeded_run(
                mission.id, run, allocation, service._worktree_manager(
                    self.repo), cursor=service._cursor(mission.id))

        shaped_head = service._worktree_manager(self.repo).observe_head(
            allocation)
        self.assertNotEqual(head_before, shaped_head)
        self.assertEqual(bound, [(allocation.worktree_path, shaped_head)])

    def test_long_subject_shaped_word_boundary_with_body(self):
        # 200-char model subject settles as shaped word-boundary subject with intact body
        service, mission, run, allocation = self._allocated_with_service(
            goal="Fallback goal that should not be used", delivery_title="Fallback title"
        )
        long_subject = ("word " * 40).strip()  # 199 chars with spaces
        # ensure over 72 and has word boundaries
        self.assertGreater(len(long_subject), 72)
        # pad to 200
        long_subject = long_subject + " extra"
        self.assertGreater(len(long_subject), 72)
        head_before = self._commit_direct(allocation, long_subject)
        # Call REAL service seam (not helper alone)
        ok = service._ensure_head_subject_compliant(mission.id, run, allocation, self.manager, cursor=service._cursor(mission.id))
        self.assertTrue(ok)
        new_head = self.manager.observe_head(allocation)
        # Subject should be shaped <=72 and word-boundary
        subject = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%s"], cwd=allocation.worktree_path, capture_output=True, text=True, check=True).stdout.strip()
        self.assertLessEqual(len(subject), 72)
        self.assertNotIn("  ", subject)
        # Must be word-boundary cut of original (not mid-word)
        self.assertTrue(long_subject.startswith(subject))
        # Original boundary after subject should be space (word boundary)
        if len(subject) < len(long_subject):
            self.assertEqual(long_subject[len(subject)], " ")
        # Full body should contain original message intact
        body = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%B"], cwd=allocation.worktree_path, capture_output=True, text=True, check=True).stdout
        self.assertIn(long_subject, body)
        # head bound afterwards equals amended head
        self.assertNotEqual(head_before, new_head)
        self.assertEqual(new_head, self.manager.observe_head(allocation))
        # event recorded
        events = [n for _, n in self.graph.neighbors(run.id, edge_type="produced", direction="out") if n.payload.get("kind") == "harness.shaped_subject"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["old_head"], head_before)
        self.assertEqual(events[0].payload["new_head"], new_head)

    def test_compliant_subject_byte_identical(self):
        service, mission, run, allocation = self._allocated_with_service()
        compliant = "Fix short subject within limit"
        self.assertLessEqual(len(compliant), 72)
        head_before = self._commit_direct(allocation, compliant)
        body_before = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%B"], cwd=allocation.worktree_path, capture_output=True, text=True, check=True).stdout
        ok = service._ensure_head_subject_compliant(mission.id, run, allocation, self.manager, cursor=service._cursor(mission.id))
        self.assertTrue(ok)
        head_after = self.manager.observe_head(allocation)
        self.assertEqual(head_before, head_after)
        body_after = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%B"], cwd=allocation.worktree_path, capture_output=True, text=True, check=True).stdout
        self.assertEqual(body_before, body_after)
        events = [n for _, n in self.graph.neighbors(run.id, edge_type="produced", direction="out") if n.payload.get("kind") == "harness.shaped_subject"]
        self.assertEqual(len(events), 0)

    def test_model_committed_head_amended_once(self):
        service, mission, run, allocation = self._allocated_with_service(goal="Goal A")
        long_subject = ("amend " * 20).strip()
        self.assertGreater(len(long_subject), 72)
        head_before = self._commit_direct(allocation, long_subject)
        # Drive the REAL finalization caller: shaping then the identity bind
        # on the same allocation. The mocked bind captures the head it is
        # handed at call time — the head verification would bind.
        bound_heads = []
        with mock.patch.object(
            service, "_verify_and_review",
            side_effect=lambda _m, _r, alloc, mgr, **_k: bound_heads.append(
                mgr.observe_head(alloc)),
        ):
            service._finalize_succeeded_run(
                mission.id, run, allocation, self.manager,
                cursor=service._cursor(mission.id))
        head_once = self.manager.observe_head(allocation)
        self.assertNotEqual(head_before, head_once)
        self.assertEqual(bound_heads, [head_once])
        # Second pass through the caller is a no-op amend, same bound head.
        with mock.patch.object(
            service, "_verify_and_review",
            side_effect=lambda _m, _r, alloc, mgr, **_k: bound_heads.append(
                mgr.observe_head(alloc)),
        ):
            service._finalize_succeeded_run(
                mission.id, run, allocation, self.manager,
                cursor=service._cursor(mission.id))
        self.assertEqual(bound_heads, [head_once, head_once])
        # Only one shaped event
        events = [n for _, n in self.graph.neighbors(run.id, edge_type="produced", direction="out") if n.payload.get("kind") == "harness.shaped_subject"]
        self.assertEqual(len(events), 1)

    def test_head_equals_base_noop(self):
        service, mission, run, allocation = self._allocated_with_service()
        # No commit beyond base, HEAD == base
        self.assertEqual(self.manager.observe_head(allocation), allocation.base_commit)
        # Even if base subject is over limit, shaping is skipped
        # Create a long subject on base? base is "init" which is compliant; test noop anyway
        ok = service._ensure_head_subject_compliant(mission.id, run, allocation, self.manager, cursor=service._cursor(mission.id))
        self.assertTrue(ok)
        self.assertEqual(self.manager.observe_head(allocation), allocation.base_commit)
        events = [n for _, n in self.graph.neighbors(run.id, edge_type="produced", direction="out") if n.payload.get("kind") in ("harness.shaped_subject", "harness.shape_subject_failed")]
        self.assertEqual(len(events), 0)

    def test_shaping_exception_returns_stop_signal(self):
        service, mission, run, allocation = self._allocated_with_service()
        # Create a commit to ensure HEAD != base
        self._commit_direct(allocation, "needs shaping but will fail")
        # Force exception by patching manager method; drive the REAL caller
        # with the bind mocked so non-invocation is direct evidence, not an
        # inference from mission state.
        with mock.patch.object(self.manager, "ensure_head_subject_compliant", side_effect=RuntimeError("injected shaping failure")):
            with mock.patch.object(service, "_verify_and_review") as bind:
                service._finalize_succeeded_run(
                    mission.id, run, allocation, self.manager,
                    cursor=service._cursor(mission.id))
        bind.assert_not_called()
        # Should have recorded harness.shape_subject_failed
        events = [n for _, n in self.graph.neighbors(run.id, edge_type="produced", direction="out") if n.payload.get("kind") == "harness.shape_subject_failed"]
        self.assertEqual(len(events), 1)
        # Should have failed the run with blocked reason run.subject_shaping_failed
        row = service._mission_row(mission.id)
        self.assertEqual(row["state"], "FAILED")
        self.assertIn("run.subject_shaping_failed", str(row.get("blocked_reason") or ""))

    def test_boundary_less_token_fallback_to_delivery_title(self):
        service, mission, run, allocation = self._allocated_with_service(
            goal="Goal that is also long but should be ignored due to delivery title",
            delivery_title="Delivery title words provide fallback subject when model token has no boundary"
        )
        # boundary-less over-limit token: single word >72 with no spaces
        token = "x" * 80
        self.assertGreater(len(token), 72)
        self.assertNotIn(" ", token)
        head_before = self._commit_direct(allocation, token)
        ok = service._ensure_head_subject_compliant(mission.id, run, allocation, self.manager, cursor=service._cursor(mission.id))
        self.assertTrue(ok)
        subject = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%s"], cwd=allocation.worktree_path, capture_output=True, text=True, check=True).stdout.strip()
        self.assertLessEqual(len(subject), 72)
        # Should be derived from delivery title words, not "mission" and not mid-word token
        self.assertNotEqual(subject, token[:72])
        self.assertIn("Delivery", subject)
        self.assertNotIn("x" * 10, subject)
        # Word boundary check: subject should be prefix of delivery title at word boundary
        delivery_norm = " ".join("Delivery title words provide fallback subject when model token has no boundary".split())
        self.assertTrue(delivery_norm.startswith(subject))
        if len(subject) < len(delivery_norm):
            self.assertEqual(delivery_norm[len(subject)], " ")
        # Fallback to 'mission' when even fallback's first word exceeds limit
        service2, mission2, run2, allocation2 = self._allocated_with_service(
            goal="g", delivery_title="y" * 80
        )
        head2_before = self._commit_direct(allocation2, token)
        ok2 = service2._ensure_head_subject_compliant(mission2.id, run2, allocation2, service2._worktree_manager(self.repo), cursor=service2._cursor(mission2.id))
        self.assertTrue(ok2)
        subject2 = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%s"], cwd=allocation2.worktree_path, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(subject2, "mission")

    def test_commit_all_shapes_and_preserves_body(self):
        # Directly test WorktreeManager.commit_all shaping
        service, mission, run, allocation = self._allocated_with_service()
        # Create untracked change
        path = Path(allocation.worktree_path)
        (path / "new.txt").write_text("hello\n")
        long_msg = ("commit_all " * 20).strip()
        self.assertGreater(len(long_msg), 72)
        head = self.manager.commit_all(allocation, message=long_msg)
        subject = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%s"], cwd=path, capture_output=True, text=True, check=True).stdout.strip()
        self.assertLessEqual(len(subject), 72)
        body = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%B"], cwd=path, capture_output=True, text=True, check=True).stdout
        self.assertIn(long_msg, body)
        # compliant case byte-identical
        (path / "another.txt").write_text("world\n")
        compliant = "Short compliant subject"
        head2 = self.manager.commit_all(allocation, message=compliant)
        subject2 = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%s"], cwd=path, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(subject2, compliant)
        body2 = subprocess.run(["/usr/bin/git", "log", "-1", "--format=%B"], cwd=path, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(body2, compliant)

if __name__ == "__main__":
    unittest.main()
