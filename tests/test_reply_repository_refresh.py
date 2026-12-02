"""MissionService.reply() must not plan against a stale local HEAD.

Regression coverage for the stall where a registered canonical checkout fell
behind origin/main because a merge or push landed without going through the
harness's own merge flow (an operator `git push` straight to the bare
origin). reply() now fast-forwards the registered checkout via
RepositoryRegistry.observe_submission_base before the Oracle turn observes
repository state -- the same contract already applied at idea and spec
submission."""

import unittest
from pathlib import Path

from agentos.oracle.planner import Planner
from agentos.repositories import RepositoryRegistry
from agentos.service import MissionService
from tests.factories import NativeGraphCase, ScriptedOracleTransport as ScriptedTransport
from tests.native_case import refuse_sqlite_graph
from tests.support import git


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def _proposal(goal: str) -> dict:
    return {"kind": "proposal", "text": f"Ready: {goal}.", "mission": {
        "goal": goal,
        "outcome": "The widget change is planned against the current base",
        "why": "test",
        "included_scope": ["update the widget"],
        "excluded_scope": ["unrelated files"],
        "writable_paths": ["src"],
        "verification_commands": [["/usr/bin/true"]],
        "network": False,
        "limits": {"timeout_seconds": 120, "max_files": 4,
                   "max_diff_lines": 200},
        "delivery": {"title": goal},
        "success_criteria": ["ok"],
        "risks": [],
    }}


class StubEngine:
    """Never launched by these tests; only satisfies engine-mix validation."""

    engine_id = "stub"

    def resolve_executable(self):
        return Path("/bin/sh")

    def build_argv(self, *, worktree, model=None, network=False,
                   prompt_path=None):
        return ["/bin/sh", "-c", "true"]

    def environment(self):
        return {"PATH": "/usr/bin:/bin"}


class ReplyRepositoryRefreshTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        # macOS temporary directories sit behind the /var link; repositories
        # are recorded by resolved path.
        self.root = self.root.resolve()
        self.state_root = self.root / "state"

    def _bare_origin_with_checkout(self, name: str) -> tuple[Path, Path]:
        """A bare origin plus its OWN registered canonical checkout clone.

        The checkout is the harness's canonical clone; it is never the one
        used to push new commits, mirroring an operator merge landing on
        origin through a route the checkout never observes on its own."""
        origin = self.root / f"{name}-origin.git"
        publisher = self.root / f"{name}-publisher"
        checkout = self.root / f"{name}-checkout"
        git(self.root, "init", "--bare", "-q", str(origin))
        publisher.mkdir()
        git(publisher, "init", "-q", "-b", "main")
        git(publisher, "remote", "add", "origin", str(origin))
        (publisher / "tracked.txt").write_text("first\n")
        git(publisher, "add", "tracked.txt")
        git(publisher, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "first")
        git(publisher, "push", "-q", "origin", "HEAD:refs/heads/main")
        git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.root, "clone", "-q", str(origin), str(checkout))
        return origin, checkout

    def _push_from_third_clone(self, origin: Path, message: str) -> str:
        """A push that never touches the canonical checkout on disk."""
        third = self.root / f"third-{message.replace(' ', '-')}"
        git(self.root, "clone", "-q", str(origin), str(third))
        (third / "tracked.txt").write_text(f"{message}\n")
        git(third, "add", "tracked.txt")
        git(third, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", message)
        git(third, "push", "-q", "origin", "HEAD:refs/heads/main")
        return git(third, "rev-parse", "HEAD")

    def _register(self, slug: str, root: Path) -> None:
        RepositoryRegistry(self.state_root)._save({
            slug: {"slug": slug, "root": str(root), "source": "github",
                   "status": "linked"},
        })

    def _service(self, oracle_turns: list[dict] | None = None, *, transport=None) -> MissionService:
        return self.make_service(
            oracle_transports={"stub": transport or ScriptedTransport(oracle_turns)},
            engines={"stub": StubEngine()},
        )

    def test_reply_fast_forwards_registered_checkout_after_external_push(self):
        origin, checkout = self._bare_origin_with_checkout("registered")
        self._register("acme/registered", checkout)
        pre_push_head = git(checkout, "rev-parse", "HEAD")
        service = self._service(
            [_proposal("first pass"), _proposal("second pass")])
        started = service.new_idea(
            idea_text="plan the widget", repo_root=str(checkout),
            engine="stub")
        self.assertEqual(
            started["mission"]["repository"]["base_commit"], pre_push_head)

        new_head = self._push_from_third_clone(origin, "external merge")
        self.assertNotEqual(pre_push_head, new_head)

        replied = service.reply(
            conversation_id=started["conversation_id"],
            message="continue planning against latest main")

        self.assertEqual(
            replied["mission"]["repository"]["base_commit"], new_head)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), new_head)

    def test_reply_leaves_unregistered_checkout_on_its_own_local_head(self):
        origin, checkout = self._bare_origin_with_checkout("unregistered")
        pre_push_head = git(checkout, "rev-parse", "HEAD")
        service = self._service(
            [_proposal("first pass"), _proposal("second pass")])
        started = service.new_idea(
            idea_text="plan the widget", repo_root=str(checkout),
            engine="stub")

        new_head = self._push_from_third_clone(origin, "external merge")
        self.assertNotEqual(pre_push_head, new_head)

        replied = service.reply(
            conversation_id=started["conversation_id"],
            message="continue planning against latest main")

        self.assertEqual(
            replied["mission"]["repository"]["base_commit"], pre_push_head)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), pre_push_head)

    def test_reply_with_pinned_planning_snapshot_keeps_its_own_refresh_path(
            self):
        origin, checkout = self._bare_origin_with_checkout("pinned")
        self._register("acme/pinned", checkout)
        pinned_commit = git(checkout, "rev-parse", "HEAD")
        snapshot_root = self.root / "pinned-snapshot"
        git(checkout, "worktree", "add", "--quiet", "--detach",
            str(snapshot_root), pinned_commit)
        supplied = {
            "version": 1, "planning_job_id": "job-0001",
            "canonical_root": str(checkout.resolve()), "slug": None,
            "remote": str(origin), "branch": "main", "commit": pinned_commit,
            "snapshot_root": str(snapshot_root.resolve()),
        }
        service = self._service(
            [_proposal("first pass"), _proposal("revised pass")])
        planner = Planner(
            service.graph, service.transports, execution_engines={"stub"})
        started = planner.start(
            idea_text="plan the pinned widget", repo_root=str(checkout),
            engine="stub", planning_snapshot=supplied)
        service._absorb_planner_view(started)

        new_head = self._push_from_third_clone(origin, "external merge")
        self.assertNotEqual(pinned_commit, new_head)

        replied = service.reply(
            conversation_id=started["conversation_id"],
            message="revise against latest main")

        # The pinned conversation's existing #662 snapshot-refresh path
        # observed the new head in a fresh worktree...
        self.assertEqual(
            replied["mission"]["repository"]["base_commit"], new_head)
        # ...while the registered-checkout refresh added by this change
        # never ran for it: the canonical checkout's own HEAD is untouched.
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), pinned_commit)


if __name__ == "__main__":
    unittest.main()


class ReplyRecoveryContextTest(ReplyRepositoryRefreshTest):
    """A binding-review-blocked FAILED mission with surviving verification
    evidence anchors the corrective replan: the reply prompt carries the
    candidate commit, the review findings, and the minimal-delta directive
    (regenerating from scratch made each review round surface new defects
    in new places — the 2026-08-23 eight-round scorer saga)."""

    def _fail_mission_with_candidate(self, service, conversation_id,
                                     head_commit):
        mission_id = "mission-blocked-1"
        self.workflow.create(self.graph.scope, self.graph.project, mission_id=mission_id,
                             goal="plan the widget", key=mission_id,
                             conversation_id=conversation_id)
        run = self.graph.put_node("Run", {"engine": "stub"},
                                  {"creator": "test"})
        self.graph.put_edge(mission_id, run.id, "executed_as")
        evidence = self.graph.put_node(
            "Evidence", {"passed": True, "head_commit": head_commit},
            {"creator": "test"})
        self.graph.put_edge(run.id, evidence.id, "produced")
        # The binding review blocked the run: FAILED with the overseer's
        # findings as the blocked reason, bound to the run.
        self.advance(mission_id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                     ("FAILED", "overseer_blocked",
                      "overseer blocked: the scorer accepts NaN means"),
                     run_id=run.id)

    def test_reply_after_review_block_carries_the_retained_candidate(self):
        _, checkout = self._bare_origin_with_checkout("recovery")
        transport = ScriptedTransport(
            [_proposal("first pass"), _proposal("corrective pass")])
        service = self._service(transport=transport)
        started = service.new_idea(
            idea_text="plan the widget", repo_root=str(checkout),
            engine="stub")
        candidate = "c" * 40
        self._fail_mission_with_candidate(
            service, started["conversation_id"], candidate)

        service.reply(
            conversation_id=started["conversation_id"],
            message="fix the review findings")

        prompt = transport.prompts[-1]
        self.assertIn("Corrective-replan context", prompt)
        self.assertIn(candidate, prompt)
        self.assertIn("MINIMAL-DELTA", prompt)
        self.assertIn("the scorer accepts NaN means", prompt)

    def test_reply_without_review_block_carries_no_recovery_context(self):
        _, checkout = self._bare_origin_with_checkout("plain")
        transport = ScriptedTransport(
            [_proposal("first pass"), _proposal("second pass")])
        service = self._service(transport=transport)
        started = service.new_idea(
            idea_text="plan the widget", repo_root=str(checkout),
            engine="stub")

        service.reply(
            conversation_id=started["conversation_id"],
            message="continue planning")

        self.assertNotIn("Corrective-replan context", transport.prompts[-1])
