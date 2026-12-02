"""A three-child Program drill: a changed dependency and a restart settle one combined result (roadmap E12).

Children a, b (depends on a) and c of one revision run through the real
launch gate (agentos/storage/service_launch.py start() with its native
collaborators doubled), dependent child candidates and the service's
settlement sweep, over a disposable repository and state root. a delivers
twice, the Graph and service reopen between a's second delivery and b's
relaunch, and the Program settles once; main then fast-forwards to the
settled commit.
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_program_admission as fixtures  # noqa: E402
from test_program_candidates import LaunchGraph, ProgramCandidateCase  # noqa: E402
from test_program_dispatch import ProofRunner  # noqa: E402

from agentos import program_admission as admission  # noqa: E402
from agentos import program_candidates as candidates  # noqa: E402
from agentos.storage.database import Database  # noqa: E402
from agentos.storage.project_graph import ProjectGraph  # noqa: E402
from agentos.storage.workflow import WorkflowStore  # noqa: E402
from tests.native_case import refuse_sqlite_graph  # noqa: E402
from agentos.program_contract import record_program_revision  # noqa: E402
from agentos.storage import service_launch  # noqa: E402


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ProgramDrillTest(ProgramCandidateCase):
    def setUp(self):
        super().setUp()
        self.ran, self.validated, self.during_proof = [], [], None
        self.state_root = self.root / "state"
        contract = fixtures.program_contract(self.parent, self.children, {"b": ["a"]}, self.repo)
        contract["repository"]["base_strategy"]["commit"] = self.base
        contract["final_proof_requirements"] = ["check-api pass", "check-ui pass"]
        self.revision = record_program_revision(self.graph, contract)
        self.service = self.make_service()

    def set_state(self, name, state):
        """Move canonical state through the native workflow's legal transitions."""
        current = admission.mission_state(self.graph, self.mid(name))
        if state == "DRAFT_READY":
            steps = (("DRAFT_READY", "retry_pipeline"),) if current == "RECOMPOSE_BLOCKED" else fixtures.DELIVERED[2:]
        else:
            steps = ((state, {"APPROVED": "approve", "RUNNING": "launch",
                              "RECOMPOSE_BLOCKED": "verification_failed"}[state]),)
        for target, trigger in steps:
            self.transition_event_row(self.mid(name), target, trigger)

    def states(self):
        return {name: admission.mission_state(self.graph, self.mid(name)) for name in "abc"}

    def launch(self, name, run_id):
        """start() with the real Program gate and candidate; returns what the doubled launch saw."""
        calls = {}
        mission_state = admission.mission_state

        def launch_state(graph, mission_id):
            state = mission_state(graph, mission_id)
            # The launch collaborators double admission of this explicit retry.
            # Keep the delivered mission's native recompose state until its new
            # work is recorded; dependency states still come from PostgreSQL.
            return "APPROVED" if mission_id == self.mid(name) and state == "RECOMPOSE_BLOCKED" else state

        controller = SimpleNamespace(canonical_repository_identity=lambda repository: "owner/repo",
                                     _engine_slot_cap=lambda engine, record_degradation=False: 1,
                                     _repo_slot_cap=lambda repository, identity=None: 1)
        service = SimpleNamespace(
            graph=LaunchGraph(self.graph), _admission_controller=lambda: controller,
            _worktree_manager=lambda root: self.manager, remote_transport=SimpleNamespace(run=None),
            _remote_canary_bindings={}, _remote_selection_identities={}, _remote_parking={},
            _observe=lambda mission_id, state, **kwargs: calls.setdefault("observed", kwargs),
            _enter_queue=lambda mission_id, payload, notify: calls.setdefault("queued", payload),
            show=lambda mission_id: {"id": mission_id})
        bound = SimpleNamespace(
            _worktree_manager=lambda root: self.manager, _leave_queue=lambda mission_id: None,
            _executor_prompt_with_ref=lambda payload, branch: ("prompt", {"ref": "prompt"}),
            _launch_engine=lambda **kwargs: calls.setdefault("local", kwargs) and SimpleNamespace(id="run"),
            _event=lambda *args: None)
        payload = {"engine": "codex", "repository": {"root": str(self.repo), "base_commit": self.base,
                                                     "base_branch": "main"}}

        class Worker:
            def __init__(worker, graph, *, host, launch, capacity_store):
                worker.graph, worker.launch = graph, launch

            def run(worker, mission_id, **kwargs):
                worker.launch(worker.graph, {"run_id": run_id, "reservation_id": "reservation"})

        with mock.patch.object(admission, "mission_state", side_effect=launch_state), \
                mock.patch.object(service_launch, "select_host", return_value=(None, None)), \
                mock.patch.object(service_launch, "host_binding", return_value={"host_id": "host"}), \
                mock.patch.object(service_launch, "DispatchWorker", Worker), \
                mock.patch.object(service_launch, "bound_service", return_value=bound), \
                mock.patch.object(service_launch, "close_bound_service"), \
                mock.patch.object(service_launch.gate_reissue, "prepare_start", side_effect=lambda b, m, a: (a, None)):
            service_launch.start(service, mock.MagicMock(), mission_id=self.mid(name), payload=payload,
                                 cursor=SimpleNamespace(version=1),
                                 assessment=SimpleNamespace(fingerprint="assessment"))
        return calls

    def work(self, name, launched, text, minute):
        """Commit the child's work in its allocated worktree and record it as the delivered head."""
        worktree = Path(launched["allocation"].worktree_path)
        (worktree / "src" / name).mkdir(parents=True, exist_ok=True)
        (worktree / "src" / name / "work.txt").write_text(text)
        head = self.commit(f"{name} works", cwd=worktree)
        fixtures.child_run(self.graph, self.mid(name), minute, head)
        return head

    def footprint(self):
        return fixtures.graph_totals(self)[:2]

    def projection(self):
        return admission.project(self.graph, self.revision.node_id)

    def validate(self, made, **binding):
        self.validated.append(binding)
        return True

    def sweep(self, service):
        with mock.patch("agentos.external_candidate._default_runner", lambda root: ProofRunner(self)), \
                mock.patch("agentos.external_candidate._default_validator", self.validate):
            return [row for row in service.reconcile_supersession_cleanup()
                    if row.get("revision") == self.revision.node_id]

    def test_changed_dependency_and_restart_settle_one_combined_result(self):
        for name in "abc":
            self.set_state(name, "APPROVED")

        # a launches on the approved base; while it runs, b waits on a and c launches.
        first_a = self.launch("a", "01m7drillruna000aaaa")
        self.assertEqual(first_a["local"]["allocation"].base_commit, self.base)
        self.set_state("a", "RUNNING")
        held = self.launch("b", "01m7drillrunb000aaaa")
        self.assertNotIn("local", held)
        self.assertIn("queued", held)
        self.assertTrue(held["observed"]["blocked"].startswith("queued: program program-one"),
                        held["observed"]["blocked"])
        self.assertIn(f"waiting on {self.mid('a')}", held["observed"]["blocked"])
        launched_c = self.launch("c", "01m7drillrunc000aaaa")
        self.assertEqual(launched_c["local"]["allocation"].base_commit, self.base)
        self.assertNotIn("program_candidate", launched_c["local"]["run_extra"])
        self.set_state("c", "RUNNING")

        # a delivers; b launches on a candidate that contains a's first head.
        a_first = self.work("a", first_a["local"], "from a\n", 1)
        self.set_state("a", "DRAFT_READY")
        first_b = self.launch("b", "01m7drillrunb001aaaa")
        manifest = first_b["local"]["run_extra"]["program_candidate"]
        self.assertEqual(first_b["local"]["allocation"].base_commit, manifest["candidate"])
        self.assertEqual(manifest["dependency_heads"], [{"mission_id": self.mid("a"), "head": a_first}])
        self.assertTrue(self.ancestor(a_first, manifest["candidate"]))
        self.set_state("b", "RUNNING")
        b_first = self.work("b", first_b["local"], "from b on a's first head\n", 2)
        self.set_state("b", "DRAFT_READY")
        c_head = self.work("c", launched_c["local"], "from c\n", 3)
        self.set_state("c", "DRAFT_READY")
        self.assertEqual(self.projection()["invalidation"]["invalidated"], [])

        # a delivers a second head; the projection marks b invalidated by a.
        self.set_state("a", "RECOMPOSE_BLOCKED")
        a_second = self.deliver("a", {"src/a/work.txt": "from a, again\n"}, 4)
        self.set_state("a", "DRAFT_READY")
        changed = self.projection()
        rows = {row["identity"]: row for row in changed["children"]}
        self.assertEqual((rows[self.mid("b")]["state"], rows[self.mid("b")]["invalidated"]), ("invalidated", True))
        self.assertFalse(rows[self.mid("a")]["invalidated"] or rows[self.mid("c")]["invalidated"])
        self.assertEqual(changed["invalidation"]["invalidated"], [self.mid("b")])
        [change] = changed["invalidation"]["changes"]
        self.assertEqual((change["child"], change["change_kind"], change["invalidated"]),
                         (self.mid("a"), "candidate", [self.mid("b")]))

        # The service restarts: the Graph and service reopen from the same state root and write nothing.
        states, before = self.states(), self.footprint()
        self.service.notifier.close()
        self.database.close()
        self.database = Database(self.runtime_dsn)
        self.addCleanup(self.database.close)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.workflow = WorkflowStore(self.database)
        self.service = self.make_service()
        self.assertEqual(self.footprint(), before)
        self.assertEqual(self.states(), states)
        self.assertEqual(self.projection(), changed)
        self.assertEqual(self.footprint(), before)

        # b is retried; its next candidate contains a's second head.
        self.set_state("b", "RECOMPOSE_BLOCKED")
        second_b = self.launch("b", "01m7drillrunb002aaaa")
        manifest = second_b["local"]["run_extra"]["program_candidate"]
        self.assertEqual(manifest["dependency_heads"], [{"mission_id": self.mid("a"), "head": a_second}])
        self.assertTrue(self.ancestor(a_second, manifest["candidate"]))
        self.assertFalse(self.ancestor(a_first, manifest["candidate"]))
        b_second = self.work("b", second_b["local"], "from b on a's second head\n", 5)
        self.set_state("b", "DRAFT_READY")
        self.assertEqual(self.projection()["invalidation"]["invalidated"], [])

        # One sweep settles the Program on a commit of every final head; a second writes and proves nothing.
        [settled] = self.sweep(self.service)
        commit = settled["commit"]
        self.assertEqual((settled["state"], settled["reason"]), ("delivered", None))
        for head in (a_second, b_second, c_head, self.base):
            self.assertTrue(self.ancestor(head, commit))
        self.assertFalse(self.ancestor(b_first, commit))
        self.assertEqual([row["head"] for row in self.ran], [commit, commit])
        [receipt] = candidates.settlements(self.graph, self.revision.node_id)
        self.assertEqual(receipt.payload["binding"]["child_heads"],
                         [{"mission_id": self.mid("a"), "head": a_second},
                          {"mission_id": self.mid("b"), "head": b_second},
                          {"mission_id": self.mid("c"), "head": c_head}])
        written = self.footprint()
        self.assertEqual(self.sweep(self.service), [settled])
        self.assertEqual(self.footprint(), written)
        self.assertEqual(len(self.ran), 2)
        self.assertEqual(self.projection()["settlement"], settled)

        # main fast-forwards to the settled commit and holds every child's final work.
        self.git("checkout", "main")
        self.git("merge", "--ff-only", commit)
        self.assertEqual(self.git("rev-parse", "main"), commit)
        self.assertEqual({name: (self.repo / "src" / name / "work.txt").read_text() for name in "abc"},
                         {"a": "from a, again\n", "b": "from b on a's second head\n", "c": "from c\n"})
        self.assertEqual((self.repo / "shared.txt").read_text(), "original\n")


if __name__ == "__main__":
    unittest.main()
