"""Real mission lifecycle with delivery to a disposable bare Git repository."""
import json
from pathlib import Path
import subprocess

from agentos.runner.deliver import GitHubDraftRemote, PullRequestRecord
from tests import test_service_loop as fixture

_git = fixture._git


class LocalDelivery(GitHubDraftRemote):
    """Only the GitHub transport is replaced; composition and proof are real."""
    def __init__(self, root, origin):
        super().__init__(root)
        self.origin = origin

    def _git(self, *args):
        if args[0] in {"fetch", "push", "ls-remote"}:
            args = tuple(str(self.origin) if arg == "origin" else arg for arg in args)
        return super()._git(*args)

    def create_or_recover(self, plan):
        self._git("push", "origin", f"{plan.head_commit}:refs/heads/{plan.head_branch}")
        return PullRequestRecord(7, "https://example.test/pr/7", plan.repository,
                                 plan.base_branch, plan.head_branch, plan.head_commit, True)

    def _gh(self, args):
        if args[:2] == ["pr", "view"]:
            return json.dumps(self._pull_request())
        return ""

    def _pull_request(self):
        """The one PR as GitHub would report it, read from the bare origin:
        open on its pushed head until main holds that head."""
        def ref(name):
            completed = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "-q", name],
                                       capture_output=True, text=True)
            return completed.stdout.strip() or None
        branches = subprocess.run(
            ["git", "-C", str(self.origin), "for-each-ref", "--format=%(refname:short)", "refs/heads"],
            check=True, capture_output=True, text=True).stdout.split()
        [branch] = [name for name in branches if name != "main"]
        head = ref(f"refs/heads/{branch}")
        merged = ref("refs/heads/main") == head
        return {"state": "MERGED" if merged else "OPEN", "headRefOid": head, "baseRefName": "main",
                "closedAt": "2026-11-20T00:00:00Z" if merged else None,
                "mergedAt": "2026-11-20T00:00:00Z" if merged else None,
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "mergeCommit": {"oid": head} if merged else None}

    def observe_repository_identity(self, record):
        # The project catalog binding set in ReleaseMissionTest.setUp.
        return {"provider": "github", "provider_repository_id": "123",
                "repository": record.repository}

    def merge_exact_head(self, record, *, expected_base=None, **_options):
        assert self.resolve_merge_inputs(record) == {
            "base": expected_base, "candidate": record.head_commit}
        self._git("push", "origin", f"{record.head_commit}:refs/heads/{record.base_branch}",
                  f"--force-with-lease=refs/heads/{record.base_branch}:{expected_base}")
        return {"merged": True, "reason": "ok", "sha": record.head_commit}


class ReleaseMissionTest(fixture.ServiceLoopFixture):
    _service = fixture.ServiceLoopTest._service
    _wait_state = fixture.ServiceLoopTest._wait_state
    # The borrowed wait names the last verification in its failure message
    # (9909bb39); without this the message itself raised AttributeError on
    # the core's deploy gate and hid the real cause (2026-10-27).
    _last_verification = fixture.ServiceLoopTest._last_verification

    def setUp(self):
        super().setUp()
        # Delivery binds the PR to the project's catalog repository identity;
        # set it on this disposable project only.
        self.admin.execute(
            "UPDATE agentos.projects SET provider=%s,provider_repository_id=%s"
            " WHERE workspace_id=%s AND id=%s",
            ("github", "123", self.scope.workspace, self.project))

    def test_mission_delivers_verified_result_and_reclaims_worktree(self):
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        _git(self.repo, "remote", "add", "origin", "https://github.com/t/t.git")
        _git(self.repo, "push", str(origin), "HEAD:main")
        service = self._service([fixture.proposal(verify=[
            ["/usr/bin/grep", "-q", "hello", "src/out.txt"]])], [fixture.APPROVE_REVIEW])
        service.remote_factory = lambda root: LocalDelivery(root, origin)
        service.merge_grants.set(active=True, scope="t", granted_by="fixture-owner", repos=["t/t"])
        view = service.new_idea(idea_text="add greeting", repo_root=str(self.repo), engine="stub")
        view = service.approve(mission_id=view["mission_id"], digest=view["mission_digest"],
                               base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=view["mission_id"])
        final = self._wait_state(service, view["mission_id"],
                                 {"MERGED", "WAITING", "FAILED", "DRAFT_READY"})
        # The verification's argv and exit code ride along: on 2026-11-08 the
        # core's release gate showed only "command_failed" for this assert.
        self.assertEqual(final["state"], "MERGED",
                         f"{final.get('blocked_reason')}{self._last_verification()}")
        self.assertTrue(final["evidence"]["passed"])
        self.assertTrue(final["review"]["approve"])
        self.assertEqual(_git(origin, "show", "main:src/out.txt"), "hello")
        events = [node for node in self.graph.nodes_of_type("Event", limit=500)
                  if node.payload.get("mission") == view["mission_id"]
                  and node.payload.get("trigger") == "merge_finalized"]
        self.assertEqual(len(events), 1)
        runs = self.graph.nodes_of_type("Run", limit=10)
        self.assertFalse(Path(runs[-1].payload["allocation"]["worktree_path"]).exists())
        self.assertFalse(service._finalize_merged(view["mission_id"]))
