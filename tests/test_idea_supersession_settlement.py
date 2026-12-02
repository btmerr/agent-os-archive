"""A cancel that names its successor settles the origin Idea by that successor."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.intent_trace import resolve_origin_idea
from agentos.runner.deliver import GitHubDraftRemote, PullRequestRecord
from tests import test_auto_merge as delivery
from tests.factories import NativeGraphCase, make_service
from tests.native_case import refuse_sqlite_graph
from tests.test_backlog import claim_terminal_idea

PR_URL = "https://github.com/acme/widgets/pull/42"
COMMIT = "Ab" * 20
DEFAULT_HEAD = "c" * 40


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DefaultBranchReadRemote(delivery.ScriptedReadRemote):
    """Script default-branch reads independently of PR completion reads."""

    def __init__(self, root):
        super().__init__(root)
        self.commit_script = []
        self.commit_calls = []

    def observe_default_branch_commit(self, record, commit):
        self.commit_calls.append((record, commit))
        step = self.commit_script.pop(0)
        if isinstance(step, Exception):
            raise step
        return {"commit": commit, "default_branch": record.base_branch,
                "head": DEFAULT_HEAD, **step}


class DefaultBranchCommitObservationTest(unittest.TestCase):
    def test_github_compare_statuses_classify_containment(self):
        record = PullRequestRecord(number=42, url=PR_URL, repository="acme/widgets",
                                   base_branch="trunk", head_branch="build",
                                   head_commit="d" * 40, is_draft=True)
        remote = GitHubDraftRemote(Path(tempfile.gettempdir()))
        for status in ("ahead", "identical", "behind", "diverged", "unknown"):
            with self.subTest(status=status), patch.object(
                    GitHubDraftRemote, "_gh_json", side_effect=[
                        {"commit": {"sha": DEFAULT_HEAD}}, {"status": status}]) as gh:
                self.assertEqual(remote.observe_default_branch_commit(record, COMMIT), {
                    "commit": COMMIT, "default_branch": "trunk", "head": DEFAULT_HEAD,
                    "ancestor": status in {"ahead", "identical"}})
                self.assertEqual(gh.call_args_list, [
                    unittest.mock.call(["api", "repos/acme/widgets/branches/trunk"]),
                    unittest.mock.call([
                        "api", f"repos/acme/widgets/compare/{COMMIT}...{DEFAULT_HEAD}"])])


class IdeaSupersessionSettlementTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission_rows = {}
        self.queue = self.make_idea_queue(mission_row=self.mission_rows.get,
                                          recovery_check=lambda identity: True)

    def _cancel(self, superseded_by=None, text="do the thing"):
        """A planning Idea whose Mission was cancelled, recording ``superseded_by``."""
        original, mission = claim_terminal_idea(self.graph, self.queue, text, "/repo")
        self.mission_rows[mission.id] = {
            "state": "CANCELLED", "blocked_reason": "cancelled", "run_id": None}
        detail = ({"superseded_by": superseded_by, "close_out": "referenced_supersession",
                   "respin_cause": "owner_pivot"} if superseded_by else {})
        event = self.graph.put_node("Event", {
            "kind": "workflow.transition", "prior_state": "RUNNING",
            "state": "CANCELLED", "trigger": "cancel", "detail": detail,
        }, {"creator": "agentos"})
        self.graph.put_edge(mission.id, event.id, "produced")
        return original, mission

    def _successor(self, state):
        successor = self.graph.put_node("Mission", {"goal": "successor"}, {"creator": "test"})
        self.mission_rows[successor.id] = {"state": state}
        return successor

    def _settle(self, mission):
        return self.queue.settle_terminal_mission(
            mission.id, expected_state="CANCELLED", blocked_reason="cancelled")

    def _head(self, original):
        head, _ = self.queue.resolve_lifecycle(original["id"])
        return head

    def _assert_superseded(self, original, mission, reference, result):
        head = self._head(original)
        self.assertEqual(result["settled"], "retired")
        self.assertEqual(result["superseded_by"], reference)
        self.assertEqual(head.payload["status"], "retired")
        self.assertEqual(head.payload["retirement_reason"], "superseded")
        self.assertIn(f"mission {mission.id} cancelled", head.payload["retirement_evidence"])
        self.assertIn(f"superseded by {reference}", head.payload["retirement_evidence"])
        self.assertNotIn("settlement_source_mission", head.payload)
        self.assertEqual(self.queue.raw_queued(), [])

    def _assert_requeued(self, original, mission, result):
        head = self._head(original)
        self.assertEqual(result["settled"], "queued")
        self.assertEqual(head.payload["status"], "queued")
        self.assertEqual(head.payload["settlement_source_mission"], mission.id)

    def _assert_unqueued(self, original, result):
        self.assertIsNone(result)
        self.assertEqual(self._head(original).payload["status"], "planning")
        self.assertEqual(self.queue.raw_queued(), [])

    def test_merged_successor_mission_retires_origin_idea(self):
        # The cancel records the Mission supersedes edge only after the
        # terminal transition settled; startup reconcile sees it present.
        for linked in (False, True):
            with self.subTest(linked=linked):
                successor = self._successor("MERGED")
                original, mission = self._cancel(successor.id, text=f"merged {linked}")
                if linked:
                    self.graph.put_edge(successor.id, mission.id, "supersedes")
                self._assert_superseded(original, mission, successor.id, self._settle(mission))

    def test_merged_pull_request_url_retires_origin_idea(self):
        self.graph.put_node("Receipt", {
            "effect": "merge", "run": "run-elsewhere", "url": PR_URL, "sha": "0" * 40,
        }, {"creator": "agentos"})
        original, mission = self._cancel(PR_URL)
        self._assert_superseded(original, mission, PR_URL, self._settle(mission))

    def test_live_successor_mission_leaves_idea_unqueued(self):
        for state, linked in (("RUNNING", False), ("APPROVED", True)):
            with self.subTest(state=state, linked=linked):
                successor = self._successor(state)
                original, mission = self._cancel(successor.id, text=f"live {state}")
                if linked:
                    self.graph.put_edge(successor.id, mission.id, "supersedes")
                self._assert_unqueued(original, self._settle(mission))

    def test_live_agentos_pull_request_leaves_idea_unqueued(self):
        owner = self._successor("DRAFT_READY")
        self.graph.put_node("PullRequest", {"number": 42, "url": PR_URL},
                            {"creator": "agentos", "mission": owner.id})
        original, mission = self._cancel(PR_URL)
        self._assert_unqueued(original, self._settle(mission))

    def test_live_successor_settles_once_it_merges(self):
        successor = self._successor("RUNNING")
        original, mission = self._cancel(successor.id)
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self._assert_unqueued(original, self._settle(mission))
        self.mission_rows[successor.id]["state"] = "MERGED"
        self._assert_superseded(original, mission, successor.id, self._settle(mission))

    def test_cancel_without_reference_requeues(self):
        original, mission = self._cancel()
        self._assert_requeued(original, mission, self._settle(mission))

    def test_failed_or_cancelled_successor_requeues(self):
        for state in ("FAILED", "CANCELLED"):
            with self.subTest(state=state):
                successor = self._successor(state)
                original, mission = self._cancel(successor.id, text=f"ended {state}")
                self._assert_requeued(original, mission, self._settle(mission))

    def test_failed_or_unknown_reference_requeues(self):
        failed = self._successor("FAILED")
        self.graph.put_node("PullRequest", {"number": 7, "url": PR_URL},
                            {"creator": "agentos", "mission": failed.id})
        for reference in (PR_URL, "https://github.com/acme/widgets/pull/99", "01MISSINGMISSION"):
            with self.subTest(reference=reference):
                original, mission = self._cancel(reference, text=f"pr {reference}")
                self._assert_requeued(original, mission, self._settle(mission))


class DeliveredCancelSettlementTest(NativeGraphCase):
    """A cancel naming no successor settles a delivered Build only on a
    fresh closed-unmerged read of its PR; otherwise it still needs one."""

    def setUp(self):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence
        from tests.test_submit_spec import _git
        super().setUp()
        self.repo = (self.root / "repo").resolve()
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("Disposable delivery fixture\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "Fixture")
        _git(self.repo, "remote", "add", "origin", "https://github.com/t/t.git")
        self.base = _git(self.repo, "rev-parse", "HEAD").strip()
        self.remotes = []
        host = self.identities.host(self.scope.workspace, "delivered cancel fixture")
        persistence = PostgresServicePersistence(self.graph, blobs=BlobStore(self.root / "blobs"),
                                                 host=host, notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        self.service = make_service(self.graph, self.root / "state", persistence=persistence,
                                    remote_factory=lambda root: self.remotes[-1])
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        # Native delivery binds the catalog's provider identity of the project.
        self.admin.execute("UPDATE agentos.projects SET provider=%s,provider_repository_id=%s "
                           "WHERE workspace_id=%s AND id=%s", ("github", "123", self.scope.workspace, self.project))
        self.builds = 0

    def _delivered(self, *, work_bound=False):
        """One reviewed Build delivered as a draft pull request, through the workflow store."""
        from agentos.runner.deliver import PullRequestRecord
        from agentos.ids import utc_now
        self.builds += 1
        label = f"delivered-{self.builds}"
        remote = DefaultBranchReadRemote(self.repo)
        self.remotes.append(remote)
        payload = {"goal": "x", "engine": "stub", "writable_paths": ["x.py"],
                   "repository": {"root": str(self.repo), "base_commit": self.base, "slug": "t/t"}}
        if work_bound:
            # The planning Conversation that proposed this Build from a queued Idea.
            idea = self.graph.put_node("Idea", {"text": "x", "repository_root": str(self.repo),
                                                "status": "queued"}, {"creator": "test"})
            head = self.graph.put_node("Idea", {**idea.payload, "status": "planning"}, {"creator": "agentos"})
            self.graph.put_edge(head.id, idea.id, "supersedes")
            payload["work_binding"] = {"work_id": idea.id}
        mission = self.mission(label, goal="x", payload=payload)
        if work_bound:
            conversation = self.graph.put_node("Conversation", {"status": "done"}, {"creator": "test"})
            self.graph.put_edge(conversation.id, idea.id, "derived_from")
            self.graph.put_edge(conversation.id, mission.id, "proposes")
        run_id = label + "-run"
        allocation = {"run_id": run_id, "repository_root": str(self.repo), "base_commit": self.base,
                      "branch_name": "agentos/" + label, "worktree_path": str(self.repo), "created_at": utc_now()}
        run = self.graph.put_node("Run", {"engine": "stub", "allocation": allocation},
                                  {"creator": "test", "mission": mission.id}, node_id=run_id)
        self.graph.put_edge(mission.id, run.id, "executed_as")
        record = PullRequestRecord(number=7, url=remote.pr_url, repository="t/t", base_branch="main",
                                   head_branch="agentos/" + label, head_commit="b" * 40, is_draft=True)
        pr = self.graph.put_node("PullRequest", {key: getattr(record, key) for key in
            ("number", "url", "repository", "head_branch", "head_commit")}, {"creator": "test"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        review = self.graph.put_node("Review", {"approve": True, "head_commit": record.head_commit,
                                                "reviewer_engine": "reviewer"}, {"creator": "test"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"), run_id=run.id)
        view = self.service.show(mission.id)
        self.assertEqual(view["state"], "DRAFT_READY")
        return remote, self.service, view

    def _closure_details(self, mission_id, state):
        return [node.payload["detail"] for _, node in self.graph.neighbors(
            mission_id, edge_type="produced", direction="out")
            if node.type == "Event" and node.payload.get("state") == state]

    def _origin_idea(self, service, view):
        origin = resolve_origin_idea(self.graph, self.graph.require(view["mission_id"]))
        self.assertIsNotNone(origin)
        return {"id": origin.id}

    def test_landed_commit_uses_merge_close_out_and_retires_origin_idea(self):
        normal_remote, normal_service, normal_view = self._delivered(work_bound=True)
        normal_origin = self._origin_idea(normal_service, normal_view)
        normal_remote.script = [{"state": "MERGED", "merge_commit": "f" * 40}]
        observed = normal_service.observe_draft_ready(normal_view["mission_id"], settlement_only=True)
        self.assertTrue(observed["merged"])
        normal_head, _ = normal_service.idea_queue.resolve_lifecycle(normal_origin["id"])
        self.assertEqual(normal_head.payload["status"], "retired")

        remote, service, view = self._delivered(work_bound=True)
        original = self._origin_idea(service, view)
        run = self.graph.require(view["run_id"])
        _, record, _, _ = service._delivery_observer(run)[0]
        service.delivery._delivery_recovery_decision(
            view["mission_id"], run, record, mode="merge", live={"state": "OPEN"})
        decisions = [node for _, node in self.graph.neighbors(
            view["mission_id"], edge_type="decides", direction="in")
            if node.type == "Decision" and not self.graph.neighbors(
                node.id, edge_type="answers", direction="in")]
        self.assertTrue(decisions)
        remote.commit_script = [{"ancestor": True}]

        merged = service.cancel(view["mission_id"], superseded_by=COMMIT)

        self.assertEqual(merged["state"], "MERGED")
        self.assertEqual(self._closure_details(view["mission_id"], "MERGED"), [
            {"close_out": "merged", "sha": COMMIT, "url": remote.pr_url}])
        receipt = service._receipt_for(view["run_id"], "merge")
        record, requested = remote.commit_calls[0]
        self.assertEqual(requested, COMMIT)
        for key, value in {"effect": "merge", "run": view["run_id"], "sha": COMMIT,
                           "url": record.url, "head_commit": record.head_commit,
                           "default_branch": "main", "default_branch_head": DEFAULT_HEAD,
                           "provenance": "default_branch_commit"}.items():
            self.assertEqual(receipt.payload[key], value)
        for decision in decisions:
            answers = self.graph.neighbors(decision.id, edge_type="answers", direction="in")
            self.assertEqual([node.payload["choice"] for _, node in answers], ["withdrawn"])
        head, _ = service.idea_queue.resolve_lifecycle(original["id"])
        self.assertEqual(head.payload["status"], normal_head.payload["status"])
        self.assertIn("MERGED", head.payload["retirement_reason"])
        self.assertEqual((remote.merge_calls, remote.push_calls, remote.close_calls), (0, 0, 0))

    def test_landed_commit_records_optional_string_reason(self):
        remote, service, view = self._delivered()
        remote.commit_script = [{"ancestor": True}]
        service.cancel(view["mission_id"], superseded_by=COMMIT, reason=" landed elsewhere ")
        receipt = service._receipt_for(view["run_id"], "merge")
        self.assertEqual(receipt.payload["reason"], "landed elsewhere")

    def test_commit_refusals_append_nothing(self):
        remote, service, view = self._delivered()
        cases = [
            (COMMIT, {"ancestor": False}, "supersession.commit_not_on_default_branch"),
            (COMMIT, RuntimeError("GitHub unavailable"), "supersession.commit_unverifiable"),
            (COMMIT, {"ancestor": True, "head": ""}, "supersession.commit_unverifiable"),
            ("a" * 7, None, "supersession.reference_invalid"),
            ("g" * 40, None, "supersession.reference_invalid"),
            ("main", None, "supersession.reference_invalid"),
            ("v1.0", None, "supersession.reference_invalid"),
            (f"https://github.com/acme/widgets/commit/{COMMIT}", None,
             "supersession.reference_invalid"),
        ]
        for reference, step, code in cases:
            with self.subTest(reference=reference, step=step):
                remote.commit_script = [step] if step is not None else []
                before = self.graph.mutation_token()
                with self.assertRaises(ServiceError) as raised:
                    service.cancel(view["mission_id"], superseded_by=reference)
                self.assertEqual(raised.exception.code, code)
                if code == "supersession.commit_not_on_default_branch":
                    self.assertEqual(raised.exception.detail, {
                        "commit": COMMIT, "default_branch": "main", "head": DEFAULT_HEAD})
                self.assertEqual(self.graph.mutation_token(), before)
                self.assertEqual(service.show(view["mission_id"])["state"], "DRAFT_READY")
                self.assertIsNone(service._receipt_for(view["run_id"], "merge"))
                self.assertEqual(remote.commit_script, [])

    def test_commit_without_delivered_pull_request_is_unverifiable(self):
        remote, service, view = self._delivered()
        before = self.graph.mutation_token()
        with patch.object(service, "_delivery_observer", return_value=(None, "no_pull_request")):
            with self.assertRaises(ServiceError) as raised:
                service.cancel(view["mission_id"], superseded_by=COMMIT)
        self.assertEqual(raised.exception.code, "supersession.commit_unverifiable")
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(service.show(view["mission_id"])["state"], "DRAFT_READY")
        self.assertEqual(remote.commit_calls, [])

    def test_failed_merge_receipt_does_not_prevent_closed_unmerged_cancel(self):
        remote, service, view = self._delivered()
        pr, record, _, _ = service._delivery_observer(self.graph.require(view["run_id"]))[0]
        failed = self.graph.put_node("Receipt", {
            "effect": "merge", "run": view["run_id"], "url": record.url,
            "sha": None, "merged": False, "reason": "failed merge attempt"},
            {"creator": "agentos"})
        self.graph.put_edge(failed.id, pr.id, "receipt_of")
        remote.script = [{"state": "CLOSED"}, {"state": "CLOSED"}]

        cancelled = service.cancel(view["mission_id"])

        self.assertEqual(cancelled["state"], "CANCELLED")
        details = self._closure_details(view["mission_id"], "CANCELLED")
        self.assertEqual([detail["close_out"] for detail in details], ["closed_unmerged"])
        self.assertFalse(service._receipt_for(view["run_id"], "pull_request_closed").payload["merged"])
        self.assertEqual(remote.script, [])
        self.assertEqual((remote.merge_calls, remote.push_calls, remote.close_calls), (0, 0, 0))

    def test_cancel_without_reference_settles_a_freshly_closed_delivery(self):
        remote, service, view = self._delivered()
        remote.script = [{"state": "CLOSED"}, {"state": "CLOSED"}]

        cancelled = service.cancel(view["mission_id"])

        self.assertEqual(remote.script, [])
        self.assertEqual(cancelled["state"], "CANCELLED")
        closure = service._receipt_for(view["run_id"], "pull_request_closed")
        self.assertFalse(closure.payload["merged"])
        details = [node.payload["detail"] for _, node in self.graph.neighbors(
            view["mission_id"], edge_type="produced", direction="out")
            if node.type == "Event" and node.payload.get("state") == "CANCELLED"]
        self.assertEqual([detail["close_out"] for detail in details],
                         ["closed_unmerged"])
        self.assertNotIn("superseded_by", details[0])
        self.assertEqual(
            (remote.merge_calls, remote.push_calls, remote.close_calls),
            (0, 0, 0))

    def test_open_delivery_still_requires_a_reference(self):
        remote, service, view = self._delivered()
        for script in ([{"state": "OPEN"}],
                       [{"state": "CLOSED"}, {"state": "OPEN"}]):
            with self.subTest(script=script):
                remote.script = list(script)
                with self.assertRaises(ServiceError) as raised:
                    service.cancel(view["mission_id"])
                self.assertEqual(raised.exception.code,
                                 "supersession.reference_required")
                self.assertEqual(remote.script, [])
                self.assertEqual(service.show(view["mission_id"])["state"],
                                 "DRAFT_READY")
        self.assertIsNone(service._receipt_for(
            view["run_id"], "pull_request_closed"))


if __name__ == "__main__":
    unittest.main()
