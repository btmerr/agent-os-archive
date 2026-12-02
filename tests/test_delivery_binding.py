"""Delivery is bound to the exact reviewed head, and missions can require a
human delivery decision after the overseer gate."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from agentos.runner.deliver import (
    GitHubDraftRemote, PullRequestObservation, PullRequestOutcome,
    PullRequestRecord,
)
from agentos.storage.database import StorageError
from tests.factories import NativeGraphCase
from tests.test_auto_merge import InstantVerificationRunner, StubRemote

from test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, _git,
    proposal,
)
from support import copy_repository_fixture, use_fly_verification_boundary, wait_until
from support_scorer import FakeGradeScorer


def wait_for_terminal(service, mission_id, states):
    observed = {}
    def poll():
        view = service.poll(mission_id=mission_id)
        observed.update(view)
        if view['state'] == 'APPROVED' and view.get('blocked_reason'):
            raise AssertionError('fixture dispatch blocked: ' + view['blocked_reason'])
        return view if view['state'] in states else None
    return wait_until(poll, describe=lambda: 'fixture mission did not reach its expected state',
                      evidence=lambda: observed)


# Missing tools on the Fly core: the shared fixture verifies with
# ["/usr/bin/grep", ...] and its stub scripts need /bin/sh, mkdir, echo and
# printf. Contained verification there ends with "cannot resolve or attest
# /usr/bin/grep" (exit 127, environment_missing_tool) — and equally for
# python3 — because every command's attestation hashes the host python3
# prefix (/usr/local), which holds bytecode this uid cannot read. The
# pipeline tests below therefore write and verify through python3 -c alone
# (git stays for the host-side commits) and run that check through the
# verification executor seam (ExecutingVerificationRunner).
GREETING_CHECK = [
    "python3", "-c",
    "import pathlib, sys; "
    "sys.exit(0 if 'hello' in pathlib.Path('src/out.txt').read_text() else 1)",
]


def greeting_proposal():
    return proposal(verify=[list(GREETING_CHECK)])


def python_ledgered(body, sentinel="AGENTOS-COMPLETE: stub run complete"):
    """``ledgered`` for python3 -c stubs: run ``body``, then print the
    conforming executor decision ledger and terminal sentinel."""
    tail = ["EXECUTOR DECISION LEDGER",
            "No material specification decisions; the specification settled "
            "every material choice.",
            "END EXECUTOR DECISION LEDGER", sentinel]
    return body + f"\nprint('\\n'.join({tail!r}))\n"


def write_greeting(text):
    return ("import pathlib\n"
            "pathlib.Path('src').mkdir(parents=True, exist_ok=True)\n"
            f"pathlib.Path('src/out.txt').write_text({text + chr(10)!r})\n")


PYTHON_GOOD_SCRIPT = python_ledgered(
    write_greeting("hello")
    + "import subprocess\n"
    "subprocess.run(['git', 'add', '-A'], check=True)\n"
    "subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t',\n"
    "                'commit', '-qm', 'add greeting'], check=True)\n"
)
# writes, no commit — the harness commits host-side
NO_COMMIT_SCRIPT = python_ledgered(write_greeting("hello"))
WRONG_GREETING_SCRIPT = python_ledgered(write_greeting("goodbye"))


class ExecutingVerificationRunner:
    """Executor seam for the verification step: like InstantVerificationRunner
    it skips containment (tested elsewhere), but it really runs the python3 -c
    greeting check in the worktree so pass/fail still comes from the
    command's own exit code."""

    def __init__(self, *, output_root):
        self.output_root = output_root

    def run(self, **kwargs):
        argv = list(kwargs["argv"])
        completed = subprocess.run(
            argv, cwd=kwargs["cwd"], capture_output=True, text=True,
            timeout=kwargs.get("timeout_seconds") or 600,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )

        class Observation:
            ok = completed.returncode == 0

            def to_dict(self):
                return {
                    "argv": argv,
                    "exit_code": completed.returncode,
                    "timed_out": False,
                    "stdout_tail": completed.stdout[-2000:],
                    "stderr_tail": completed.stderr[-2000:],
                    "base_commit": kwargs["base_commit"],
                    "head_commit": kwargs["head_commit"],
                    "manifest_digest": kwargs["manifest_digest"],
                    "manifest": kwargs["manifest"],
                    "containment": {
                        "provider": "unit-test-seam",
                        "applied": False,
                        "test_only": True,
                    },
                }

        return Observation()


class PythonStubEngine(StubEngine):
    """StubEngine whose scripted work runs through python3 -c, not /bin/sh."""

    def resolve_executable(self):
        return Path(shutil.which("python3") or sys.executable)

    def build_argv(self, *, worktree, model=None, network=False, prompt_path=None):
        return [self.resolve_executable().as_posix(), "-c", self.script]


def outcome_evidence(service, view, limit=4000):
    """The recorded blocked reason plus the tail of the full mission view
    (service.show) and of the latest verification observations, so an
    unexpected state names its cause (for example the missing tool) in the
    test's own failure output."""
    mission_id = view["mission_id"]
    try:
        full = service.show(mission_id)
    except Exception as error:  # diagnostics must not mask the assertion
        full = {"show_error": repr(error)}
    try:
        run_id = full.get("run_id") or view.get("run_id")
        observations = [
            node.payload.get("observations")
            for _, node in service.graph.neighbors(run_id, direction="out")
            if node.type == "Evidence" and "observations" in node.payload
        ][-1:] if run_id else []
    except Exception as error:
        observations = [repr(error)]
    shown = {key: full.get(key) for key in
             ("state", "blocked_reason", "evidence", "events", "show_error")
             if key in full}
    view_tail = json.dumps(shown, default=str, sort_keys=True)[-limit:]
    observation_tail = json.dumps(observations, default=str)[-limit:]
    return (f"blocked_reason={view.get('blocked_reason')!r}; "
            f"full view state={full.get('state')!r} "
            f"blocked_reason={full.get('blocked_reason')!r}; "
            f"view tail: {view_tail}; verification evidence tail: {observation_tail}")


class DeliveryPollingTest(unittest.TestCase):
    def test_blocked_fixture_dispatch_fails_instead_of_polling_forever(self):
        service = mock.Mock()
        service.poll.return_value = {'state': 'APPROVED', 'blocked_reason': 'queued: disk below floor'}
        with self.assertRaisesRegex(AssertionError, 'fixture dispatch blocked: queued: disk below floor'):
            wait_for_terminal(service, 'fixture-mission', {'DRAFT_READY'})
        service.poll.assert_called_once_with(mission_id='fixture-mission')


class DeliveryBindingFixture(NativeGraphCase):
    def setUp(self):
        super().setUp()
        use_fly_verification_boundary(self)
        guarded = mock.patch(
            "agentos.service.policy_mod.fast_path_enabled",
            return_value=False,
        )
        guarded.start()
        self.addCleanup(guarded.stop)
        root = self.root
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self.repo = root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = root / "state"

    def _bind_checkout(self, service):
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host,
            self.repo.as_posix(), self.project)

    def _use_verification_seam(self, service):
        # Contained verification attests the host python3 prefix for every
        # command and fails as environment_missing_tool where that prefix
        # holds unreadable bytecode; run the check through the seam instead.
        seam = mock.patch("agentos.runner.verify.VerificationRunner",
                          ExecutingVerificationRunner)
        seam.start()
        self.addCleanup(seam.stop)
        # The seam records no containment receipts to replay.
        service._verification_receipts_valid = lambda *args, **kwargs: True

    def _run_to_terminal(self, service, extra_mission=None):
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=mission_id)
        return wait_for_terminal(service, mission_id,
                                 {'WAITING', 'FAILED', 'DRAFT_READY', 'RECOVERY_REQUIRED'})


class DeliveryBindingTest(DeliveryBindingFixture):
    def test_head_change_after_review_blocks_delivery(self):
        """One reviewed candidate proves human consent, then head rejection."""
        gated = greeting_proposal()
        gated["mission"]["delivery"] = {"title": "Gated", "requires_human": True}
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [gated]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": PythonStubEngine(PYTHON_GOOD_SCRIPT)},
        )
        self._bind_checkout(service)
        self._use_verification_seam(service)
        view = self._run_to_terminal(service)
        self.assertEqual(view["state"], "WAITING", outcome_evidence(service, view))
        self.assertIn("delivery decision", view["blocked_reason"])
        decisions = [d for d in service.open_decisions() if "deliver" in (d["options"] or [])]
        self.assertEqual(len(decisions), 1)
        service.answer_decision(decision_id=decisions[0]["decision_id"], choice="deliver")
        final = service.show(view["mission_id"])
        self.assertIn(final["state"], ("WAITING", "DRAFT_READY"))
        self.assertIn("branch is ready locally", final["blocked_reason"] or "")
        # someone (or something) advances the worktree AFTER the review
        run = service.graph.require(view["run_id"])
        worktree = Path(run.payload["allocation"]["worktree_path"])
        (worktree / "src" / "sneaky.txt").write_text("unreviewed\n")
        subprocess.run(
            ["/usr/bin/git", "add", "-A"], cwd=worktree, check=True,
            env={"PATH": "/usr/bin:/bin"}, capture_output=True,
        )
        subprocess.run(
            ["/usr/bin/git", "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "sneak"], cwd=worktree, check=True,
            env={"PATH": "/usr/bin:/bin"}, capture_output=True,
        )
        after = service.retry_delivery(view["mission_id"])
        self.assertEqual(after["state"], "RECOVERY_REQUIRED")
        self.assertIn("head changed since review", after["blocked_reason"])


class HostCommitTest(DeliveryBindingFixture):
    """Sandboxed executors can't reach the shared git object store — the
    harness must commit their work host-side (the first real mission's bug)."""

    def test_uncommitted_work_is_host_committed(self):
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [greeting_proposal()]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": PythonStubEngine(NO_COMMIT_SCRIPT)},
        )
        self._bind_checkout(service)
        self._use_verification_seam(service)
        view = self._run_to_terminal(service)
        # reached delivery gate
        self.assertEqual(view["state"], "WAITING", outcome_evidence(service, view))
        self.assertTrue(view["evidence"]["passed"])
        kinds = [e["kind"] for e in view["events"]]
        self.assertIn("harness.committed", kinds)

    def test_retry_pipeline_recovers_failed_verification(self):
        remote = StubRemote(self.repo)
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [greeting_proposal()]),
                               "reviewer": StubOracle("reviewer",
                                                      [APPROVE_REVIEW, APPROVE_REVIEW])},
            engines={"stub": PythonStubEngine(WRONG_GREETING_SCRIPT)},
            remote_factory=lambda root: remote,
        )
        self._bind_checkout(service)
        self._use_verification_seam(service)
        view = self._run_to_terminal(service)
        self.assertEqual(view["state"], "FAILED", outcome_evidence(service, view))
        self.assertEqual(view["blocked_reason"], "command_failed",
                         outcome_evidence(service, view))
        # The native store never resumes a pipeline on a changed candidate:
        # the operator's fix, uncommitted or committed, is refused.
        run = service.graph.require(view["run_id"])
        worktree = Path(run.payload["allocation"]["worktree_path"])
        (worktree / "src" / "out.txt").write_text("hello\n")
        with self.assertRaises(StorageError) as refused:
            service.retry_pipeline(view["mission_id"])
        self.assertEqual(str(refused.exception),
                         "storage.pipeline_restart_candidate_changed")
        _git(worktree, "add", "src/out.txt")
        _git(worktree, "-c", "user.name=Operator",
             "-c", "user.email=operator@example.test",
             "commit", "-m", "Fix the greeting")
        with self.assertRaises(StorageError) as refused:
            service.retry_pipeline(view["mission_id"])
        self.assertEqual(str(refused.exception),
                         "storage.pipeline_restart_candidate_changed")
        # Nothing was merged or delivered.
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.retry_heads, [])
        after = service.show(view["mission_id"])
        self.assertNotIn(after["state"], ("DRAFT_READY", "MERGED"),
                         outcome_evidence(service, after))
        self.assertEqual(after["state"], "FAILED", outcome_evidence(service, after))


class HistoricalReviewGapObservationTest(unittest.TestCase):
    def test_observation_binds_pull_check_job_and_two_parent_git_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            subprocess.run(
                ["/usr/bin/git", "init", "-b", "main", repo],
                check=True, capture_output=True)
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.test")
            (repo / "base.txt").write_text("base\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")
            reviewed_base = _git(repo, "rev-parse", "HEAD")
            _git(repo, "switch", "-c", "candidate")
            (repo / "candidate.txt").write_text("reviewed\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "candidate")
            reviewed_head = _git(repo, "rev-parse", "HEAD")
            _git(repo, "switch", "main")
            (repo / "main.txt").write_text("sync\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "sync base")
            sync_base = _git(repo, "rev-parse", "HEAD")
            _git(repo, "switch", "candidate")
            _git(repo, "merge", "--no-edit", sync_base)
            observed_head = _git(repo, "rev-parse", "HEAD")

            remote = GitHubDraftRemote(repo)
            pull = {
                "number": 65,
                "html_url": "https://github.com/owner/repo/pull/65",
                "state": "closed", "merged": True,
                "head": {"sha": observed_head, "ref": "candidate",
                         "repo": {"full_name": "owner/repo"}},
                "base": {"sha": sync_base, "ref": "main",
                         "repo": {"full_name": "owner/repo"}},
                "merge_commit_sha": "e" * 40,
                "merged_at": "2026-07-20T02:29:28Z",
            }
            run = {
                "id": 101, "name": "canonical-test-gate",
                "path": ".github/workflows/ci.yml",
                "event": "pull_request", "status": "completed",
                "conclusion": "success", "head_sha": observed_head,
                "head_branch": "candidate",
                "repository": {"full_name": "owner/repo"},
                "head_repository": {"full_name": "owner/repo"},
                "check_suite_id": 303,
                "check_suite_url":
                    "https://api.github.com/repos/owner/repo/check-suites/303",
                "run_attempt": 1,
                "created_at": "2026-07-20T01:39:44Z",
                "updated_at": "2026-07-20T01:40:15Z",
                "html_url": "https://github.test/actions/runs/101",
                "pull_requests": [],
            }
            job = {
                "id": 202, "run_id": 101, "name": "test",
                "status": "completed", "conclusion": "success",
                "started_at": "2026-07-20T01:39:47Z",
                "completed_at": "2026-07-20T01:40:14Z",
                "html_url": "https://github.test/actions/jobs/202",
                "check_run_url":
                    "https://api.github.com/repos/owner/repo/check-runs/202",
            }
            check_run = {
                "id": 202, "name": "test", "status": "completed",
                "conclusion": "success", "head_sha": observed_head,
                "check_suite": {"id": 303},
                "app": {"slug": "github-actions"},
                "details_url":
                    "https://github.com/owner/repo/actions/runs/101/job/202",
                "external_id": "immutable-job-external-id",
                "pull_requests": [],
            }
            with mock.patch.object(
                    remote, "_gh_json",
                    side_effect=[pull, run, job, check_run]) as github:
                observed = remote.observe_historical_review_gap(
                    PullRequestRecord(
                        number=65,
                        url="https://github.com/owner/repo/pull/65",
                        repository="owner/repo", base_branch="main",
                        head_branch="candidate", head_commit=reviewed_head,
                        is_draft=True),
                    reviewed_base=reviewed_base,
                    reviewed_head=reviewed_head,
                    observed_head=observed_head,
                    actions_run_id=101, actions_job_id=202)

        self.assertEqual(
            observed["git"]["parents"], [reviewed_head, sync_base])
        self.assertTrue(observed["git"]["equivalent"])
        self.assertEqual(observed["actions_run"]["pull_numbers"], [])
        self.assertEqual(observed["actions_run"]["repository"], "owner/repo")
        self.assertEqual(observed["actions_job"]["run_id"], 101)
        self.assertEqual(observed["check_run"]["check_suite_id"], 303)
        self.assertEqual(github.call_count, 4)


class CompletionObservationRemote(StubRemote):
    def __init__(self, root, outcome):
        super().__init__(root)
        self.outcome = outcome
        self.observation_calls = 0
        self.resolve_calls = 0
        self.gate_calls = 0

    def observe_pull_request_completion(self, record):
        self.observation_calls += 1
        observed_head = (
            "e" * 40
            if self.outcome is PullRequestOutcome.AMBIGUOUS
            else record.head_commit
        )
        return PullRequestObservation(
            repository=record.repository, number=record.number,
            reviewed_head=record.head_commit, outcome=self.outcome,
            state=("MERGED" if self.outcome is PullRequestOutcome.MERGED
                   else "CLOSED"),
            head_commit=observed_head, closed_at="2026-08-13T12:00:00Z",
            merged_at=("2026-08-13T12:00:00Z"
                       if self.outcome is PullRequestOutcome.MERGED else None),
            mergeable="UNKNOWN", merge_state_status="UNKNOWN",
            merge_commit=("f" * 40
                          if self.outcome is PullRequestOutcome.MERGED else None),
        )

    def resolve_merge_inputs(self, record):
        self.resolve_calls += 1
        return {"base": "b" * 40, "candidate": record.head_commit}

    def prospective_merge_gate(self, record, *, base, candidate,
                               canonical_argv=None,
                               verification_commands=None, **_options):
        self.gate_calls += 1
        return {
            "command": "gate", "base": base, "candidate": candidate,
            "prospective": "c" * 40, "exit_code": 0, "output": "",
            "disposition": "green",
        }

    def merge_exact_head(self, record, *, expected_base=None):
        return super().merge_exact_head(record)

    # The native merge lane binds the catalog repository identity and merges
    # through the single-attempt exact-head call.
    def observe_repository_identity(self, record):
        return {"provider": "github", "provider_repository_id": "123",
                "repository": record.repository}

    def merge_exact_head_once(self, record, *, expected_base):
        return self.merge_exact_head(record, expected_base=expected_base)


class CompletionObservationBindingTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        use_fly_verification_boundary(self)
        root = self.root
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self.repo = root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        remotes = subprocess.run(
            ["/usr/bin/git", "remote"], cwd=self.repo, text=True,
            capture_output=True, check=True).stdout.split()
        _git(self.repo, "remote", "set-url" if "origin" in remotes else "add",
             "origin", "https://github.com/t/t.git")
        self.state_root = root / "state"

    def _draft_ready(self, remote):
        def factory(root):
            remote.repository_root = Path(root)
            return remote

        service = self.make_service(
            oracle_transports={
                "stub": StubOracle("stub", [proposal()]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine(GOOD_SCRIPT)},
            remote_factory=factory,
        )
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host,
            self.repo.as_posix(), self.project)
        # Delivery binds the PR to the project's catalog repository identity;
        # set it on this disposable project only.
        self.admin.execute(
            "UPDATE agentos.projects SET provider=%s,provider_repository_id=%s"
            " WHERE workspace_id=%s AND id=%s",
            ("github", "123", self.scope.workspace, self.project))
        service._verification_receipts_valid = lambda *args, **kwargs: True
        service.review_scorer = FakeGradeScorer()
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        with mock.patch(
                "agentos.runner.verify.VerificationRunner",
                InstantVerificationRunner):
            service.start_run(mission_id=view["mission_id"])
            return service, wait_for_terminal(service, view['mission_id'],
                {'DRAFT_READY', 'FAILED', 'WAITING', 'RECOVERY_REQUIRED'})

    def test_transport_classification_is_bound_to_repo_number_and_head(self):
        record = PullRequestRecord(
            number=41, url="https://github.com/owner/repo/pull/41",
            repository="owner/repo", base_branch="main",
            head_branch="candidate", head_commit="a" * 40, is_draft=True)
        remote = GitHubDraftRemote(self.repo)
        cases = (
            ({"state": "OPEN", "closedAt": None, "mergedAt": None,
              "headRefOid": "a" * 40}, PullRequestOutcome.OPEN),
            ({"state": "CLOSED", "closedAt": "closed", "mergedAt": None,
              "headRefOid": "a" * 40}, PullRequestOutcome.CLOSED_UNMERGED),
            ({"state": "CLOSED", "closedAt": "closed", "mergedAt": None,
              "headRefOid": "e" * 40}, PullRequestOutcome.AMBIGUOUS),
            ({"state": "MERGED", "closedAt": "closed", "mergedAt": "merged",
              "headRefOid": "a" * 40}, PullRequestOutcome.MERGED),
        )
        with mock.patch.object(
                remote, "_gh_json",
                side_effect=[value for value, _ in cases]) as github:
            outcomes = [
                remote.observe_pull_request_completion(record).outcome
                for _ in cases
            ]

        self.assertEqual(outcomes, [expected for _, expected in cases])
        self.assertEqual(github.call_count, 4)
        for call in github.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[2], "41")
            self.assertEqual(argv[3:5], ["--repo", "owner/repo"])
            self.assertIn("state,closedAt,mergedAt,headRefOid", argv[-1])

    def test_merged_observation_falls_through_public_exact_head_merge(self):
        remote = CompletionObservationRemote(
            self.repo, PullRequestOutcome.MERGED)
        service, view = self._draft_ready(remote)
        # The native store binds the observation to the delivered base branch.
        observe = remote.observe_pull_request_completion
        remote.observe_pull_request_completion = lambda record: replace(
            observe(record), base_branch=record.base_branch)

        result = service.merge_delivered(
            view["mission_id"], delegated_by="brian")

        # The observed MERGED result is recorded and settles the delivery: the
        # native path never resolves, gates or merges a PR GitHub merged.
        self.assertTrue(result["merged"])
        self.assertEqual(result["sha"], "f" * 40)
        self.assertEqual((remote.observation_calls, remote.resolve_calls,
                          remote.gate_calls, remote.merge_calls), (1, 0, 0, 0))
        self.assertEqual(service.show(view["mission_id"])["state"], "MERGED")

    def test_moved_head_observation_falls_through_exact_head_reconciliation(self):
        remote = CompletionObservationRemote(
            self.repo, PullRequestOutcome.AMBIGUOUS)
        service, view = self._draft_ready(remote)
        # Bind the base branch so only the moved head differs from the record.
        observe = remote.observe_pull_request_completion
        remote.observe_pull_request_completion = lambda record: replace(
            observe(record), base_branch=record.base_branch)

        # The native store refuses an observation whose head moved off the
        # bound head instead of reconciling it through an exact-head merge.
        with self.assertRaises(StorageError) as refused:
            service.merge_delivered(
                view["mission_id"], delegated_by="brian")

        self.assertEqual(str(refused.exception),
                         "storage.delivery_observation_binding_mismatch")
        self.assertEqual((remote.observation_calls, remote.resolve_calls,
                          remote.gate_calls, remote.merge_calls), (1, 0, 0, 0))


class MainAncestryObservationTest(unittest.TestCase):
    def setUp(self):
        self.remote = GitHubDraftRemote(Path("/unused-fixture"))
        self.record = mock.Mock(repository="fixture/repo")
        self.main, self.commit = "a" * 40, "d" * 40

    def test_compare_direction_and_all_known_statuses(self):
        for status, contained in (("identical", True), ("behind", True),
                                  ("ahead", False), ("diverged", False)):
            with self.subTest(status=status), mock.patch.object(
                    self.remote, "_gh_json", return_value={"status": status}) as api:
                self.assertIs(self.remote.observe_main_contains_commit(self.record, self.main, self.commit), contained)
                api.assert_called_once_with([
                    "api", f"repos/fixture/repo/compare/{self.main}...{self.commit}"])

    def test_unknown_or_malformed_comparison_raises(self):
        from agentos.runner.deliver import DeliveryError
        for value in (None, [], {}, {"status": "unknown"}, {"status": True}, {"status": []}):
            with self.subTest(value=value), mock.patch.object(self.remote, "_gh_json", return_value=value):
                with self.assertRaises(DeliveryError):
                    self.remote.observe_main_contains_commit(self.record, self.main, self.commit)
        with mock.patch.object(self.remote, "_gh", return_value="not json"):
            with self.assertRaises(DeliveryError) as failure:
                self.remote.observe_main_contains_commit(self.record, self.main, self.commit)
            self.assertEqual(failure.exception.code, "gh.output_invalid_json")

    def test_only_http_404_means_github_did_not_receive_commit(self):
        from agentos.runner.deliver import DeliveryError
        for diagnostic, contained in (("gh: Not Found (HTTP 404)", False),
                                      ("gh: Forbidden (HTTP 403)", None),
                                      ("gh: Server Error (HTTP 500)", None), ("exit 404", None)):
            error = DeliveryError("gh.command_failed", {"stderr": diagnostic})
            with self.subTest(diagnostic=diagnostic), mock.patch.object(self.remote, "_gh", side_effect=error):
                if contained is False:
                    self.assertIs(self.remote.observe_main_contains_commit(self.record, self.main, self.commit), False)
                else:
                    with self.assertRaises(DeliveryError) as failure:
                        self.remote.observe_main_contains_commit(self.record, self.main, self.commit)
                    self.assertIs(failure.exception, error)
        with mock.patch.object(self.remote, "_gh", side_effect=DeliveryError("gh.executable_missing")):
            with self.assertRaises(DeliveryError):
                self.remote.observe_main_contains_commit(self.record, self.main, self.commit)

    def test_invalid_references_refuse_before_api(self):
        from agentos.runner.deliver import DeliveryError
        for main, commit in (("main", self.commit), (self.main, "bad")):
            with self.subTest(main=main, commit=commit), mock.patch.object(self.remote, "_gh_json") as api:
                with self.assertRaises(DeliveryError):
                    self.remote.observe_main_contains_commit(self.record, main, commit)
                api.assert_not_called()


class RepositoryIdentityObservationTest(unittest.TestCase):
    def setUp(self):
        self.remote = GitHubDraftRemote(Path("/unused-fixture"))
        self.record = PullRequestRecord(number=12, url="https://github.com/fixture/repo/pull/12",
            repository="fixture/repo", base_branch="main", head_branch="fixture/change",
            head_commit="b" * 40, is_draft=True)

    def test_stable_id_uses_read_only_api_after_all_origin_targets_match(self):
        with (mock.patch.object(self.remote, "_git", side_effect=[
                  "https://github.com/fixture/repo.git\n", "git@github.com:fixture/repo.git\n"]) as git,
              mock.patch.object(self.remote, "_gh_json", return_value={"id": 123, "full_name": "fixture/repo"}) as api):
            self.assertEqual(self.remote.observe_repository_identity(self.record),
                {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"})
            self.assertEqual(git.call_args_list, [mock.call("remote", "get-url", "--all", "origin"),
                                                mock.call("remote", "get-url", "--all", "--push", "origin")])
            api.assert_called_once_with(["api", "repos/fixture/repo"])

    def test_foreign_or_additional_push_target_refuses_before_api(self):
        from agentos.runner.deliver import DeliveryError
        origin = "https://github.com/fixture/repo.git\n"
        for urls in (["", origin], ["https://github.com/foreign/repo.git\n", origin],
                     [origin, origin + "git@github.com:foreign/repo.git\n"],
                     [origin, "https://token@github.com/fixture/repo.git\n"], [origin, ""]):
            with (self.subTest(urls=urls), mock.patch.object(self.remote, "_git", side_effect=urls),
                  mock.patch.object(self.remote, "_gh_json") as api):
                with self.assertRaises(DeliveryError) as failure:
                    self.remote.observe_repository_identity(self.record)
                self.assertEqual(failure.exception.code, "github.origin_mismatch")
                self.assertIsNone(failure.exception.detail)
                api.assert_not_called()

    def test_invalid_identity_or_pr_binding_never_becomes_a_stable_id(self):
        from dataclasses import replace
        from agentos.runner.deliver import DeliveryError
        for value in (None, [], {}, {"id": True, "full_name": "fixture/repo"},
                      {"id": 0, "full_name": "fixture/repo"}, {"id": "123", "full_name": "fixture/repo"},
                      {"id": 123, "full_name": "fixture/renamed"}):
            with (self.subTest(value=value), mock.patch.object(self.remote, "_git", return_value="https://github.com/fixture/repo.git\n"),
                  mock.patch.object(self.remote, "_gh_json", return_value=value)):
                with self.assertRaises(DeliveryError):
                    self.remote.observe_repository_identity(self.record)
        for record in (replace(self.record, repository="../repo"), replace(self.record, number=False),
                       replace(self.record, url="https://github.com/foreign/repo/pull/12")):
            with self.subTest(record=record), mock.patch.object(self.remote, "_git") as git:
                with self.assertRaises(DeliveryError):
                    self.remote.observe_repository_identity(record)
                git.assert_not_called()

    def test_only_failures_before_push_have_definite_refusal_type(self):
        from agentos.runner.deliver import DeliveryError, DeliveryPreflightRefused
        inputs = {"base": "a" * 40, "candidate": self.record.head_commit}
        with (mock.patch.object(self.remote, "resolve_merge_inputs", return_value={**inputs, "base": "e" * 40}),
              mock.patch.object(self.remote, "_git") as git):
            with self.assertRaises(DeliveryPreflightRefused) as refused:
                self.remote.push_gated_main(self.record, "c" * 40, expected_base="a" * 40)
            self.assertEqual(refused.exception.expected_base, "a" * 40)
            self.assertEqual(refused.exception.prospective, "c" * 40)
            self.assertEqual(refused.exception.record, self.record)
            git.assert_not_called()
        for stage in ("push", "confirmation"):
            with (self.subTest(stage=stage), mock.patch.object(self.remote, "resolve_merge_inputs", return_value=inputs),
                  mock.patch.object(self.remote, "_git", side_effect=["c" * 40,
                      DeliveryError("git.command_failed", "stale info") if stage == "push" else ""]),
                  mock.patch.object(self.remote, "_remote_ref", side_effect=DeliveryError("git.command_failed", "unknown response"))):
                with self.assertRaises(DeliveryError) as uncertain:
                    self.remote.push_gated_main(self.record, "c" * 40, expected_base="a" * 40)
                self.assertNotIsInstance(uncertain.exception, DeliveryPreflightRefused)


if __name__ == "__main__":
    unittest.main()


class GitHubCredentialEnvironmentTest(unittest.TestCase):
    def test_gh_login_variables_pass_through_and_nothing_else_does(self):
        from agentos.runner.github_git import github_credential_environment
        base = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t", "GH_CONFIG_DIR": "/data/gh",
                                            "AGENTOS_FLY_API_TOKEN": "f", "GH_CONFIG_DIR_EXTRA": "x"}):
            environment = github_credential_environment(base)
        self.assertEqual(environment["GH_TOKEN"], "t")
        self.assertEqual(environment["GH_CONFIG_DIR"], "/data/gh")
        xdg = {"XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"}
        self.assertEqual(set(environment) - set(base), {"HOME", "GH_TOKEN", "GH_CONFIG_DIR"} | xdg)
        with mock.patch.dict("os.environ", {"GH_TOKEN": "", "GH_CONFIG_DIR": ""}):
            self.assertEqual(set(github_credential_environment(base)) - set(base), {"HOME"} | xdg)

    def test_gh_directories_are_absolute_under_the_private_home(self):
        from agentos.runner.github_git import github_credential_environment
        base = {"PATH": "/usr/bin:/bin", "XDG_STATE_HOME": ".local/state", "XDG_CONFIG_HOME": ""}
        with mock.patch.dict("os.environ", {"HOME": "/private/home"}):
            environment = github_credential_environment(base)
            self.assertEqual(environment["HOME"], "/private/home")
            self.assertEqual(environment["XDG_STATE_HOME"], "/private/home/.local/state")
            self.assertEqual(environment["XDG_CONFIG_HOME"], "/private/home/.config")
            self.assertEqual(environment["XDG_CACHE_HOME"], "/private/home/.cache")
            supplied = {"XDG_STATE_HOME": "/s", "XDG_CONFIG_HOME": "/c", "XDG_CACHE_HOME": "/k"}
            preserved = github_credential_environment({**base, **supplied})
        for name, value in supplied.items():
            self.assertEqual(preserved[name], value)

    def test_unusable_home_falls_back_to_gh_config_parent_or_refuses(self):
        from agentos.runner.github_git import GitHubEnvironmentError, github_credential_environment
        base = {"PATH": "/usr/bin:/bin"}
        for home in ("", "relative/home"):
            with self.subTest(home=home), mock.patch.dict("os.environ", {"HOME": home, "GH_CONFIG_DIR": "/private/gh"}):
                environment = github_credential_environment(base)
                self.assertEqual(environment["HOME"], "/private")
                self.assertEqual(environment["XDG_STATE_HOME"], "/private/.local/state")
                self.assertEqual(environment["GH_CONFIG_DIR"], "/private/gh")
        with mock.patch.dict("os.environ", {"HOME": ""}):
            os.environ.pop("GH_CONFIG_DIR", None)
            with self.assertRaises(GitHubEnvironmentError) as refused:
                github_credential_environment(base)
        self.assertIsInstance(refused.exception, RuntimeError)
        self.assertEqual(refused.exception.code, "gh.home_unresolvable")
        self.assertEqual(str(refused.exception), "gh.home_unresolvable")

    def test_gh_state_lands_in_private_home_not_the_checkout(self):
        from agentos.runner.github_git import github_credential_environment
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, bin_dir, repo = root / "home", root / "bin", root / "repo"
            for directory in (home, bin_dir, repo):
                directory.mkdir()
            gh = bin_dir / "gh"
            gh.write_text('#!/bin/sh\n'
                          'state="${XDG_STATE_HOME:-$HOME/.local/state}/gh"\n'
                          'mkdir -p "$state" && printf device > "$state/device-id"\n')
            gh.chmod(0o755)
            git_env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": "/dev/null"}
            subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
            # A relative inherited state directory would otherwise resolve
            # against the checkout gh runs in.
            base = {**git_env, "PATH": f"{bin_dir}:/usr/bin:/bin", "XDG_STATE_HOME": ".local/state"}
            with mock.patch.dict("os.environ", {"HOME": str(home)}):
                environment = github_credential_environment(base)
            subprocess.run(["gh", "auth", "status"], cwd=repo, env=environment, check=True)
            status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"],
                                    cwd=repo, env=git_env, check=True, capture_output=True, text=True)
            self.assertEqual(status.stdout, "")
            self.assertEqual((home / ".local" / "state" / "gh" / "device-id").read_text(), "device")
