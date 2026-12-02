"""Disposable Git and fake runner proof; no provider or live acceptance calls."""

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.brain import OperatorBrain
from agentos import brain_trust, goal_acceptance as acceptance
from agentos.goal_contract import parse_goal_contract
from agentos.ids import ulid
from agentos.oracle.jobs import Jobs
from tests.factories import NativeGraphCase
from tests.support import git, wait_until


class NativeOnlySourceTest(unittest.TestCase):
    def test_brain_helpers_have_no_sqlite_fallbacks(self):
        root = Path(__file__).resolve().parents[1] / 'agentos'
        forbidden = (
            r'\bhasattr\s*\([^)]*,\s*[\'\"]database[\'\"]\s*\)',
            r'\bisinstance\s*\([^)]*\bProjectGraph\b',
            r'\bdb_path\b',
            r'\bgraph\s*\.\s*operational\s*\(',
        )
        for name in ('goal_acceptance.py', 'brain_recovery.py', 'brain_canary.py'):
            source = (root / name).read_text(encoding='utf-8')
            for pattern in forbidden:
                with self.subTest(file=name, pattern=pattern):
                    self.assertNotRegex(source, pattern)


class GoalAcceptanceTest(NativeGraphCase):
    def test_no_goal_needs_no_job_runner(self):
        acceptance.enqueue(SimpleNamespace(_active_intent_node=lambda: None))

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "fixture")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        self.service = self.make_service(oracle_transports={"stub": object()})
        self.mission = self.mission(ulid(), goal="fixture", payload={
            "repository": {"root": str(self.repo), "base_commit": self.commit}})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        self.graph.put_edge(self.mission.id, run.id, "executed_as")
        self.graph.put_node("Receipt", {"effect": "merge", "run": run.id, "sha": self.commit},
                            {"creator": "agentos"})
        self.advance(self.mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                     ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"), run_id=run.id)
        self.jobs = Jobs(self.service)
        self.addCleanup(self.jobs.close)
        self.brain = OperatorBrain(self.service, self.repo, transport="stub", jobs=self.jobs)
        self.brain.nudge(f"Check {self.mission.id}\n## Acceptance\n[\"python3\", \"-c\", \"assert 1 == 1\"]")
        self.goal = self.brain._active_intent_node()
        self.request = {"goal_id": self.goal.id, "goal_digest": self.goal.digest,
                        "mission_id": self.mission.id, "merge_commit": self.commit,
                        "repo_root": str(self.repo), "actor": self.brain.actor}

    def runner(self, ok=True):
        observation = SimpleNamespace(ok=ok, to_dict=lambda: {
            "exit_code": 0 if ok else 1, "stdout_tail": "x" * 5000, "stderr_tail": ""})
        runner = mock.Mock()
        runner.run.return_value = observation
        return mock.Mock(return_value=runner), runner

    def test_merge_bound_pass_is_idempotent_and_cleans_disposable_checkout(self):
        factory, runner = self.runner()
        first = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        second = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        self.assertEqual(first, second)
        self.assertEqual(first["signal"], "passed")
        runner.run.assert_called_once()
        kwargs = runner.run.call_args.kwargs
        self.assertEqual(kwargs["head_commit"], self.commit)
        self.assertFalse(kwargs["network"])
        self.assertFalse(kwargs["cwd"].exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.commit)
        event = self.graph.require(first["event_id"])
        self.assertEqual(len(event.payload["observations"][0]["stdout_tail"].encode()), 4000)
        self.assertEqual(self.brain._active_intent_node().id, self.goal.id)

    def test_nonzero_is_failed_not_complete(self):
        factory, _ = self.runner(False)
        result = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        self.assertEqual(result["signal"], "failed")
        self.assertEqual(self.brain.standing_intent()["status"], "active")

    def protect_unrelated_goal_prefix(self):
        self.brain.nudge(self.goal.payload['statement'] +
            '\n## Budget\nderived_ideas 2\n## Derivation paths\nREADME.md\nmaintenance')
        self.goal = self.brain._active_intent_node()
        self.request.update(goal_id=self.goal.id, goal_digest=self.goal.digest)
        self.enterContext(mock.patch.object(brain_trust, 'FLOOR_MODULES',
                                           (*brain_trust.FLOOR_MODULES, 'maintenance/guard.py')))
        contract = parse_goal_contract(self.goal.payload['statement'])
        self.assertEqual([finding['code'] for finding in contract.findings], ['goal_contract.enforcement_path'])
        self.assertEqual(contract.derivation_paths, ('README.md',))
        return contract

    def test_current_goal_acceptance_survives_unrelated_protection_without_replacement(self):
        contract = self.protect_unrelated_goal_prefix()
        factory, runner = self.runner()
        with mock.patch('agentos.oracle.jobs.run_goal_acceptance', side_effect=lambda service, **request:
                acceptance.run_goal_acceptance(service, **request, runner_factory=factory)):
            acceptance.enqueue(self.brain)
            wait_until(lambda: self.jobs.snapshot()[0]['status'] == 'done', describe='Acceptance did not settle')
        job = self.jobs.get(self.jobs.snapshot()[0]['job_id'])
        self.assertEqual(job['request']['goal_digest'], self.goal.digest)
        self.assertEqual(job['result']['signal'], 'passed')
        self.assertEqual(runner.run.call_args.kwargs['argv'], list(contract.acceptance[0]))
        self.assertEqual(runner.run.call_args.kwargs['head_commit'], self.commit)
        self.assertFalse(runner.run.call_args.kwargs['network'])
        self.assertEqual(self.brain._active_intent_node().digest, self.goal.digest)
        self.assertEqual(self.brain.standing_intent()['status'], 'active')

    def test_protection_drift_does_not_waive_current_goal_or_acceptance_preflight(self):
        contract = self.protect_unrelated_goal_prefix()
        factory, runner = self.runner()
        with mock.patch('agentos.goal_contract.preflight_verification', return_value=[{
                'severity': 'blocking', 'code': 'supervisor_spawning_module'}]):
            acceptance.enqueue(self.brain)
            self.assertEqual(self.jobs.snapshot(), [])
            result = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        self.assertEqual(result['signal'], 'unavailable')
        runner.run.assert_not_called()
        self.assertEqual(parse_goal_contract(self.goal.payload['statement']).acceptance, contract.acceptance)

    def test_protection_drift_does_not_authorize_acceptance_after_pause(self):
        self.protect_unrelated_goal_prefix()
        self.brain.conversational_intent('/pause')
        factory, runner = self.runner()
        acceptance.enqueue(self.brain)
        self.assertEqual(self.jobs.snapshot(), [])
        result = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        self.assertEqual(result['signal'], 'unavailable')
        runner.run.assert_not_called()

    def test_checkout_failure_is_unavailable_not_a_failed_check(self):
        factory, runner = self.runner()
        with mock.patch.object(acceptance, "_checkout", side_effect=OSError("fixture missing")):
            result = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        self.assertEqual(result["signal"], "unavailable")
        runner.run.assert_not_called()

    def test_superseded_goal_cannot_launch(self):
        self.brain.nudge("New assignment")
        factory, runner = self.runner()
        result = acceptance.run_goal_acceptance(self.service, **self.request, runner_factory=factory)
        self.assertEqual(result["signal"], "unavailable")
        runner.run.assert_not_called()

    def test_queued_binding_cannot_select_another_commit(self):
        factory, runner = self.runner()
        request = {**self.request, "merge_commit": "a" * 40}
        result = acceptance.run_goal_acceptance(self.service, **request, runner_factory=factory)
        self.assertEqual(result["signal"], "unavailable")
        runner.run.assert_not_called()

    def test_queue_deduplicates_and_jobs_delivers_recorded_result(self):
        factory, runner = self.runner()
        def run(**request):
            return acceptance.run_goal_acceptance(self.service, **request, runner_factory=factory)
        with mock.patch("agentos.oracle.jobs.run_goal_acceptance", side_effect=lambda service, **request: run(**request)):
            acceptance.enqueue(self.brain)
            acceptance.enqueue(self.brain)
            wait_until(lambda: self.jobs.snapshot()[0]["status"] == "done", describe=lambda: "fixture job did not finish")
        self.assertEqual(len(self.jobs.snapshot()), 1)
        runner.run.assert_called_once()
        self.assertEqual(acceptance.latest(self.brain, self.goal)["signal"], "passed")

    def test_empty_contract_queues_nothing(self):
        self.brain.nudge(f"Observe {self.mission.id}")
        acceptance.enqueue(self.brain)
        self.assertEqual(self.jobs.snapshot(), [])

    def test_restart_preserves_queued_work_and_requires_retry_for_uncertain_attempt(self):
        with mock.patch.object(self.jobs, "launch"):
            acceptance.enqueue(self.brain)
        job_id = self.jobs.snapshot()[0]["job_id"]
        # Seed the interrupted attempt through the native ledger; restarting
        # the registry must retain it until an explicit retry.
        claim = self.jobs.store.claim(self.scope, self.project, job_id, expected_version=0)
        self.jobs.store.finish(self.scope, self.project, job_id, claim["token"],
                               error_code="planning.interrupted_restart")
        self.jobs.close()
        recovered = Jobs(self.service)
        self.addCleanup(recovered.close)
        recovered.reconcile()
        self.brain.jobs = recovered
        acceptance.enqueue(self.brain)
        self.assertEqual(len(recovered.snapshot()), 1)
        state = acceptance.latest(self.brain, self.goal)
        self.assertEqual(state["signal"], "not_recorded")
        self.assertEqual(state["unsettled_jobs"][0]["error_code"], "planning.interrupted_restart")
        factory, runner = self.runner()
        with mock.patch("agentos.oracle.jobs.run_goal_acceptance", side_effect=lambda service, **request:
                        acceptance.run_goal_acceptance(service, **request, runner_factory=factory)):
            recovered.retry(job_id)
            wait_until(lambda: recovered.get(job_id)["status"] == "done", describe=lambda: "retry did not settle")
        runner.run.assert_called_once()
        self.assertEqual(recovered.get(job_id)["request"]["merge_commit"], self.commit)
