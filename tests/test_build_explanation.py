"""The Build explanation on disposable PostgreSQL: records only, unknowns kept."""

import tempfile
from pathlib import Path
from uuid import uuid4

from agentos.build_explanation import explain_build
from agentos.build_product import FINISHED, BuildProductError
from agentos.storage import delivery_attempts
from agentos.storage.database import Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tests.factories import make_service
from tests.native_case import NativeCase

GATE_RED = "Pre-landing gate failed: tools/fixture_proof.py"
IGNORED = ("cannot bind original candidate identity: candidate worktree has ignored content "
           "outside exact HEAD: apps/control-center/dist-preview/\n")


class BuildExplanationTest(NativeCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.host = IdentityAdmin(self.admin).host(self.scope.workspace, "fixture")
        self.service = self.make(self.graph)

    def make(self, graph):
        service = make_service(graph, self.root, persistence=PostgresServicePersistence(
            graph, host=self.host, notification_channels=[]))
        self.addCleanup(service.notifier.close)
        return service

    def build(self, label, *, usage=True, gate="green", merged=True, attempts=(), checks=None):
        self.mission(label, payload={"engine": "claude", "repository": {"root": "/repos/app"}})
        self.advance(label, ("APPROVED", "approve"))
        run = self.graph.put_node("Run", {"engine": "claude", "execution_host": "local"},
                                  {"creator": "fixture", "mission": label})
        self.graph.put_edge(label, run.id, "executed_as")
        self.advance(label, ("RUNNING", "launch"), run_id=run.id)
        for kind, extra in (("run.started", {}), ("run.finished", {"status": "succeeded"})):
            event = self.graph.put_node("Event", {"kind": kind, **extra}, {"creator": "fixture"})
            self.graph.put_edge(run.id, event.id, "produced")
        if usage:
            event = self.graph.put_node("Event", {
                "kind": "run.usage", "engine": "claude", "effective_model": "claude-opus-5",
                "execution_host": "local", "tokens": 1200, "cost_usd": 0.5,
                "wall_time_seconds": 90}, {"creator": "fixture"})
            self.graph.put_edge(run.id, event.id, "produced")
        evidence = self.graph.put_node("Evidence", checks or {"passed": True, "observations": [{}]},
                                       {"creator": "fixture"})
        self.graph.put_edge(run.id, evidence.id, "produced")
        review = self.graph.put_node("Review", {
            "approve": True, "reviewer_engine": "codex",
            "usage_observations": [{"engine": "codex", "tokens": 300, "cost_usd": None}]},
            {"creator": "fixture"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        pr = self.graph.put_node("PullRequest", {
            "number": 7, "url": f"https://github.com/fixture/repo/pull/{label}",
            "repository": "fixture/repo", "head_branch": label, "head_commit": "b" * 40},
            {"creator": "fixture"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        gate_payload = {"effect": "prospective_merge_gate", "run": run.id, "disposition": gate,
                        "failed_modules": [] if gate == "green" else ["tools/fixture_proof.py"]}
        receipt = self.graph.put_node("Receipt", gate_payload, {"creator": "fixture"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")
        self.advance(label, ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                     ("DRAFT_READY", "delivered"), run_id=run.id)
        self.attempt(label, run, pr, *attempts)
        if merged:
            merge = self.graph.put_node("Receipt", {"effect": "merge", "run": run.id,
                                                     "url": pr.payload["url"], "sha": "c" * 40},
                                        {"creator": "fixture"})
            self.graph.put_edge(merge.id, pr.id, "receipt_of")
            self.advance(label, ("MERGED", "merge_finalized"), run_id=run.id)
        return run, pr

    def attempt(self, label, run, pr, *phases):
        body = {"attempt_id": str(uuid4()), "mission_id": label, "run_id": run.id, "pr_id": pr.id,
                "reserved_at": "2026-09-25T00:00:00+00:00"}
        with self.graph.transaction() as tx:
            for phase in phases:
                name, _, abandoned = phase.partition(":")
                body = {key: value for key, value in body.items() if key != "abandoned"}
                body = {**body, "phase": name, **({"abandoned": abandoned} if abandoned else {})}
                delivery_attempts.record(tx, delivery_attempts.latest(tx, label), body)

    def kinds(self, view):
        return [step["kind"] for step in view["timeline"]]

    def test_merged_build_explains_every_recorded_step(self):
        self.build("merged", attempts=("reserved", "issued", "merged"))
        view = explain_build(self.service, "merged")
        self.assertEqual(view["state"], FINISHED)
        for kind in ("created", "approved", "run", "verification", "review", "pull_request",
                     "gate", "merge_attempt", "merged"):
            self.assertIn(kind, self.kinds(view))
        self.assertEqual(self.kinds(view)[:3], ["created", "approved", "run"])
        self.assertEqual(self.kinds(view)[-1], "merged")
        run_step = next(step for step in view["timeline"] if step["kind"] == "run")
        self.assertEqual(run_step["model"]["value"], "claude-opus-5")
        self.assertEqual(run_step["host"]["value"], "local")
        self.assertEqual(run_step["duration_seconds"]["value"], 90)
        self.assertEqual(run_step["cost_usd"]["value"], 0.5)
        review = next(step for step in view["timeline"] if step["kind"] == "review")
        self.assertEqual((review["verdict"]["value"], review["reviewer"]["value"]), ("approved", "codex"))
        self.assertEqual(review["cost_usd"], {"status": "not_recorded"})
        self.assertEqual(view["now"]["next_action"]["kind"], "none")
        phases = [step["phase"]["value"] for step in view["timeline"] if step["kind"] == "merge_attempt"]
        self.assertEqual(phases, ["reserved", "issued", "merged"])
        review_cost = next(item for item in view["cost"]["phases"] if item["phase"] == "review")
        self.assertEqual(review_cost["unknown_cost_records"], 1)
        self.assertEqual(view["cost"]["total"]["cost_usd"]["value"], 0.5)
        self.assertFalse(view["cost"]["complete"])

    def test_red_gate_names_failed_module_and_recorded_next_action(self):
        self.build("red", gate="verification_failed", merged=False)
        self.service._set_blocked("red", GATE_RED)
        view = explain_build(self.service, "red")
        self.assertIn(GATE_RED, view["now"]["waiting_on"])
        self.assertEqual(view["now"]["failed_modules"], ["tools/fixture_proof.py"])
        action = view["now"]["next_action"]
        self.assertEqual(action["kind"], "owner_step")
        self.assertIn("will not retry the merge automatically", action["detail"])
        gate = next(step for step in view["timeline"] if step["kind"] == "gate")
        self.assertEqual(gate["label"], "Pre-landing gate did not pass")
        self.assertNotIn("merged", self.kinds(view))
        self.assertNotEqual(view["now"]["last_effect"]["kind"], "blocked")

    def test_redriven_merge_attempt_shows_restart_and_redrive(self):
        run, pr = self.build("redrive", merged=False, attempts=("reserved", "aborted:lease_expired"))
        marker = self.graph.put_node("Event", {"kind": "delivery.automatic_redrive"},
                                     {"creator": "fixture"})
        self.graph.put_edge(run.id, marker.id, "produced")
        view = explain_build(self.service, "redrive")
        self.assertEqual(self.kinds(view)[-3:], ["merge_attempt", "merge_attempt", "redrive"])
        aborted = view["timeline"][-2]
        self.assertEqual((aborted["phase"]["value"], aborted["abandoned"]["value"]),
                         ("aborted", "lease_expired"))
        self.assertEqual(view["now"]["last_effect"]["kind"], "redrive")
        self.attempt("redrive", run, pr, "reserved", "issued", "merged")
        phases = [step["phase"]["value"] for step in explain_build(self.service, "redrive")["timeline"]
                  if step["kind"] == "merge_attempt"]
        self.assertEqual(phases, ["reserved", "aborted", "reserved", "issued", "merged"])

    def test_unknown_cost_is_not_recorded_never_zero(self):
        self.build("unknown", usage=False)
        view = explain_build(self.service, "unknown")
        run_step = next(step for step in view["timeline"] if step["kind"] == "run")
        for field in ("model", "duration_seconds", "tokens", "cost_usd"):
            self.assertEqual(run_step[field], {"status": "not_recorded"}, field)
        execution = next(item for item in view["cost"]["phases"] if item["phase"] == "execution")
        self.assertEqual(execution["cost_usd"], {"status": "not_recorded"})
        self.assertEqual(execution["unknown_cost_records"], 1)
        self.assertEqual(view["cost"]["total"]["cost_usd"], {"status": "not_recorded"})

    def test_other_principal_is_refused_and_reader_cannot_write(self):
        self.build("private-build")
        outsider = self.identities.principal(self.scope.workspace, self.identities.person(
            self.scope.workspace, "outsider"), provider="fixture", subject="outsider")
        self.identities.membership(self.scope.workspace, self.private, outsider, "owner")
        other = self.make(ProjectGraph(self.database, Scope(self.scope.workspace, outsider), self.private))
        with self.assertRaises(BuildProductError) as refused:
            explain_build(other, "private-build")
        self.assertEqual(refused.exception.code, "build.not_found")
        before = self.graph.mutation_token()
        reading = explain_build(self.make(self.reader_graph()), "private-build")
        self.assertEqual(reading["build_id"], "private-build")
        self.assertEqual(self.graph.mutation_token(), before)

    def test_failed_checks_explain_each_failed_command(self):
        observations = [
            {"argv": ["pnpm", "build"], "exit_code": 126, "stderr_tail": IGNORED, "stdout_tail": ""},
            {"argv": ["pnpm", "test"], "exit_code": 1, "stderr_tail": "",
             "stdout_tail": "AssertionError: expected 3 to equal 4\n"},
            {"argv": ["pytest"], "exit_code": 0, "stdout_tail": "ok"}]
        self.build("red-checks", merged=False, checks={"passed": False, "observations": observations})
        view = explain_build(self.service, "red-checks")
        check = next(step for step in view["timeline"] if step["kind"] == "verification")
        self.assertEqual(check["label"], "Checks failed")
        failures = check["diagnosis"]["failures"]
        self.assertEqual([(item["argv"], item["exit_code"], item["category"]) for item in failures],
                         [(["pnpm", "build"], 126, "platform"), (["pnpm", "test"], 1, "candidate")])
        self.assertEqual(failures[0]["output"], [{"stream": "stderr", "tail": IGNORED.strip()}])
        self.assertEqual(view["now"]["verification"]["summary"],
                         "Verification failed: platform (candidate has ignored content outside HEAD)")
        self.assertIn("Fix Agent OS, then retest", view["now"]["verification"]["next_step"])
        self.build("green-checks")
        passed = explain_build(self.service, "green-checks")
        self.assertIsNone(passed["now"]["verification"])
        self.assertNotIn("diagnosis", next(
            step for step in passed["timeline"] if step["kind"] == "verification"))
