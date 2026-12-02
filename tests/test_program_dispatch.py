"""Program dispatch gating, and settlement of the combined result on its final proof (roadmap E12)."""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factories import NativeGraphCase  # noqa: E402
from test_external_candidate import receipt  # noqa: E402
from test_program_admission import DELIVERED, approved_child, child_run, graph_totals, program_contract
from tests.native_case import refuse_sqlite_graph  # noqa: E402
from test_program_candidates import ProgramCandidateCase  # noqa: E402

from agentos import program_admission as admission  # noqa: E402
from agentos.ids import ulid  # noqa: E402
from agentos import program_candidates as candidates  # noqa: E402
from agentos import program_dispatch as dispatch  # noqa: E402
from agentos.program_contract import ProgramContractError, record_program_revision, reload_program_revision  # noqa: E402
from agentos.program_reducer import project_program  # noqa: E402
from agentos.runner.worktrees import WorktreeManager  # noqa: E402

WIDE = {"max_active_children": 100, "max_launches_per_window": 100, "window_seconds": 60}
NOW = 10_000.0


def generated(path):
    return {"facts": {"generated_outputs": [{"path": path}]}}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ProgramDispatchTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.parent = self.graph.put_node("Idea", {"text": "ship the feature"}, {"creator": "owner"})
        self.children = {}

    def program(self, names, *, dependencies=None, paths=None, dossiers=None, parallel_safe=()):
        """Record one revision over ``names``; integration_order follows the names' order."""
        paths, dossiers = paths or {}, dossiers or {}
        for name in names:
            payload = {"goal": f"part {name}", "repository": {"root": str(self.root)}}
            if name in dossiers:
                payload["impact_dossier"] = dossiers[name]
            mission = self.mission(ulid(), goal=payload["goal"], payload=payload)
            self.children[name] = approved_child(self.graph, name, self.root, mission)
        contract = program_contract(self.parent, self.children, dependencies or {}, self.root)
        contract["owner_authority"]["writable_paths"] = ["agentos", "build", "src"]
        for name, row in zip(sorted(self.children), contract["children"]):
            row["authority"] = {**row["authority"], "writable_paths": paths.get(name, [f"src/{name}"])}
            if name in parallel_safe:
                row["parallel_safe_with"] = [self.mid(peer) for peer in parallel_safe if peer != name]
        contract["integration_order"] = [self.mid(name) for name in names]
        return record_program_revision(self.graph, contract)

    def mid(self, name):
        return self.children[name]["mission"].id

    def blocker(self, name, states=None, *, launched=None, now=NOW, limits=WIDE):
        states = {self.mid(key): value for key, value in (states or {}).items()}
        launched = {self.mid(key): value for key, value in (launched or {}).items()}
        return admission.launch_blocker(
            self.graph, self.mid(name), state_of=lambda mission_id: states.get(mission_id, "APPROVED"),
            launched_at=launched.get, now=now, limits=limits)

    def node_count(self):
        return graph_totals(self)[0]

    def pin_updated_at(self, name, stamp):
        # WorkflowStore uses PostgreSQL's clock_timestamp(), not the Python clock.
        # Pin only the clock field after the real transitions seed the state.
        self.admin.execute("UPDATE agentos.missions SET updated_at=%s WHERE workspace_id=%s AND id=%s",
                           (stamp, self.scope.workspace, self.mid(name)))

    def test_wide_fan_out_admits_the_cap_in_integration_order(self):
        names = [f"c{index}" for index in range(8)]
        revision = self.program(names)
        cap = {**WIDE, "max_active_children": 3}
        contract = reload_program_revision(self.graph, revision.node["id"]).contract.to_dict()
        state_of = lambda mission_id: "APPROVED"  # noqa: E731
        projection = project_program(dispatch.reducer_input(contract, state_of))
        admitted, waiting = dispatch.ready_set(contract, projection, state_of=state_of,
                                               launched_at=lambda mission_id: None, now=NOW, limits=cap)
        self.assertEqual(admitted, [self.mid(name) for name in names[:3]])
        self.assertEqual(set(waiting), {self.mid(name) for name in names[3:]})
        for name in names[:3]:
            self.assertIsNone(self.blocker(name, limits=cap))
        running = {name: "RUNNING" for name in names[:3]}
        for name in names[3:]:
            reason = self.blocker(name, running, limits=cap)
            self.assertTrue(reason.startswith("queued: program program-one"), reason)
            self.assertIn("active cap 3", reason)
            for holder in names[:3]:
                self.assertIn(self.mid(holder), reason)

    def test_a_join_launches_only_after_every_dependency_ends(self):
        self.program(["a", "b", "j"], dependencies={"j": ["a", "b"]})
        self.assertIn("child is pending", self.blocker("j"))
        waiting = self.blocker("j", {"a": "DRAFT_READY", "b": "RUNNING"})
        self.assertIn(f"waiting on {self.mid('b')}", waiting)
        self.assertNotIn(self.mid("a"), waiting)
        for ended in ({"a": "DRAFT_READY", "b": "MERGED"}, {"a": "ALREADY_SATISFIED", "b": "DRAFT_READY"}):
            self.assertIsNone(self.blocker("j", ended))

    def test_the_launch_window_holds_a_third_child_until_it_passes(self):
        self.program(["a", "b", "c"])
        states, launched = {"a": "RUNNING", "b": "RUNNING"}, {"a": NOW - 10, "b": NOW - 20}
        held = self.blocker("c", states, launched=launched, limits=None)
        self.assertIn("launch window of 2 per 60s", held)
        self.assertIn(self.mid("a"), held)
        self.assertIn(self.mid("b"), held)
        self.assertIsNone(self.blocker("c", states, launched=launched, now=NOW + 60, limits=None))

    def test_the_default_readers_use_the_canonical_mission_row(self):
        self.program(["a", "b", "c"])
        self.make_service()
        stamp = datetime.fromtimestamp(NOW - 5, timezone.utc).isoformat()
        for name in ("a", "b"):
            self.advance(self.mid(name), *DELIVERED[:2])
            self.pin_updated_at(name, stamp)
        self.assertEqual(admission.mission_launched_at(self.graph, self.mid("a")), NOW - 5)
        self.assertIn("launch window", admission.launch_blocker(self.graph, self.mid("c"), now=NOW))
        self.assertIsNone(admission.launch_blocker(self.graph, self.mid("c"), now=NOW + 60))

    def test_advanced_siblings_keep_counting_against_the_launch_window(self):
        self.program(["a", "b", "c"])
        launched = {"a": NOW - 10, "b": NOW - 20}
        for advanced in ({"a": "VERIFYING", "b": "DRAFT_READY"}, {"a": "REVIEWING", "b": "WAITING"}):
            held = self.blocker("c", advanced, launched=launched, limits=None)
            self.assertIn(f"launch window of 2 per 60s held by {self.mid('a')}, {self.mid('b')}", held)
            self.assertIsNone(self.blocker("c", advanced, launched=launched, now=NOW + 60, limits=None))
        self.make_service()
        run = self.graph.put_node("Run", {"mission_id": self.mid("a")}, {"creator": "agentos"})
        self.graph.put_edge(self.mid("a"), run.id, "executed_as")
        started = datetime.fromisoformat(run.created_at.replace("Z", "+00:00")).timestamp()
        self.advance(self.mid("a"), *DELIVERED)
        self.pin_updated_at("a", "2000-01-01T00:00:00+00:00")
        self.advance(self.mid("b"), *DELIVERED)
        self.pin_updated_at("b", datetime.fromtimestamp(started - 5, timezone.utc).isoformat())
        self.assertEqual(admission.mission_launched_at(self.graph, self.mid("a")), started)
        self.assertIn("launch window", admission.launch_blocker(self.graph, self.mid("c"), now=started + 1))
        self.assertIsNone(admission.launch_blocker(self.graph, self.mid("c"), now=started + 60))

    def test_a_conflicting_child_takes_no_cap_slot_from_a_disjoint_one(self):
        revision = self.program(["a", "b", "c"],
                                paths={"a": ["src/shared"], "b": ["src/shared/mod.py"], "c": ["src/other"]})
        cap = {**WIDE, "max_active_children": 2}
        states = {"a": "RUNNING"}
        self.assertConflict(self.blocker("b", states, limits=cap), "src/shared", "src/shared/mod.py")
        self.assertIsNone(self.blocker("c", states, limits=cap))
        contract = reload_program_revision(self.graph, revision.node["id"]).contract.to_dict()
        state_of = {self.mid("a"): "RUNNING"}.get
        projection = project_program(dispatch.reducer_input(contract, state_of))
        admitted, waiting = dispatch.ready_set(contract, projection, state_of=state_of,
                                               launched_at=lambda mission_id: None, now=NOW, limits=cap)
        self.assertEqual(admitted, [self.mid("c")])
        self.assertEqual(set(waiting), {self.mid("b")})
        self.assertNotIn("cap", waiting[self.mid("b")])

    def test_a_slot_frees_when_an_active_child_reaches_draft_ready(self):
        self.program(["a", "b", "c"])
        cap = {**WIDE, "max_active_children": 2}
        held = self.blocker("c", {"a": "RUNNING", "b": "WAITING"}, limits=cap)
        self.assertIn(f"active cap 2 held by {self.mid('a')}, {self.mid('b')}", held)
        self.assertIsNone(self.blocker("c", {"a": "DRAFT_READY", "b": "WAITING"}, limits=cap))

    def test_a_cancelled_dependency_blocks_only_its_dependents(self):
        self.program(["a", "b", "c", "d"], dependencies={"b": ["a"], "c": ["b"]})
        for ended in ("CANCELLED", "FAILED"):
            states = {"a": ended}
            self.assertIn(self.mid("a"), self.blocker("b", states))
            self.assertIn(self.mid("b"), self.blocker("c", states))
            self.assertIsNone(self.blocker("d", states))
        self.assertIn("child is blocked", self.blocker("b", {"a": "FAILED"}))

    def assertConflict(self, reason, *evidence):
        self.assertTrue(reason.startswith("queued: program program-one"), reason)
        for text in (self.mid("a"), self.mid("b"), *evidence):
            self.assertIn(text, reason)

    def test_an_overlapping_path_waits_even_when_declared_parallel_safe(self):
        self.program(["a", "b"], paths={"a": ["src/pkg"], "b": ["src/pkg/mod.py"]}, parallel_safe=("a", "b"))
        self.assertConflict(self.blocker("b", {"a": "RUNNING"}), "src/pkg", "src/pkg/mod.py")
        self.assertIsNone(self.blocker("b", {"a": "MERGED"}))

    def test_a_protected_prefix_waits(self):
        self.program(["a", "b"], paths={"b": ["agentos/service.py"]})
        self.assertConflict(self.blocker("b", {"a": "RUNNING"}), "protected prefix agentos/service.py")

    def test_empty_writable_paths_wait(self):
        self.program(["a", "b"], paths={"b": []})
        self.assertConflict(self.blocker("b", {"a": "RUNNING"}), "empty writable_paths")
        self.assertIsNone(self.blocker("b", {"a": "MERGED"}))

    def test_a_proven_generated_output_fact_waits(self):
        shared = generated("build/out.json")
        self.program(["a", "b"], dossiers={"a": shared, "b": shared})
        self.assertConflict(self.blocker("b", {"a": "RUNNING"}), "generated_outputs", "build/out.json")

    def test_disjoint_paths_and_dossier_gaps_alone_launch(self):
        truncated = {**generated("build/a.json"), "truncated": True}
        self.program(["a", "b", "c"], dossiers={"a": truncated, "c": generated("build/c.json")})
        self.assertIsNone(self.blocker("b", {"a": "RUNNING"}))
        self.assertIsNone(self.blocker("c", {"a": "RUNNING"}))

    def test_the_gate_is_idempotent_and_writes_nothing(self):
        self.program(["a", "b", "c"], paths={"c": ["src/a"]})
        before = self.node_count()
        states = {"a": "RUNNING"}
        first = [self.blocker(name, states) for name in ("b", "c")]
        second = [self.blocker(name, states) for name in ("b", "c")]
        self.assertEqual(first, second)
        self.assertIsNone(first[0])
        self.assertIn("src/a", first[1])
        self.assertEqual(self.node_count(), before)
        loose = self.graph.put_node("Mission", {"goal": "alone"}, {"creator": "owner"})
        self.assertIsNone(admission.launch_blocker(self.graph, loose.id, now=NOW))

    def test_candidate_facts_follow_graph_creation_order_and_new_work_supersedes_changes(self):
        revision = self.program(["a", "b", "c", "d"], dependencies={"b": ["a"], "c": ["b"]})
        contract = revision.contract.to_dict()
        state_of = lambda child: "DRAFT_READY"  # noqa: E731
        history_of = lambda child: admission.mission_history(self.graph, child)  # noqa: E731
        for minute, name in enumerate(("a", "b", "c", "d"), start=1):
            child_run(self.graph, self.mid(name), minute, f"{name}-first")
        original = dispatch.reducer_input(contract, state_of)
        single_heads = dispatch.reducer_input(contract, state_of, history_of=history_of)
        states = lambda data: {row["identity"]: row["state"] for row in project_program(data)["children"]}  # noqa: E731
        self.assertEqual(states(original), states(single_heads))
        self.assertFalse(any(fact["kind"] == "change" for fact in single_heads["facts"]))
        child_run(self.graph, self.mid("a"), 5, "a-second")
        changed = dispatch.reducer_input(contract, state_of, history_of=history_of)
        facts = changed["facts"]
        changes = [fact for fact in facts if fact["kind"] == "change"]
        self.assertEqual(changes, [{"kind": "change", "change_kind": "candidate", "child": self.mid("a"),
                                    "sequence": 3}])
        self.assertEqual([fact["child"] for fact in facts], [self.mid(name) for name in ("b", "c", "d", "a", "a")])
        self.assertEqual(states(changed), {self.mid(name): state for name, state in
                                          (("a", "verified"), ("b", "invalidated"),
                                           ("c", "invalidated"), ("d", "verified"))})
        self.assertEqual(changed, dispatch.reducer_input(
            contract, state_of, history_of=lambda child: list(reversed(history_of(child)))))
        # Re-delivery of the same head creates no additional change.
        child_run(self.graph, self.mid("a"), 6, "a-second")
        repeated = dispatch.reducer_input(contract, state_of, history_of=history_of)
        self.assertEqual([fact for fact in repeated["facts"] if fact["kind"] == "change"], changes)
        # A newer, headless Run still ranks fresh dependent work after the change.
        child_run(self.graph, self.mid("b"), 7)
        refreshed = states(dispatch.reducer_input(contract, state_of, history_of=history_of))
        self.assertEqual(refreshed[self.mid("b")], "verified")
        self.assertEqual(refreshed[self.mid("c")], "invalidated")

    def test_headless_history_preserves_all_existing_child_states(self):
        revision = self.program(["a", "b", "c", "d", "e", "f", "g"], dependencies={"g": ["b"]})
        states = dict(zip((self.mid(name) for name in "abcdefg"),
                          ("RUNNING", "DRAFT_READY", "MERGED", "FAILED", "CANCELLED", "ALREADY_SATISFIED", "APPROVED")))
        for minute, name in enumerate(reversed("abcdefg"), start=1):
            child_run(self.graph, self.mid(name), minute)
        contract = revision.contract.to_dict()
        old = project_program(dispatch.reducer_input(contract, states.get))
        new = project_program(dispatch.reducer_input(
            contract, states.get, history_of=lambda child: admission.mission_history(self.graph, child)))
        self.assertEqual({row["identity"]: row["state"] for row in old["children"]},
                         {row["identity"]: row["state"] for row in new["children"]})
        self.assertEqual(new["invalidation"]["changes"], [])


class ProofRunner:
    """The contained runner's stand-in: a command passes when its last word is ``pass``."""

    def __init__(self, case):
        self.case = case

    def run(self, *, argv, cwd, base_commit, head_commit, network, **_):
        checked_out = WorktreeManager._run_git(Path(cwd), "rev-parse", "HEAD").stdout.strip()
        self.case.ran.append({"argv": list(argv), "head": head_commit, "checkout": checked_out, "network": network})
        if self.case.during_proof:
            self.case.during_proof()
        code = 0 if argv[-1] == "pass" else 1
        made = receipt(argv, base_commit, head_commit, exit_code=code)
        return SimpleNamespace(to_dict=lambda: {"exit_code": code, "timed_out": False, "receipt": made})


class ProgramSettlementTest(ProgramCandidateCase):
    """One candidate-bound delivered result, only after final proof passes on the combined commit."""

    def setUp(self):
        super().setUp()
        self.states, self.ran, self.validated, self.during_proof, self.qualified = {}, [], [], None, True
        for name in "abc":
            self.advance(self.mid(name), *DELIVERED)

    def hold_child(self, name):
        if admission.mission_state(self.graph, self.mid(name)) == "DRAFT_READY":
            self.advance(self.mid(name), ("RECOMPOSE_BLOCKED", "verification_failed"))

    def program(self, requirements=("check-api pass", "check-ui pass"), supersedes=None):
        contract = program_contract(self.parent, self.children, {}, self.repo)
        contract["repository"]["base_strategy"]["commit"] = self.base
        contract["final_proof_requirements"] = list(requirements)
        return record_program_revision(self.graph, contract, supersedes_revision_id=supersedes)

    def deliver_all(self):
        return {name: self.deliver(name, {f"src/{name}/work.txt": f"from {name}\n"}, minute)
                for minute, name in enumerate("abc", start=1)}

    def state_of(self, mission_id):
        return self.states.get(mission_id, "DRAFT_READY")

    def validate(self, made, **binding):
        self.validated.append(binding)
        return self.qualified

    def seams(self):
        return {"state_of": self.state_of, "runner_factory": lambda root: ProofRunner(self),
                "receipt_validator": self.validate}

    def settle(self, revision):
        return candidates.settle_program(self.graph, revision.node_id, manager=lambda: self.manager, **self.seams())

    def view(self, revision):
        return admission.project(self.graph, revision.node_id, state_of=self.state_of)["settlement"]

    def footprint(self):
        return graph_totals(self)

    def combined_commit(self, revision):
        return candidates.combined_candidate(self.graph, revision.node_id, base=self.base,
                                             manager=lambda: self.manager)["commit"]

    def test_passing_final_proof_settles_one_result_bound_to_the_combined_commit(self):
        revision = self.program()
        heads = self.deliver_all()
        outcome = self.settle(revision)
        commit = self.combined_commit(revision)
        self.assertEqual((outcome["state"], outcome["reason"], outcome["commit"]), ("delivered", None, commit))
        self.assertEqual([row["argv"] for row in self.ran], [["check-api", "pass"], ["check-ui", "pass"]])
        for row in self.ran:
            self.assertEqual((row["head"], row["checkout"], row["network"]), (commit, commit, False))
        self.assertEqual({(row["head_commit"], row["base_commit"]) for row in self.validated}, {(commit, self.base)})
        [proof] = candidates.final_proofs(self.graph, revision.node_id)
        binding = proof.payload["binding"]
        self.assertEqual(proof.payload["verdict"], "pass")
        self.assertEqual((binding["revision"], binding["contract_digest"], binding["commit"]),
                         (revision.node_id, revision.digest, commit))
        self.assertEqual(binding["child_heads"], [{"mission_id": self.mid(name), "head": heads[name]}
                                                  for name in "abc"])
        self.assertEqual(binding["final_proof_requirements"], ["check-api pass", "check-ui pass"])
        [settled] = candidates.settlements(self.graph, revision.node_id)
        self.assertEqual((settled.id, settled.payload["final_proof"], settled.payload["binding"]),
                         (outcome["settlement"], proof.id, binding))
        before = self.footprint()[:2]
        self.assertEqual(self.settle(revision), outcome)
        self.assertEqual(len(self.ran), 2)
        self.assertEqual(self.footprint()[:2], before)
        self.assertEqual(self.view(revision), outcome)
        self.assertEqual(len(self.git("worktree", "list", "--porcelain").split("worktree ")), 2)

    def test_service_reconciliation_settles_through_the_contained_runner_once(self):
        revision = self.program()
        self.deliver_all()
        service = self.make_service()
        with mock.patch("agentos.external_candidate._default_runner", lambda root: ProofRunner(self)), \
                mock.patch("agentos.external_candidate._default_validator", self.validate):
            first = service.reconcile_supersession_cleanup()
            second = service.reconcile_supersession_cleanup()
        settled = [row for row in first if row.get("revision") == revision.node_id]
        self.assertEqual([row["state"] for row in settled], ["delivered"])
        self.assertEqual(settled[0]["commit"], self.combined_commit(revision))
        self.assertIn(settled[0], second)
        self.assertEqual(len(candidates.settlements(self.graph, revision.node_id)), 1)
        self.assertEqual(len(self.ran), 2)

    def test_failed_or_unqualified_proof_holds_delivery_and_is_not_rerun(self):
        revision = self.program(("check-api pass", "check-ui fail"))
        self.deliver_all()
        held = self.settle(revision)
        reason = "program_settlement.failed_final_proof:check-ui fail:check_failed"
        self.assertEqual((held["state"], held["reason"]), ("held", reason))
        self.assertEqual((self.settle(revision), len(self.ran)), (held, 2))
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.assertEqual(self.view(revision), held)
        self.qualified = False
        unqualified = self.program(("check-api pass",), supersedes=revision.node_id)
        refused = self.settle(unqualified)["reason"]
        self.assertEqual(refused, "program_settlement.failed_final_proof:check-api pass:receipt_invalid")

    def test_undelivered_children_wait_and_a_missing_head_holds(self):
        revision = self.program()
        self.deliver("a", {"src/a/work.txt": "from a\n"}, 1)
        self.deliver("b", {"src/b/work.txt": "from b\n"}, 2)
        self.states[self.mid("c")] = "RUNNING"
        before = self.footprint()
        self.assertEqual(self.settle(revision), {"revision": revision.node_id, "state": "waiting",
                                                 "reason": f"program_settlement.children_undelivered:{self.mid('c')}"})
        self.assertEqual(self.footprint(), before)
        self.assertEqual(self.git("for-each-ref", "refs/agentos/program-combined"), "")
        self.states.clear()
        child_run(self.graph, self.mid("c"), 3)  # a headless Run delivered nothing
        self.assertEqual(self.settle(revision)["reason"], f"program_combined.missing_head:{self.mid('c')}")
        self.assertEqual((self.ran, candidates.final_proofs(self.graph, revision.node_id)), ([], []))

    def test_a_binding_that_moves_during_proof_holds_and_the_pass_is_never_reused(self):
        revision = self.program()
        self.deliver_all()

        def redeliver_b():
            self.during_proof = None
            self.later = self.deliver("b", {"src/b/work.txt": "from b, again\n"}, 9)

        self.during_proof = redeliver_b
        held = self.settle(revision)
        self.assertEqual((held["state"], held["reason"]),
                         ("held", "program_settlement.stale_final_proof:child_heads"))
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.assertEqual(self.view(revision), held)
        delivered = self.settle(revision)
        self.assertEqual(delivered["state"], "delivered")
        self.assertNotEqual(delivered["final_proof"], held["final_proof"])
        self.assertNotEqual(delivered["commit"], held["commit"])
        self.assertEqual([row["head"] for row in self.ran],
                         [held["commit"]] * 2 + [delivered["commit"]] * 2)
        self.assertTrue(self.ancestor(self.later, delivered["commit"]))
        self.states[self.mid("a")] = "RUNNING"
        self.assertEqual(self.settle(revision), delivered)

    def test_a_child_leaving_delivery_during_proof_holds_as_stale(self):
        revision = self.program()
        self.deliver_all()
        self.during_proof = lambda: self.hold_child("a")
        held = self.settle(revision)
        self.assertEqual(held["reason"], "program_settlement.stale_final_proof:child_states")
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])

    def test_superseding_the_revision_during_proof_holds_without_a_receipt(self):
        revision = self.program()
        self.deliver_all()

        def supersede():
            self.during_proof = None
            self.later = self.program(supersedes=revision.node_id)

        self.during_proof = supersede
        held = self.settle(revision)
        self.assertEqual((held["state"], held["reason"]),
                         ("held", "program_settlement.stale_final_proof:revision_superseded"))
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.assertEqual(self.view(revision), held)
        self.assertEqual((self.settle(revision), len(self.ran)), (held, 2))
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        delivered = self.settle(self.later)
        self.assertEqual((delivered["state"], delivered["revision"]), ("delivered", self.later.node_id))
        self.assertNotEqual(delivered["final_proof"], held["final_proof"])
        self.assertEqual(len(self.ran), 4)

    def test_a_child_head_or_state_change_just_before_settlement_holds_without_a_receipt(self):
        revision = self.program()
        self.deliver_all()
        record = candidates._record_settlement

        def racing(change):
            def settle(*args):
                change()
                return record(*args)
            return mock.patch.object(candidates, "_record_settlement", side_effect=settle)

        with racing(lambda: self.advance(self.mid("a"), ("RECOMPOSE_BLOCKED", "verification_failed"))):
            left = self.settle(revision)
        self.assertEqual((left["state"], left["reason"]),
                         ("held", "program_settlement.stale_final_proof:child_states"))
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.states.clear()
        self.transition_event_row(self.mid("a"), "DRAFT_READY", "retry_pipeline")
        with racing(lambda: self.deliver("b", {"src/b/work.txt": "from b, again\n"}, 9)):
            moved = self.settle(revision)
        self.assertEqual((moved["state"], moved["reason"]), ("held", "program_settlement.stale_final_proof:child_heads"))
        self.assertEqual(moved["final_proof"], left["final_proof"])
        self.assertEqual(candidates.settlements(self.graph, revision.node_id), [])
        self.assertEqual(len(self.ran), 2)
        delivered = self.settle(revision)
        self.assertEqual(delivered["state"], "delivered")
        self.assertNotEqual((delivered["final_proof"], delivered["commit"]), (moved["final_proof"], moved["commit"]))
        self.assertEqual([row["head"] for row in self.ran], [moved["commit"]] * 2 + [delivered["commit"]] * 2)

    def test_changed_revision_or_requirements_prove_anew(self):
        first = self.program(("check-api pass",))
        self.deliver_all()
        self.during_proof = lambda: self.hold_child("a")
        self.assertEqual(self.settle(first)["state"], "held")  # a pass, but not settled
        self.during_proof = None
        self.states.clear()
        self.transition_event_row(self.mid("a"), "DRAFT_READY", "retry_pipeline")
        second = self.program(("check-api pass", "check-ui pass"), supersedes=first.node_id)
        service = SimpleNamespace(graph=self.graph, _worktree_manager=lambda root: self.manager)
        self.assertEqual(candidates.current_program_revisions(self.graph), [second.node_id])
        [outcome] = candidates.reconcile_settlements(service, **self.seams())
        self.assertEqual((outcome["revision"], outcome["state"]), (second.node_id, "delivered"))
        [proof] = candidates.final_proofs(self.graph, second.node_id)
        self.assertEqual(proof.payload["binding"]["final_proof_requirements"], ["check-api pass", "check-ui pass"])
        self.assertEqual([row["argv"][0] for row in self.ran], ["check-api", "check-api", "check-ui"])
        self.assertEqual(candidates.settlements(self.graph, first.node_id), [])
        with mock.patch.object(candidates, "settle_program", side_effect=KeyError("boom")):
            [failed] = candidates.reconcile_settlements(service)
        self.assertEqual(failed["reason"], "program_settlement.reconcile_failed:KeyError")

    def test_projection_reports_held_and_delivered_results_without_writing(self):
        revision = self.program()
        self.deliver_all()
        before = self.footprint()
        self.assertEqual(self.view(revision)["reason"], "program_settlement.missing_final_proof")
        self.states[self.mid("b")] = "WAITING"
        self.assertEqual(self.view(revision)["state"], "waiting")
        with mock.patch.object(candidates, "reload_program_revision",
                               side_effect=ProgramContractError("program_contract.revision_node_digest_invalid")):
            unverified = candidates.settlement_view(self.graph, revision.node_id, state_of=self.state_of)
        self.assertEqual(unverified["reason"], f"program_settlement.revision_unverified:{revision.node_id}")
        self.assertEqual(self.footprint(), before)
        self.states.clear()
        delivered = self.settle(revision)
        written = self.footprint()
        self.assertEqual(self.view(revision), delivered)
        self.assertEqual(admission.project(self.graph, revision.node_id, state_of=self.state_of)["settlement"],
                         delivered)
        self.assertEqual(self.footprint(), written)

    def test_undeclared_or_unparseable_requirements_hold(self):
        for requirements, reason in (([], "program_settlement.final_proof_undeclared"),
                                     (['check "open'], 'program_settlement.final_proof_invalid:check "open')):
            with self.assertRaises(candidates.ProgramCandidateRefused) as caught:
                candidates.final_proof_commands({"final_proof_requirements": requirements})
            self.assertEqual(caught.exception.reason, reason)
        revision = self.program([])
        self.deliver_all()
        self.assertEqual(self.settle(revision)["reason"], "program_settlement.final_proof_undeclared")


if __name__ == "__main__":
    unittest.main()
