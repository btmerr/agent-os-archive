"""Program children wait at launch, and a Program settles on its final proof, on the native backend (roadmap E12)."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agentos import program_admission as admission
from agentos import program_candidates as candidates
from agentos.ids import ulid
from agentos.program_contract import PROGRAM_REVISION_KIND, record_program_revision
from agentos.runner.worktrees import WorktreeManager
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.graph import BoundReads
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.native_case import NativeCase
from tests.test_program_admission import approved_child, child_run, program_contract
from tests.test_program_dispatch import ProofRunner

DELIVERED = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
             ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))
SNAPSHOT_READS = ("get", "get_many", "neighbors", "mission_rows", "iter_type", "head_of")


class ProgramAdmissionNativeTest(NativeCase):
    def test_a_dependent_waits_on_the_canonical_state_of_its_dependency(self):
        parent = self.graph.put_node("Idea", {"text": "ship the feature"}, {"creator": "owner"})
        children = {name: approved_child(self.graph, name, "/repo", mission=self.mission(ulid(), goal=name))
                    for name in ("a", "b", "c")}
        record_program_revision(self.graph, program_contract(parent, children, {"b": ["a"]}, "/repo"))
        first, second, third = (children[name]["mission"].id for name in ("a", "b", "c"))
        self.assertEqual(admission.mission_state(self.graph, first), "SPEC_READY")
        self.assertIsNone(admission.launch_blocker(self.graph, first))
        self.assertIsNone(admission.launch_blocker(self.graph, third))
        self.assertIn(f"waiting on {first}", admission.launch_blocker(self.graph, second))
        self.assertIsNone(admission.launch_blocker(self.graph, second, state_of={first: "MERGED"}.get))
        loose = self.mission(ulid(), goal="alone")
        self.assertIsNone(admission.launch_blocker(self.graph, loose.id))


class ProgramSettlementNativeTest(NativeCase):
    """The service sweep settles on PostgreSQL only when the proof's inputs still stand in the settling transaction."""

    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory(prefix="native-program-settlement-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        (self.repo / "shared.txt").write_text("original\n")
        self.base = self.commit("approved base")
        blobs = BlobStore(root / "blobs")
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=blobs)
        host = self.identities.host(self.scope.workspace, "disposable settlement host")
        self.service = MissionService(self.graph, state_root=root / "state", engines={}, oracle_transports={},
                                      persistence=PostgresServicePersistence(
                                          self.graph, host=host, notification_channels=[], blobs=blobs))
        self.addCleanup(self.service.notifier.close)
        self.parent = self.graph.put_node("Idea", {"text": "ship the feature"}, {"creator": "owner"})
        self.children = {name: approved_child(self.graph, name, self.repo, mission=self.mission(ulid(), goal=name))
                         for name in "abc"}
        for name in "abc":
            self.advance(self.mid(name), *DELIVERED)
        self.ran, self.during_proof, self.before_settling = [], None, None
        self.snapshot_reads, self.bound_states, self.settling = [], [], False

    def git(self, *args):
        result = WorktreeManager._run_git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@local", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def mid(self, name):
        return self.children[name]["mission"].id

    def deliver(self, name, text, minute):
        """Commit a change off the base and record it as the child's newest delivered head."""
        self.git("checkout", "--detach", self.base)
        (self.repo / "src" / name).mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / name / "work.txt").write_text(text)
        head = self.commit(f"{name} delivers")
        self.git("checkout", "main")
        child_run(self.graph, self.mid(name), minute, head)
        return head

    def deliver_all(self):
        return {name: self.deliver(name, f"from {name}\n", minute) for minute, name in enumerate("abc", start=1)}

    def program(self, supersedes=None):
        contract = program_contract(self.parent, self.children, {}, str(self.repo))
        contract["repository"]["base_strategy"]["commit"] = self.base
        contract["final_proof_requirements"] = ["check-api pass", "check-ui pass"]
        return record_program_revision(self.graph, contract, supersedes_revision_id=supersedes)

    @contextmanager
    def observed(self):
        """The service's real seams, with the contained runner and validator stubbed and settlement reads watched."""
        record, bound_rows = candidates._record_settlement, BoundReads.mission_rows

        def settle(*args):
            if self.before_settling:
                change, self.before_settling = self.before_settling, None
                change()
            self.settling = True
            try:
                return record(*args)
            finally:
                self.settling = False

        def bound(reads, **options):
            self.bound_states.append(options["mission_id"])
            return bound_rows(reads, **options)

        def watched(name):
            original = getattr(ProjectGraph, name)

            def read(graph, *args, **options):
                if self.settling:
                    self.snapshot_reads.append(name)
                return original(graph, *args, **options)
            return mock.patch.object(ProjectGraph, name, read)

        with ExitStack() as patches:
            patches.enter_context(mock.patch("agentos.external_candidate._default_runner",
                                             lambda root: ProofRunner(self)))
            patches.enter_context(mock.patch("agentos.external_candidate._default_validator",
                                             lambda made, **binding: True))
            patches.enter_context(mock.patch.object(candidates, "_record_settlement", settle))
            patches.enter_context(mock.patch.object(BoundReads, "mission_rows", bound))
            for name in SNAPSHOT_READS:
                patches.enter_context(watched(name))
            yield

    def reconcile(self):
        """``{revision: outcome}`` for the Programs one pass of the service's restart-safe sweep settles."""
        with self.observed():
            outcomes = self.service.reconcile_supersession_cleanup()
        programs = {node.id for node in self.graph.iter_type("Idea", payload={"kind": PROGRAM_REVISION_KIND})}
        return {row["revision"]: row for row in outcomes if row.get("revision") in programs}

    def assert_held_without_receipt(self, revision, held, reason, projected=None):
        self.assertEqual((held["state"], held["reason"]), ("held", f"program_settlement.stale_final_proof:{reason}"))
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.assertEqual(admission.project(self.graph, revision.node_id)["settlement"], projected or held)
        self.assertEqual(self.snapshot_reads, [])
        # A superseded revision holds before any child state is read.
        expected = [] if reason == "revision_superseded" else sorted(self.mid(name) for name in "abc")
        self.assertEqual(sorted(self.bound_states), expected)
        self.bound_states.clear()

    def test_a_passing_proof_settles_once_reading_its_inputs_in_the_settling_transaction(self):
        revision = self.program()
        self.deliver_all()
        delivered = self.reconcile()[revision.node_id]
        self.assertEqual((delivered["state"], delivered["reason"]), ("delivered", None))
        self.assertEqual([row["head"] for row in self.ran], [delivered["commit"]] * 2)
        self.assertEqual(self.snapshot_reads, [])
        self.assertEqual(sorted(self.bound_states), sorted(self.mid(name) for name in "abc"))
        [settled] = candidates.settlements(self.graph, revision.node_id)
        self.assertEqual((settled.id, settled.payload["commit"]), (delivered["settlement"], delivered["commit"]))
        self.assertEqual(self.reconcile()[revision.node_id], delivered)
        self.assertEqual((len(candidates.settlements(self.graph, revision.node_id)), len(self.ran)), (1, 2))
        self.assertEqual(admission.project(self.graph, revision.node_id)["settlement"], delivered)

    def test_superseding_the_revision_during_proof_holds_and_its_pass_is_never_reused(self):
        revision = self.program()
        self.deliver_all()

        def supersede():
            self.during_proof = None
            self.later = self.program(supersedes=revision.node_id)

        self.during_proof = supersede
        held = self.reconcile()[revision.node_id]
        self.assert_held_without_receipt(revision, held, "revision_superseded")
        outcomes = self.reconcile()
        self.assertNotIn(revision.node_id, outcomes)  # no longer current
        delivered = outcomes[self.later.node_id]
        self.assertEqual((delivered["state"], delivered["revision"]), ("delivered", self.later.node_id))
        self.assertNotEqual(delivered["final_proof"], held["final_proof"])
        self.assertEqual(len(self.ran), 4)
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.assertEqual(candidates.settle_program(self.graph, revision.node_id,
                                                   manager=lambda: self.service._worktree_manager(str(self.repo))),
                         held)
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])

    def test_a_child_head_moving_just_before_settlement_holds_and_proves_anew(self):
        revision = self.program()
        self.deliver_all()
        self.before_settling = lambda: setattr(self, "later", self.deliver("b", "from b, again\n", 9))
        held = self.reconcile()[revision.node_id]
        self.assert_held_without_receipt(revision, held, "child_heads")
        delivered = self.reconcile()[revision.node_id]
        self.assertEqual(delivered["state"], "delivered")
        self.assertNotEqual((delivered["final_proof"], delivered["commit"]), (held["final_proof"], held["commit"]))
        self.assertEqual([row["head"] for row in self.ran], [held["commit"]] * 2 + [delivered["commit"]] * 2)
        self.assertEqual(WorktreeManager._run_git(self.repo, "merge-base", "--is-ancestor",
                                                  self.later, delivered["commit"]).returncode, 0)
        [settled] = candidates.settlements(self.graph, revision.node_id)
        self.assertEqual(settled.payload["final_proof"], delivered["final_proof"])

    def test_a_child_leaving_delivery_just_before_settlement_holds_and_waits(self):
        revision = self.program()
        self.deliver_all()
        self.before_settling = lambda: self.advance(self.mid("a"), ("RECOMPOSE_BLOCKED", "verification_failed"))
        held = self.reconcile()[revision.node_id]
        self.assertEqual(admission.mission_state(self.graph, self.mid("a")), "RECOMPOSE_BLOCKED")
        waiting = {"revision": revision.node_id, "state": "waiting",
                   "reason": f"program_settlement.children_undelivered:{self.mid('a')}"}
        self.assert_held_without_receipt(revision, held, "child_states", projected=waiting)
        self.assertEqual(self.reconcile()[revision.node_id], waiting)
        self.assertEqual(len(self.ran), 2)
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
