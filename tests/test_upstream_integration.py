"""Approval-bound integration on PostgreSQL with a real supervised fixture."""

from pathlib import Path
import sys
from unittest import mock

from agentos import upstream_integration
from agentos.mission import mission_digest, validate_mission_payload
from agentos.runner.adapter import PreparedRun, StreamSummary
from agentos.service import MissionService
from agentos.storage.service import PostgresServicePersistence
from tests.test_remote_lifecycle import NativeCandidateReturnTests, _git
from tests.support import wait_until


class ResolvingAdapter:
    def prepare_run(self, context):
        return PreparedRun((sys.executable, "-B", "-c",
            "from pathlib import Path; Path('hello.txt').write_text('upstream and repaired\\n'); print('Resolved merge')"),
            {"PATH": "/usr/bin:/bin"})

    def parse_stream(self, text):
        return StreamSummary(final_message=text)


class UpstreamIntegrationTests(NativeCandidateReturnTests):
    def configure_integration(self, *, enabled=True, approved=True):
        self.resume()  # privately import the original remote candidate
        # Match stripped Linux release workers: Git must not infer an identity
        # from a developer's home directory or host name, even for --no-commit.
        _git(self.repo, "config", "user.useConfigOnly", "true")
        host = self.identities.host(self.scope.workspace, "integration-test")
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        persistence = PostgresServicePersistence(self.graph, host=host, notification_channels=[])
        self.service = MissionService(self.graph, state_root=self.root / "state",
            engines={"stub": ResolvingAdapter()}, oracle_transports={}, persistence=persistence)
        self.addCleanup(self.service.notifier.close)
        self.service._engine_health_reason = mock.Mock(return_value=None)
        self.service._executor_prompt = mock.Mock(return_value="Resolve the approved conflict in hello.txt.")
        self.service._verify_and_review = mock.Mock()
        mission = self.mission("integrate", payload={
            "repository": {"root": str(self.repo), "base_branch": "main", "base_commit": self.base},
            "engine": "stub", "delivery": {"title": "Integrate the change", "integrate_upstream": enabled},
            "writable_paths": ["hello.txt", "new.txt"], "network": False,
            "verification_commands": [["python3", "-c", "print('ok')"]],
            "limits": {"timeout_seconds": 20, "max_files": 5, "max_diff_lines": 100},
        })
        source = self.graph.put_node("Run", {"engine": "stub", "allocation": self.allocation.to_dict()},
                                     {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(mission.id, source.id, "executed_as")
        if approved:
            digest = mission_digest(dict(mission.payload))
            decision = self.graph.put_node("Decision", {"mission_digest": digest}, {"creator": "fixture"})
            answer = self.graph.put_node("Answer", {"choice": "approve", "digest": digest, "base_commit": self.base},
                                         {"creator": str(self.scope.principal)})
            self.graph.put_edge(decision.id, mission.id, "decides")
            self.graph.put_edge(answer.id, decision.id, "answers")
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"), run_id=source.id)
        self.source, self.mission_id = source, mission.id

    def upstream(self, filename="hello.txt"):
        (self.repo / filename).write_text("upstream\n")
        _git(self.repo, "add", filename)
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "upstream")
        _git(self.repo, "push", "origin", "main")
        return _git(self.repo, "rev-parse", "HEAD")

    def integrate(self):
        return upstream_integration.advance(self.service, self.mission_id, self.source,
            self.allocation, self.manager, self.service._cursor(self.mission_id))

    def test_missing_opt_in_does_not_start_an_integration(self):
        self.configure_integration(enabled=False)
        self.upstream()
        self.assertFalse(self.integrate())
        self.assertEqual(upstream_integration.claims(self.service, self.mission_id), [])

    def test_flag_without_matching_owner_approval_is_refused(self):
        self.configure_integration(approved=False)
        self.upstream()
        self.assertTrue(self.integrate())
        self.assertIn("integration.approval_required", self.service._mission_row(self.mission_id)["blocked_reason"])
        self.assertEqual(upstream_integration.claims(self.service, self.mission_id), [])

    def test_clean_integration_preserves_both_changes_without_provider(self):
        self.configure_integration()
        target = self.upstream("new.txt")
        self.assertFalse(self.integrate())
        path = Path(self.allocation.worktree_path)
        self.assertEqual((path / "hello.txt").read_text(), "after\n")
        self.assertEqual((path / "new.txt").read_text(), "upstream\n")
        self.assertEqual(_git(path, "merge-base", target, "HEAD"), target)
        self.assertEqual(upstream_integration.claims(self.service, self.mission_id), [])

    def test_conflict_starts_one_supervised_run_and_requires_fresh_review(self):
        self.configure_integration()
        target = self.upstream()
        self.assertTrue(self.integrate())
        row = self.service._mission_row(self.mission_id)
        self.assertNotEqual(row["run_id"], self.source.id, row)
        self.assertEqual(row["state"], "RUNNING", row)
        run = self.graph.require(row["run_id"])
        self.assertEqual(run.payload["integration_of"], self.source.id)
        handle = self.service.registry.get(run.id)
        self.addCleanup(lambda: self.service.executor.cancel(handle) if handle.outcome() is None else None)
        wait_until(handle.outcome, describe="authorized integration supervisor did not record an outcome")
        self.assertEqual(handle.outcome()["status"], "succeeded")
        self.service._poll_running(self.service._mission_row(self.mission_id))
        self.service._verify_and_review.assert_called_once()
        path = Path(self.allocation.worktree_path)
        self.assertEqual((path / "hello.txt").read_text(), "upstream and repaired\n")
        self.assertEqual(_git(path, "merge-base", target, "HEAD"), target)
        self.assertEqual(len(upstream_integration.claims(self.service, self.mission_id)), 1)

    def test_uncertain_attempt_is_not_launched_again(self):
        self.configure_integration()
        self.upstream()
        self.service._event(self.source.id, upstream_integration.KIND, {"run_id": "uncertain"})
        self.assertTrue(self.integrate())
        self.assertIn("integration.attempt_already_claimed", self.service._mission_row(self.mission_id)["blocked_reason"])

    def test_concurrent_observation_waits_for_claimed_launch_without_replaying_it(self):
        self.configure_integration()
        self.upstream()
        with mock.patch("agentos.upstream_integration.time.time", return_value=100):
            self.service._event(self.source.id, upstream_integration.KIND,
                                {"run_id": "launch-in-progress", "claimed_at": 100})
            self.assertTrue(self.integrate())
        self.assertEqual(self.service._mission_row(self.mission_id)["state"], "RUNNING")
        self.assertEqual(self.manager.observe_head(self.allocation), self.head)
        with mock.patch("agentos.upstream_integration.time.time", return_value=401):
            self.assertTrue(self.integrate())
        self.assertEqual(self.service._mission_row(self.mission_id)["state"], "RECOVERY_REQUIRED")

    def test_out_of_scope_upstream_change_stops_before_mutation(self):
        self.configure_integration()
        self.upstream("outside.txt")
        before = self.manager.observe_head(self.allocation)
        self.assertTrue(self.integrate())
        self.assertEqual(self.manager.observe_head(self.allocation), before)
        self.assertIn("integration.upstream_scope_changed", self.service._mission_row(self.mission_id)["blocked_reason"])

    def test_non_boolean_integration_grants_are_rejected(self):
        for value in (1, "true", {}, []):
            errors = validate_mission_payload({"delivery": {"integrate_upstream": value}})
            self.assertIn("invalid:delivery.integrate_upstream", errors)

    def test_integration_always_requires_review_even_under_fast_policy(self):
        self.configure_integration()
        payload = dict(self.graph.require(self.mission_id).payload)
        with mock.patch("agentos.service.policy_mod.fast_path_enabled", return_value=True):
            self.assertFalse(MissionService._fast_path_for(payload))
            self.assertEqual(self.service._recorded_lane(self.mission_id)["workflow_mode"], "guarded")

    def test_full_local_capacity_does_not_spawn_or_consume_the_attempt(self):
        from agentos.runner.process import ProcessHandle, RunPaths
        self.configure_integration()
        self.upstream()
        other = self.mission("occupant", payload={"engine": "stub"})
        directory = self.root / "other-run"
        busy = self.graph.put_node("Run", {"engine": "stub", "supervisor_pid": 987654,
            "run_dir": str(directory)}, {"creator": "fixture", "mission": other.id})
        self.graph.put_edge(other.id, busy.id, "executed_as")
        self.service.registry.record(ProcessHandle(busy.id, 987654, RunPaths(directory)))
        self.advance(other.id, ("APPROVED", "approve"), ("RUNNING", "launch"), run_id=busy.id)
        with mock.patch.object(self.service, "_admission_controller") as controller:
            controller.return_value._engine_slot_cap.return_value = 1
            self.assertTrue(self.integrate())
        self.assertEqual(upstream_integration.claims(self.service, self.mission_id), [])
        self.assertEqual(self.service._mission_row(self.mission_id)["run_id"], self.source.id)
        self.assertEqual(self.manager.observe_head(self.allocation), self.head)

    def test_committed_out_of_scope_candidate_is_not_given_a_continuation(self):
        self.configure_integration()
        self.upstream()
        path = Path(self.allocation.worktree_path)
        (path / "outside.txt").write_text("outside\n")
        self.manager.commit_all(self.allocation, message="Unapproved edit")
        self.assertTrue(self.integrate())
        self.assertEqual(upstream_integration.claims(self.service, self.mission_id), [])
        self.assertIn("integration.scope_changed", self.service._mission_row(self.mission_id)["blocked_reason"])

    def test_prepared_return_wait_holds_repository_without_blocking_capacity_reads(self):
        from agentos.runner.process import ProcessHandle, RunPaths
        from agentos.storage.capacity import occupants
        self.configure_integration()
        remote_host = self.identities.host(self.scope.workspace, "finished-remote")
        directory = str(self.root / "remote-run")
        remote = self.graph.put_node("Run", {
            "execution_host": "finished-remote", "remote_run_dir": directory,
            "remote_location": {"supervisor_pid": 987655, "run_dir": directory},
        }, {"creator": "agentos", "mission": self.mission_id})
        with self.graph.transaction() as tx:
            self.service.registry.record_locked(tx.conn,
                ProcessHandle(remote.id, 987655, RunPaths(Path(directory))), host=remote_host)
        self.service.registry.mark(remote.id, "finished")
        prepared = self.graph.put_node("Run", {
            "run_kind": "prepared_candidate", "execution_host": "local",
            "prepared_candidate": {"remote_run_id": remote.id},
        }, {"creator": "agentos", "mission": self.mission_id})
        self.graph.put_edge(self.mission_id, prepared.id, "executed_as")
        self.service._observe(self.mission_id, "RUNNING", trigger="reconcile",
            cursor=self.service._cursor(self.mission_id), run_id=prepared.id)
        with self.graph.transaction() as tx:
            active = occupants(tx.conn, tx.scope)
        row = next(item for item in active if item["mission_id"] == self.mission_id)
        self.assertEqual(row["project_id"], self.project)
        self.assertEqual(row["writable_paths"], ["hello.txt", "new.txt"])
        self.assertIsNone(row["host_id"])
        from agentos.storage.database import StorageError
        # An unconfirmed source cannot free an engine slot.
        self.service.registry.mark(remote.id, "lost")
        with self.graph.transaction() as tx, self.assertRaisesRegex(StorageError, "active_run_unreconciled"):
            occupants(tx.conn, tx.scope)
        self.service.registry.mark(remote.id, "finished")
        self.service._event(prepared.id, upstream_integration.KIND, {"run_id": "unregistered-integration"})
        with self.graph.transaction() as tx, self.assertRaisesRegex(StorageError, "active_run_unreconciled"):
            occupants(tx.conn, tx.scope)
