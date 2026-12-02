"""Line-anchored review threads across candidates (roadmap C06, first slice)."""

import argparse
import io
import json
import os
from pathlib import Path
from subprocess import run as _run
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest import mock
from urllib.parse import urlsplit

from agentos import gate_reissue, review_threads as review, server
from agentos.build_product import BuildProductError
from tests.factories import NativeGraphCase
from tests.test_owner_effort import FakeRequest

ROOT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    return _run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                capture_output=True, text=True, check=True).stdout.strip()


class ThreadFixture(unittest.TestCase):
    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.state = root / "repo", root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "mode.sh").write_text("echo ready\n")
        self.base = self.commit("def a():\n    return 1\n\ndef b():\n    return 2\n")
        (self.repo / "empty.txt").touch()
        (self.repo / "mode.sh").chmod(0o755)
        self.head = self.commit("def a():\n    return 1\n\ndef b():\n    return 3\n")

    def commit(self, text):
        (self.repo / "app.py").write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "c")
        return git(self.repo, "rev-parse", "HEAD")

    def note(self, start, end, body="name this", request_id=None):
        return review.comment(self.state, root=self.repo, repository="acme/app", base=self.base, head=self.head,
                              path="app.py", start=start, end=end, body=body, author="brian",
                              request_id=uuid.uuid4().hex if request_id is None else request_id, now=1.0)

    def draft(self, body, start=4, end=5, author="brian", now=1.0):
        return review.save_draft(self.state, repository="acme/app", base=self.base, head=self.head,
                                 path="app.py", start=start, end=end, body=body, author=author, now=now)

    def states(self, head):
        return {row["thread"]: row["state"] for row in review.threads(self.state, root=self.repo, head=head)}

    def row(self, thread, head, **kwargs):
        [row] = [r for r in review.threads(self.state, root=self.repo, head=head, **kwargs) if r["thread"] == thread]
        return row

    def store(self):
        return (self.state / review.STORE).read_bytes()

    def cli(self, *argv, status=0):
        parser = argparse.ArgumentParser()
        review.add_cli(parser.add_subparsers(dest="command"))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state), "USER": "someone-else"}), \
                mock.patch("sys.stderr", err):
            self.assertEqual(review.cli(parser.parse_args(["review-thread", *argv]), out=out), status)
        return json.loads(out.getvalue() if status == 0 else err.getvalue())


class ThreadTest(ThreadFixture):
    def test_a_comment_binds_its_exact_lines_and_refuses_bad_anchors(self):
        row = self.note(4, 5)
        self.assertEqual((row["repository"], row["head"], row["path"], row["start"], row["end"]),
                         ("acme/app", self.head, "app.py", 4, 5))
        for start, end in ((0, 1), (5, 9), (3, 2)):
            with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, "anchor_outside"):
                self.note(start, end)

    def test_after_the_next_candidate_threads_stay_open_or_go_outdated_never_reattached(self):
        kept, written = self.note(1, 2)["thread"], self.note(4, 5)
        changed = written["thread"]
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4  # named\n")
        self.assertEqual(self.states(revised), {kept: "open", changed: "outdated"})
        row = self.row(changed, revised)
        self.assertEqual((row["start"], row["end"], row["anchor"], row["commented_on"]),
                         (4, 5, written["anchor"], self.head))
        header, *body = row["edit"].splitlines()
        self.assertTrue(header.startswith("@@ -4,2 +4,2 @@"), header)
        self.assertEqual(body, [" def b():", "-    return 3", "+    return 4  # named"])
        self.assertIsNone(self.row(kept, revised)["edit"])

    def test_agent_addressed_is_not_reviewer_resolution(self):
        thread = self.note(1, 2)["thread"]
        review.mark(self.state, thread, "addressed", actor="codex", head=self.head, current=self.head)
        self.assertEqual(self.states(self.head)[thread], "addressed")
        review.mark(self.state, thread, "resolved", actor="brian", head=self.head, current=self.head, owner=True)
        self.assertEqual(self.states(self.head)[thread], "resolved")
        with self.assertRaisesRegex(ValueError, "mark_invalid"):
            review.mark(self.state, thread, "merged", actor="codex", head=self.head, current=self.head)

    def test_feedback_is_bounded_and_sent_once_per_head(self):
        self.note(1, 2, "rename a")
        first = review.feedback(self.state, root=self.repo, head=self.head)
        self.assertEqual(first["text"], "app.py:1-2: rename a")
        again = review.feedback(self.state, root=self.repo, head=self.head)
        self.assertEqual((again["threads"], again["already_sent"]), ([], 1))

    def test_edit_keeps_only_hunks_over_the_anchored_lines_and_is_bounded(self):
        numbered = [f"line {n}" for n in range(1, 201)]
        self.head = self.commit("\n".join(numbered) + "\n")
        near, wide = self.note(10, 11)["thread"], self.note(50, 150)["thread"]
        revised = numbered[:]
        revised[0], revised[10] = "first changed", "eleven changed"
        revised[59:140] = [f"{text} changed" for text in numbered[59:140]]
        later = self.commit("\n".join(revised) + "\n")
        header, *body = self.row(near, later)["edit"].splitlines()
        self.assertTrue(header.startswith("@@ -10,3 +10,3 @@"), header)
        self.assertEqual(body, [" line 10", "-line 11", "+eleven changed", " line 12"])
        wide_edit = self.row(wide, later)["edit"].splitlines()
        self.assertEqual(len(wide_edit), 60)
        self.assertTrue(wide_edit[0].startswith("@@ -59,83 +59,83 @@"), wide_edit[0])

    def test_checks_attach_only_for_exactly_the_checked_head(self):
        thread = self.note(1, 2)["thread"]
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        ran = {self.head: [{"name": "unit", "status": "passed"}],
               revised: [{"name": "lint", "status": "passed", "head": self.head},
                         {"name": "unit", "status": "failed"}]}
        row = self.row(thread, self.head, checks=ran)
        self.assertEqual((row["checks"], row["checks_status"]), (ran[self.head], "fresh"))
        row = self.row(thread, revised, checks=ran)
        self.assertEqual((row["checks"], row["checks_status"]), ([{"name": "unit", "status": "failed"}], "fresh"))
        row = self.row(thread, revised, checks={self.head: ran[self.head]})
        self.assertEqual((row["checks"], row["checks_status"]), ([], "missing"))
        row = self.row(thread, revised)
        self.assertEqual((row["checks"], row["checks_status"]), ([], "missing"))

    def test_only_the_owner_resolves_and_stale_marks_are_refused_without_writing(self):
        thread = self.note(1, 2)["thread"]
        for state in ("resolved", "reopened"):
            before = self.store()
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, "review.mark_forbidden"):
                review.mark(self.state, thread, state, actor="codex", head=self.head, current=self.head)
            self.assertEqual(self.store(), before)
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        review.mark(self.state, thread, "addressed", actor="codex", head=revised, current=revised)
        self.assertEqual(self.states(revised)[thread], "addressed")
        before = self.store()
        for state, owner in (("addressed", False), ("resolved", True)):
            with self.subTest(stale=state), self.assertRaisesRegex(ValueError, "review.mark_stale"):
                review.mark(self.state, thread, state, actor="brian", head=self.head, current=self.head,
                            owner=owner)
            self.assertEqual(self.store(), before)
        with self.assertRaisesRegex(ValueError, "review.thread_unknown"):
            review.mark(self.state, "missing", "addressed", actor="codex", head=revised, current=revised)
        self.assertEqual(self.store(), before)

    def test_marks_refuse_every_head_but_the_current_candidate_without_writing(self):
        thread = self.note(4, 5)["thread"]
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        before = self.store()
        cases = ((self.base, revised, False), (self.base, revised, True), (self.base, self.head, False),
                 (self.head, revised, False), (revised, self.head, True), (revised, None, False))
        for head, current, owner in cases:
            state = "resolved" if owner else "addressed"
            with self.subTest(head=head, current=current, state=state), \
                    self.assertRaisesRegex(ValueError, "review.mark_stale"):
                review.mark(self.state, thread, state, actor="brian", head=head, current=current, owner=owner)
            self.assertEqual(self.store(), before)
        self.assertEqual(self.states(revised)[thread], "outdated")
        review.mark(self.state, thread, "addressed", actor="codex", head=revised, current=revised)
        before = self.store()
        with self.assertRaisesRegex(ValueError, "review.mark_stale"):
            review.mark(self.state, thread, "resolved", actor="brian", head=self.head, current=self.head, owner=True)
        self.assertEqual(self.store(), before)

    def test_a_repeated_request_id_returns_the_original_thread_and_appends_nothing(self):
        first = self.note(1, 2, "rename a", request_id="req-1")
        before = self.store()
        self.assertEqual(self.note(4, 5, "something else", request_id="req-1"), first)
        self.assertEqual(self.store(), before)
        [row] = review.threads(self.state, root=self.repo, head=self.head)
        self.assertEqual((row["thread"], row["body"], row["start"]), (first["thread"], "rename a", 1))
        self.assertNotEqual(self.note(1, 2, "rename a", request_id="req-2")["thread"], first["thread"])
        with self.assertRaisesRegex(ValueError, "review.request_id_required"):
            self.note(1, 2, request_id="")

    def test_saving_a_draft_twice_keeps_one_draft_with_the_latest_body(self):
        first = self.draft("first try", now=1.0)
        second = self.draft("second try", now=2.0)
        self.assertEqual(first["draft"], second["draft"])
        other = self.draft("about a", start=1, end=2)
        theirs = self.draft("from codex", author="codex")
        fresh = review.drafts(self.state, repository="acme/app", head=self.head, author="brian")
        self.assertEqual(sorted((row["draft"], row["body"]) for row in fresh),
                         sorted([(second["draft"], "second try"), (other["draft"], "about a")]))
        self.assertEqual([row["body"] for row in review.drafts(self.state, author="codex")], ["from codex"])
        self.assertNotEqual(theirs["draft"], second["draft"])
        self.assertEqual(review.drafts(self.state, head=self.base), [])
        with self.assertRaisesRegex(ValueError, "review.body_required"):
            self.draft("  ")

    def test_submit_creates_one_thread_and_discard_creates_none(self):
        kept = self.draft("b should return 4")
        dropped = self.draft("about a", start=1, end=2)
        removed = review.discard_draft(self.state, dropped["draft"])
        self.assertEqual(removed["body"], "about a")
        self.assertFalse((self.state / review.STORE).exists())
        made = review.submit_draft(self.state, kept["draft"], root=self.repo)
        [row] = review.threads(self.state, root=self.repo, head=self.head)
        self.assertEqual((row["thread"], row["body"], row["start"], row["end"], row["state"]),
                         (made["thread"], "b should return 4", 4, 5, "open"))
        self.assertEqual(review.drafts(self.state), [])
        before = self.store()
        for action in (lambda: review.submit_draft(self.state, kept["draft"], root=self.repo),
                       lambda: review.discard_draft(self.state, dropped["draft"])):
            with self.assertRaisesRegex(ValueError, "review.draft_unknown"):
                action()
        self.assertEqual(self.store(), before)

    def test_drafts_never_reach_threads_feedback_or_marks(self):
        saved = self.draft("not yet")
        self.assertEqual(review.threads(self.state, root=self.repo, head=self.head), [])
        sent = review.feedback(self.state, root=self.repo, head=self.head)
        self.assertEqual((sent["threads"], sent["text"], sent["already_sent"]), ([], "", 0))
        with self.assertRaisesRegex(ValueError, "review.thread_unknown"):
            review.mark(self.state, saved["draft"], "addressed", actor="codex", head=self.head, current=self.head)
        self.assertFalse((self.state / review.STORE).exists())
        self.assertEqual([row["body"] for row in review.drafts(self.state)], ["not yet"])

    def test_cli_lists_edit_and_checks_and_sends_feedback_once_per_head(self):
        made = self.cli("comment", "--repo", str(self.repo), "--repository", "acme/app", "--base", self.base,
                        "--head", self.head, "--path", "app.py", "--lines", "5-5", "--body", "why 3",
                        "--author", "cli-reviewer")
        self.assertTrue(made["request_id"])
        self.assertEqual(made["author"], "cli-reviewer")
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        [row] = self.cli("list", "--repo", str(self.repo), "--head", revised)
        self.assertEqual((row["state"], row["start"], row["checks"], row["checks_status"]),
                         ("outdated", 5, [], "missing"))
        self.assertIn("+    return 4", row["edit"])
        self.assertEqual(self.cli("feedback", "--repo", str(self.repo), "--head", self.head)["threads"],
                         [made["thread"]])
        self.assertEqual(self.cli("feedback", "--repo", str(self.repo), "--head", self.head)["already_sent"], 1)
        marked = self.cli("mark", made["thread"], "addressed", "--head", revised, "--author", "codex")
        self.assertEqual((marked["event"], marked["actor"]), ("addressed", "codex"))
        self.assertEqual(review._events(self.state)[-1]["actor"], "codex")

    def test_cli_names_its_author_and_never_holds_owner_authority(self):
        parser = argparse.ArgumentParser()
        review.add_cli(parser.add_subparsers(dest="command"))
        thread = self.note(1, 2)["thread"]
        for argv in (["comment", "--repo", str(self.repo), "--repository", "acme/app", "--base", self.base,
                      "--head", self.head, "--path", "app.py", "--lines", "1-2", "--body", "why"],
                     ["mark", thread, "addressed", "--head", self.head]):
            with self.subTest(action=argv[0]), mock.patch("sys.stderr", io.StringIO()), \
                    self.assertRaises(SystemExit):
                parser.parse_args(["review-thread", *argv])
        made = self.cli("comment", "--repo", str(self.repo), "--repository", "acme/app", "--base", self.base,
                        "--head", self.head, "--path", "app.py", "--lines", "4-5", "--body", "why 3",
                        "--author", "cli-reviewer")
        self.assertEqual(json.loads(self.store().splitlines()[-1])["author"], "cli-reviewer")
        before = self.store()
        for state in ("resolved", "reopened"):
            with self.subTest(state=state):
                refused = self.cli("mark", made["thread"], state, "--head", self.head, "--author", "owner",
                                   status=2)
                self.assertEqual(refused, {"error": "review.owner_required", "detail": "review.owner_required"})
                self.assertEqual(self.store(), before)
        self.assertEqual(self.states(self.head), {thread: "open", made["thread"]: "open"})

    def test_one_review_round_from_comment_to_owner_resolution(self):
        thread = self.note(4, 5, "b should return 4")["thread"]
        sent = review.feedback(self.state, root=self.repo, head=self.head)
        self.assertEqual((sent["threads"], sent["text"]), ([thread], "app.py:4-5: b should return 4"))
        self.assertEqual(review.feedback(self.state, root=self.repo, head=self.head)["threads"], [])
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 3\n\nB = b() + 1\n")
        review.mark(self.state, thread, "addressed", actor="codex", head=revised, current=revised)
        row = self.row(thread, revised)
        self.assertEqual((row["state"], row["start"], row["end"], row["commented_on"], row["checks_status"]),
                         ("addressed", 4, 5, self.head, "missing"))
        self.assertIn("+B = b() + 1", row["edit"])
        ran = {revised: [{"name": "unit", "status": "passed"}], self.head: [{"name": "unit", "status": "failed"}]}
        row = self.row(thread, revised, checks=ran)
        self.assertEqual((row["checks"], row["checks_status"]), (ran[revised], "fresh"))
        review.mark(self.state, thread, "resolved", actor="brian", head=revised, current=revised, owner=True)
        self.assertEqual(self.row(thread, revised, checks=ran)["state"], "resolved")
        again = review.feedback(self.state, root=self.repo, head=revised)
        self.assertEqual((again["threads"], again["text"]), ([], ""))

    def test_threads_survive_a_fresh_reader(self):
        thread = self.note(1, 2)["thread"]
        self.assertIn(thread, self.states(self.head))


class ReviewHTTPFixture(ThreadFixture, NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}))
        self.service = SimpleNamespace(graph=self.graph)
        self.builds = {"build-1"}
        self.conversation, self.run = self.planned_build("build-1")
        self.accept = self.enterContext(mock.patch.object(gate_reissue, "_accept_reply"))
        self.verification = {"passed": True, "commands": 1, "summary": "unit passed"}
        self.view = {"repository": {"slug": "acme/app", "root": str(self.repo)},
                     "proof": {"base_commit": self.base, "candidate_revision": self.head,
                               "verification": self.verification}}
        self.product = self.enterContext(mock.patch.object(review, "BuildProduct"))
        self.product.return_value.get.side_effect = self.build

    def planned_build(self, build_id, conversations=1):
        """A Build Mission proposed by ``conversations`` planning conversations and executed as one Run."""
        mission = self.graph.put_node("Mission", {"title": "Review fixture"}, {"creator": "fixture"},
                                      node_id=build_id)
        made = [self.graph.put_node("Conversation", {"engine": "codex"}, {"creator": "fixture"})
                for _ in range(conversations)]
        for conversation in made:
            self.graph.put_edge(conversation.id, mission.id, "proposes")
        run = self.graph.put_node("Run", {"allocation": {}}, {"creator": "fixture"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.builds.add(build_id)
        return (made[0] if made else None), run

    def revisions(self, run=None):
        return self.graph.produced_events((run or self.run).id, kind=review.REVISION_REQUESTED)

    def build(self, build_id):
        if build_id not in self.builds:
            raise BuildProductError("build.not_found", "Build does not exist")
        return self.view

    def call(self, surface, *, body=None, suffix="", query="", owner=True, build="build-1",
             resource="review-threads"):
        agent = surface == "agent"
        command = "GET" if body is None else "POST"
        request = FakeRequest(command, body=body, actor="review-agent",
                              browser_actor="reviewer@example.com",
                              principal=SimpleNamespace(principal_id="review-agent", owner=owner))
        request._native_browser_owner = owner
        request._agent_principal = request._post_ctx.principal
        path = ("/api/agent/v1" if agent else "/api/v1") + f"/builds/{build}/{resource}"
        dispatch = server._dispatch_get_route if command == "GET" else server._dispatch_post_route
        auth = server._AUTH_AGENT if agent else server._AUTH_BROWSER
        self.assertTrue(dispatch(request, self.service, urlsplit(path + suffix + query), auth))
        self.product.assert_called_with(self.service)
        self.product.return_value.get.assert_called_with(build)
        if agent and command == "POST":
            request._send_json.assert_not_called()
            return request._post_ctx.result_status, request._post_ctx.result
        response = request._send_json.call_args
        return response.kwargs["status"], response.args[0]

    def comment_body(self, **fields):
        return {"path": "app.py", "start": 4, "end": 5, "body": "why 3",
                "request_id": uuid.uuid4().hex, **fields}


class ReviewHTTPTest(ReviewHTTPFixture):
    def test_both_surfaces_list_with_build_checks_only_at_its_candidate(self):
        for surface in ("agent", "browser"):
            status, listing = self.call(surface, owner=False)
            self.assertEqual((status, listing["head"], listing["threads"]), (200, self.head, []))
        self.note(4, 5)
        review.comment(self.state, root=self.repo, repository="other/repo", base=self.base,
                       head=self.head, path="app.py", start=1, end=2, body="other", author="other",
                       request_id="other")
        before = self.store()
        for surface in ("agent", "browser"):
            for query, head, checks in (("", self.head, [self.verification]),
                                        (f"?head={self.head}", self.head, [self.verification]),
                                        (f"?head={self.base}", self.base, [])):
                with self.subTest(surface=surface, query=query):
                    status, result = self.call(surface, query=query, owner=False)
                    self.assertEqual((status, result["head"]), (200, head))
                    [row] = result["threads"]
                    self.assertEqual((row["checked_at_head"], row["checks"], row["checks_status"]),
                                     (head, checks, "fresh" if checks else "missing"))
            self.view["proof"]["verification"] = None
            self.assertEqual(self.call(surface)[1]["threads"][0]["checks_status"], "missing")
            self.view["proof"]["verification"] = self.verification
        self.assertEqual(self.store(), before)

    def test_comments_and_marks_use_authenticated_actors_and_build_revisions(self):
        for surface, actor in (("agent", "review-agent"), ("browser", "reviewer@example.com")):
            with self.subTest(surface=surface):
                body = self.comment_body(author="forged", actor="forged", owner=False,
                                         repository="forged", root="/wrong", base="wrong", head=self.base)
                status, made = self.call(surface, body=body)
                self.assertEqual(status, 200)
                self.assertEqual((made["author"], made["repository"], made["base"], made["head"]),
                                 (actor, "acme/app", self.base, self.head))
                before = self.store()
                self.assertEqual(self.call(surface, body=body), (200, made))
                self.assertEqual(self.store(), before)
                for state in ("addressed", "resolved", "reopened"):
                    status, marked = self.call(surface, suffix=f"/{made['thread']}/mark",
                                               body={"state": state, "head": self.head,
                                                     "actor": "forged", "owner": False})
                    self.assertEqual((status, marked["event"], marked["actor"]), (200, state, actor))
                    self.assertEqual(json.loads(self.store().splitlines()[-1])["actor"], actor)
                comments = [json.loads(line) for line in self.store().splitlines()
                            if json.loads(line)["event"] == "comment"]
                self.assertEqual(comments[-1]["author"], actor)

    def test_non_owner_refusals_append_nothing_and_addressed_is_allowed(self):
        thread = self.note(4, 5)["thread"]
        for surface in ("agent", "browser"):
            before = self.store()
            refused = [("", self.comment_body(owner=True, author="owner"))]
            refused += [(f"/{thread}/mark", {"state": state, "head": self.head, "owner": True})
                        for state in ("resolved", "reopened")]
            for suffix, body in refused:
                with self.subTest(surface=surface, suffix=suffix, body=body):
                    status, result = self.call(surface, suffix=suffix, body=body, owner=False)
                    self.assertEqual((status, result["error"]), (403, "review.owner_required"))
                    self.assertEqual(self.store(), before)
            status, result = self.call(surface, suffix=f"/{thread}/mark", owner=False,
                                       body={"state": "addressed", "head": self.head, "actor": "forged"})
            expected = "review-agent" if surface == "agent" else "reviewer@example.com"
            self.assertEqual((status, result["actor"]), (200, expected))

    def test_named_errors_and_unknown_builds_never_append(self):
        thread = self.note(4, 5)["thread"]
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        cases = [("", self.comment_body(end=9), 400, "review.anchor_outside_file"),
                 ("", self.comment_body(request_id=""), 400, "review.request_id_required"),
                 ("", self.comment_body(body=" "), 400, "review.body_required"),
                 (f"/{thread}/mark", {"state": "merged", "head": self.head}, 400, "review.mark_invalid"),
                 ("/unknown/mark", {"state": "addressed", "head": self.head}, 404, "review.thread_unknown")]
        cases += [(f"/{thread}/mark", {"state": "addressed", "head": head}, 409, "review.mark_stale")
                  for head in (self.base, revised, "unknown", None)]
        before = self.store()
        for surface in ("agent", "browser"):
            for suffix, body, expected_status, code in cases:
                with self.subTest(surface=surface, body=body):
                    status, result = self.call(surface, suffix=suffix, body=body)
                    self.assertEqual((status, result["error"]), (expected_status, code))
                    self.assertEqual(self.store(), before)
            for suffix, body in (("", None), ("", self.comment_body()),
                                 (f"/{thread}/mark", {"state": "addressed", "head": self.head})):
                status, result = self.call(surface, suffix=suffix, body=body, build="missing")
                self.assertEqual((status, result["error"]), (404, "build.not_found"))
                self.assertEqual(self.store(), before)
        self.view["proof"]["candidate_revision"] = revised
        status, result = self.call("agent", suffix=f"/{thread}/mark", owner=False,
                                   body={"state": "addressed", "head": self.head})
        self.assertEqual((status, result["error"]), (409, "review.mark_stale"))
        self.assertEqual(self.store(), before)
        self.assertEqual(self.call("agent", suffix=f"/{thread}/mark", owner=False,
                                   body={"state": "addressed", "head": revised})[0], 200)

    def test_route_shapes_require_their_registered_auth_class(self):
        shapes = (("GET", "review-threads"), ("POST", "review-threads"), ("POST", "review-threads/thread/mark"),
                  ("GET", "review-drafts"), ("POST", "review-drafts"), ("POST", "review-drafts/d/submit"),
                  ("POST", "review-drafts/d/discard"), ("POST", "review-feedback"))
        for prefix, wrong_auth in (("/api/agent/v1", server._AUTH_BROWSER),
                                   ("/api/v1", server._AUTH_AGENT)):
            for command, resource in shapes:
                request = FakeRequest(command)
                dispatch = server._dispatch_get_route if command == "GET" else server._dispatch_post_route
                self.assertFalse(dispatch(request, self.service, urlsplit(
                    prefix + "/builds/build-1/" + resource), wrong_auth))
                request._send_json.assert_not_called()
        self.product.assert_not_called()


class ReviewDraftHTTPTest(ReviewHTTPFixture):
    ACTORS = (("agent", "review-agent"), ("browser", "reviewer@example.com"))

    def drafts_call(self, surface, *, body=None, suffix="", **kwargs):
        return self.call(surface, body=body, suffix=suffix, resource="review-drafts", **kwargs)

    def saved(self):
        return {name: (self.state / name).read_bytes() if (self.state / name).exists() else None
                for name in (review.STORE, review.DRAFTS)}

    def comments(self):
        return [row for row in review._events(self.state) if row["event"] == "comment"]

    def test_owner_saves_lists_submits_and_discards_only_their_own_drafts(self):
        foreign = [review.save_draft(self.state, repository=repository, base=self.base, head=head, path="app.py",
                                     start=1, end=2, body="theirs", author=author)["draft"]
                   for repository, head, author in (("acme/app", self.head, "someone"),
                                                    ("other/repo", self.head, "review-agent"),
                                                    ("acme/app", self.base, "reviewer@example.com"))]
        for surface, actor in self.ACTORS:
            with self.subTest(surface=surface):
                forged = {"author": "forged", "actor": "forged", "owner": False, "repository": "forged",
                          "base": "wrong", "head": self.base}
                status, kept = self.drafts_call(surface, body={"path": "app.py", "start": 4, "end": 5,
                                                               "body": "b should return 4", **forged})
                self.assertEqual(status, 200)
                self.assertEqual((kept["author"], kept["repository"], kept["base"], kept["head"], kept["start"],
                                  kept["end"]), (actor, "acme/app", self.base, self.head, 4, 5))
                dropped = self.drafts_call(surface, body={"path": "app.py", "start": 1, "end": 2,
                                                          "body": "about a"})[1]
                status, listed = self.drafts_call(surface)
                self.assertEqual((status, listed["head"]), (200, self.head))
                self.assertEqual(sorted(row["draft"] for row in listed["drafts"]),
                                 sorted([kept["draft"], dropped["draft"]]))
                threads_before = len(self.comments())
                status, removed = self.drafts_call(surface, suffix=f"/{dropped['draft']}/discard", body={})
                self.assertEqual((status, removed["draft"], removed["body"]), (200, dropped["draft"], "about a"))
                self.assertEqual(len(self.comments()), threads_before)
                status, made = self.drafts_call(surface, suffix=f"/{kept['draft']}/submit", body={})
                self.assertEqual((status, made["author"], made["body"]), (200, actor, "b should return 4"))
                comments = self.comments()
                self.assertEqual(len(comments), threads_before + 1)
                self.assertEqual((comments[-1]["thread"], comments[-1]["start"], comments[-1]["end"]),
                                 (made["thread"], 4, 5))
                self.assertEqual(self.drafts_call(surface), (200, {"head": self.head, "drafts": []}))
        self.assertEqual(sorted(row["draft"] for row in review.drafts(self.state)), sorted(foreign))
        rows = review.threads(self.state, root=self.repo, head=self.head)
        self.assertEqual(sorted(row["author"] for row in rows), sorted(actor for _surface, actor in self.ACTORS))

    def test_refusals_name_their_error_and_write_nothing(self):
        thread = self.note(4, 5)["thread"]
        own = {actor: self.draft("mine", author=actor)["draft"] for _surface, actor in self.ACTORS}
        theirs = self.draft("theirs", author="someone")["draft"]
        elsewhere = {actor: review.save_draft(self.state, repository="other/repo", base=self.base, head=self.head,
                                              path="app.py", start=1, end=2, body="elsewhere",
                                              author=actor)["draft"]
                     for _surface, actor in self.ACTORS}
        before = self.saved()
        for surface, actor in self.ACTORS:
            refused = [("review-drafts", "", None), ("review-drafts", "", {"path": "app.py", "start": 1, "end": 2,
                                                                           "body": "x"}),
                       ("review-drafts", f"/{own[actor]}/submit", {}), ("review-drafts", f"/{own[actor]}/discard", {}),
                       ("review-feedback", "", {})]
            for resource, suffix, body in refused:
                with self.subTest(surface=surface, resource=resource, suffix=suffix, refusal="owner"):
                    status, result = self.call(surface, resource=resource, suffix=suffix, body=body, owner=False)
                    self.assertEqual((status, result["error"]), (403, "review.owner_required"))
                    self.assertEqual(self.saved(), before)
            unknown = ["missing", theirs, elsewhere[actor], own[next(other for _s, other in self.ACTORS
                                                                     if other != actor)]]
            for draft in unknown:
                for action in ("submit", "discard"):
                    with self.subTest(surface=surface, draft=draft, action=action):
                        status, result = self.drafts_call(surface, suffix=f"/{draft}/{action}", body={})
                        self.assertEqual((status, result["error"]), (404, "review.draft_unknown"))
                        self.assertEqual(self.saved(), before)
            for start, end, path in ((4, 9, "app.py"), (0, 1, "app.py"), (3, 2, "app.py"), (1, 1, "missing.py"),
                                     ("1", 2, "app.py")):
                with self.subTest(surface=surface, start=start, end=end, path=path):
                    status, result = self.drafts_call(surface, body={"path": path, "start": start, "end": end,
                                                                     "body": "x"})
                    self.assertEqual((status, result["error"]), (400, "review.anchor_outside_file"))
                    self.assertEqual(self.saved(), before)
            for resource, suffix, body in (("review-drafts", "", None), ("review-feedback", "", {}),
                                           ("review-drafts", f"/{own[actor]}/submit", {})):
                status, result = self.call(surface, resource=resource, suffix=suffix, body=body, build="missing")
                self.assertEqual((status, result["error"]), (404, "build.not_found"))
                self.assertEqual(self.saved(), before)
        self.assertEqual(self.states(self.head), {thread: "open"})

    def test_feedback_sends_the_candidates_open_threads_once_per_head(self):
        renamed = self.note(1, 2, "rename a")["thread"]
        changed = self.note(4, 5, "b should return 4")["thread"]
        review.comment(self.state, root=self.repo, repository="other/repo", base=self.base, head=self.head,
                       path="app.py", start=1, end=2, body="other", author="other", request_id="other")
        status, sent = self.call("agent", resource="review-feedback", body={"head": self.base})
        self.assertEqual(status, 200)
        [marker] = self.revisions()
        self.assertEqual(sent, {"head": self.head, "threads": [renamed, changed], "already_sent": 0,
                                "text": "app.py:1-2: rename a\napp.py:4-5: b should return 4",
                                "revision": marker.payload["job_id"]})
        for surface in ("agent", "browser"):
            self.assertEqual(self.call(surface, resource="review-feedback", body={}),
                             (200, {"head": self.head, "threads": [], "text": "", "already_sent": 2,
                                    "revision": None}))
        self.accept.assert_called_once()
        self.assertEqual(len(self.revisions()), 1)
        revised = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        self.view["proof"]["candidate_revision"] = revised
        status, sent = self.call("browser", resource="review-feedback", body={})
        self.assertEqual((status, sent["head"], sent["threads"], sent["already_sent"]), (200, revised, [renamed], 0))
        self.assertEqual(self.accept.call_count, 2)
        self.assertEqual(sorted(event.payload["head"] for event in self.revisions()), sorted([self.head, revised]))
        self.assertEqual(sent["revision"], self.accept.call_args.args[1])


class ReviewRevisionTest(ReviewHTTPFixture):
    def feedback_call(self, surface, **kwargs):
        return self.call(surface, resource="review-feedback", body={}, **kwargs)

    def test_the_first_send_at_a_head_queues_one_revision_reply_on_the_builds_conversation(self):
        renamed = self.note(1, 2, "rename a")["thread"]
        changed = self.note(4, 5, "b should return 4")["thread"]
        status, sent = self.feedback_call("browser")
        self.assertEqual(status, 200)
        self.accept.assert_called_once()
        service, job_id, request, meta = self.accept.call_args.args
        self.assertIs(service, self.service)
        self.assertEqual(sent["revision"], job_id)
        self.assertEqual((request["conversation_id"], request["actor"]), (self.conversation.id, gate_reissue.ACTOR))
        message = request["message"]
        for text in ("Build build-1", self.head, "Start from that retained candidate",
                     "change its code only where the review threads below require it",
                     "Keep every other success criterion, included scope, writable path, exclusion and limit",
                     "new spec for ordinary approval", "app.py:1-2: rename a", "app.py:4-5: b should return 4"):
            self.assertIn(text, message)
        self.assertTrue(message.endswith(sent["text"]))
        [marker] = self.revisions()
        self.assertEqual({key: marker.payload[key] for key in ("mission_id", "run_id", "head", "threads", "job_id",
                                                              "conversation_id")},
                         {"mission_id": "build-1", "run_id": self.run.id, "head": self.head,
                          "threads": [renamed, changed], "job_id": job_id, "conversation_id": self.conversation.id})
        self.assertEqual((meta["source_kind"], meta["conversation_id"], meta["submitted_text"],
                          meta[f"{review.REVISION_METHOD}_event"]),
                         (review.REVISION_METHOD, self.conversation.id, message, marker.id))

    def test_a_repeat_send_at_the_same_head_or_nothing_unsent_queues_nothing(self):
        for surface in ("agent", "browser"):
            with self.subTest(surface=surface, sent="nothing"):
                self.assertEqual(self.feedback_call(surface)[1]["revision"], None)
        self.assertEqual(self.revisions(), [])
        self.note(1, 2, "rename a")
        first = self.feedback_call("agent")[1]["revision"]
        self.assertIsNotNone(first)
        later = self.note(4, 5, "b should return 4")["thread"]
        for surface in ("agent", "browser"):
            with self.subTest(surface=surface, sent="repeat"):
                status, sent = self.feedback_call(surface)
                self.assertEqual((status, sent["revision"]), (200, None))
        self.accept.assert_called_once()
        self.assertEqual([event.payload["job_id"] for event in self.revisions()], [first])
        self.assertIn(later, {row["thread"] for row in review._events(self.state) if row["event"] == "sent"})
        again = review.request_revision(self.service, "build-1", self.head,
                                        {"threads": [later], "text": "app.py:4-5: b should return 4"})
        self.assertIsNone(again)
        self.assertIsNone(review.request_revision(self.service, "build-1", self.base, {"threads": [], "text": ""}))
        self.accept.assert_called_once()
        self.assertEqual(len(self.revisions()), 1)

    def test_a_missing_or_forked_planning_conversation_is_refused_before_anything_is_sent(self):
        self.note(1, 2, "rename a")
        _conversation, orphan_run = self.planned_build("orphan", conversations=0)
        _conversation, forked_run = self.planned_build("forked", conversations=2)
        before = self.store()
        for build, run in (("orphan", orphan_run), ("forked", forked_run)):
            for surface in ("agent", "browser"):
                with self.subTest(build=build, surface=surface):
                    status, result = self.feedback_call(surface, build=build)
                    self.assertEqual((status, result["error"]), (409, "review.revision_unavailable"))
                    self.assertEqual(self.store(), before)
                    self.assertEqual(self.revisions(run), [])
            with self.assertRaisesRegex(ValueError, "review.revision_unavailable"):
                review.request_revision(self.service, build, self.head, {"threads": ["t"], "text": "x"})
        self.accept.assert_not_called()
        self.assertEqual(self.feedback_call("agent")[0], 200)
        self.accept.assert_called_once()

def browser_payloads(fixture):
    """Responses from the registered browser routes, including both named refusals."""
    listing = fixture.call("browser")[1]
    empty = fixture.call("browser", resource="review-drafts")[1]
    body = {"path": "app.py", "start": 4, "end": 5, "body": "b should return 4"}
    saved = fixture.call("browser", resource="review-drafts", body=body)[1]
    restored = fixture.call("browser", resource="review-drafts")[1]
    outside = fixture.call("browser", resource="review-drafts", body={**body, "end": 99})
    forbidden = fixture.call("browser", resource="review-drafts", body=body, owner=False)
    posted = fixture.call("browser", resource="review-drafts", suffix=f"/{saved['draft']}/submit", body={})[1]
    return {"listing": listing, "empty": empty, "saved": saved, "restored": restored,
            "posted": posted, "outside": outside, "forbidden": forbidden, **thread_payloads(fixture, posted)}


def thread_payloads(fixture, posted):
    """An open, an outdated and a resolved thread at a revised candidate, then marks and refusals."""
    kept = fixture.call("browser", body=fixture.comment_body(start=1, end=2, body='keep <a> & "1"'))[1]
    done = fixture.call("browser", body=fixture.comment_body(start=3, end=4, body="blank then b"))[1]
    revised = fixture.commit('def a():\n    return 1\n\ndef b():\n    return 4  # <named> & "x"\n')
    fixture.view["proof"].update(candidate_revision=revised,
                                 verification={"passed": True, "commands": 1, "summary": 'unit <ok> & "1"'})

    def mark(thread, state, head=revised, owner=True):
        return fixture.call("browser", suffix=f"/{thread['thread']}/mark", body={"state": state, "head": head},
                            owner=owner)

    mark(done, "resolved")
    threads = fixture.call("browser")[1]
    denied, stale = mark(kept, "resolved", owner=False), mark(kept, "resolved", head=fixture.head)
    resolve = mark(posted, "resolved")[1]
    resolved = fixture.call("browser")[1]
    reopen = mark(posted, "reopened")[1]
    reopened = fixture.call("browser")[1]
    mark(kept, "addressed")
    fixture.view["proof"]["verification"] = None
    return {"threads": threads, "denied": denied, "stale": stale, "resolve": resolve, "resolved": resolved,
            "reopen": reopen, "reopened": reopened, "unchecked": fixture.call("browser")[1]}


def run_browser_tests(fixture, *, selection_only=False):
    payload_file = fixture.state / "review-payloads.json"
    payload_file.write_text(json.dumps(browser_payloads(fixture)))
    command = ["node", "--test"]
    if selection_only:
        command.append("--test-name-pattern=selection")
    command.append(str(ROOT / "tests/test_review_threads.mjs"))
    result = _run(command, capture_output=True, text=True, timeout=60,
                  env={**os.environ, "REVIEW_PAYLOADS": str(payload_file)})
    fixture.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ReviewDiffHTTPTest(ReviewHTTPFixture):
    def test_candidate_diff_lists_every_file_and_numbers_head_lines(self):
        for surface in ("agent", "browser"):
            status, listing = self.call(surface)
            self.assertEqual(status, 200)
            diff = listing["diff"]
            self.assertFalse(diff["truncated"])
            files = {file["path"]: file["hunks"] for file in diff["files"]}
            self.assertEqual(set(files), {"app.py", "empty.txt", "mode.sh"})
            self.assertEqual((files["empty.txt"], files["mode.sh"]), ([], []))
            [hunk] = files["app.py"]
            self.assertEqual([(line["kind"], line["head"]) for line in hunk["lines"]],
                             [("context", 2), ("context", 3), ("context", 4),
                              ("removed", None), ("added", 5)])
            self.assertEqual(hunk["lines"][-1]["text"], "    return 3")
            self.assertIsNone(self.call(surface, query=f"?head={self.base}")[1]["diff"])

    def test_diff_file_and_line_caps_are_explicit(self):
        for limit, value in (("_DIFF_FILES", 1), ("_DIFF_LINES", 6)):
            with self.subTest(limit=limit), mock.patch.object(review, limit, value):
                diff = self.call("browser")[1]["diff"]
                self.assertTrue(diff["truncated"])
                self.assertEqual(len(diff["files"]), 1)

    def test_endless_stream_is_stopped_at_the_line_cap(self):
        process = mock.Mock(returncode=-15)
        process.stdout.fileno.return_value = 123
        selector = mock.MagicMock()
        selector.__enter__.return_value.select.return_value = [True]
        chunks = iter([b"diff --git a/app.py b/app.py\n@@ -0,0 +1,999999 @@\n"])
        def endless(_fd, _size):
            return next(chunks, b"+more\n" * 100)
        with mock.patch.object(review.subprocess, "Popen", return_value=process), \
                mock.patch.object(review.selectors, "DefaultSelector", return_value=selector), \
                mock.patch.object(review.os, "read", side_effect=endless) as reader:
            diff = review.candidate_diff(self.repo, self.base, self.head)
        self.assertTrue(diff["truncated"])
        self.assertEqual(len(diff["files"][0]["hunks"][0]["lines"]), review._DIFF_LINES - 2)
        self.assertLess(reader.call_count, review._DIFF_LINES)
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        process.stdout.close.assert_called_once()

    def test_stalled_stream_times_out_and_stops_git(self):
        process = mock.Mock(returncode=-15)
        selector = mock.MagicMock()
        selector.__enter__.return_value.select.return_value = []
        with mock.patch.object(review.subprocess, "Popen", return_value=process), \
                mock.patch.object(review.selectors, "DefaultSelector", return_value=selector):
            diff = review.candidate_diff(self.repo, self.base, self.head)
        self.assertTrue(diff["truncated"])
        process.terminate.assert_called_once()

    def test_unreadable_candidate_is_a_named_failure_with_no_files(self):
        self.view["proof"]["candidate_revision"] = "unreadable-candidate"
        self.assertEqual(self.call("browser")[1]["diff"],
                         {"files": [], "truncated": False, "error": "review.diff_unavailable"})

    def test_paths_additions_deletions_and_separate_hunks(self):
        unusual = 'space b/quote"é.txt'
        (self.repo / unusual).parent.mkdir()
        (self.repo / unusual).write_text("new\n")
        (self.repo / "mode.sh").unlink()
        self.head = self.commit("first\n" + "same\n" * 20 + "last\n")
        self.view["proof"]["candidate_revision"] = self.head
        diff = self.call("browser")[1]["diff"]
        files = {file["path"]: file["hunks"] for file in diff["files"]}
        self.assertIn(unusual, files)
        self.assertEqual(files[unusual][0]["lines"], [{"kind": "added", "text": "new", "head": 1}])
        self.assertTrue(all(line["head"] is None for line in files["mode.sh"][0]["lines"]))
        self.base = self.head
        self.head = self.commit("changed first\n" + "same\n" * 20 + "changed last\n")
        diff = review.candidate_diff(self.repo, self.base, self.head)
        self.assertEqual(len(diff["files"][0]["hunks"]), 2)
        self.assertEqual(diff["files"][0]["hunks"][1]["lines"][-1]["head"], 22)

    def test_real_route_payloads_drive_socket_free_browser_tests(self):
        run_browser_tests(self)


class BuildPageReviewSectionTest(ReviewHTTPFixture):
    def test_build_detail_markup_contains_every_review_mount_target(self):
        from tests import test_work_entry

        markup = test_work_entry.render_js(
            'console.log(JSON.stringify(buildDetailMarkup(normalizeBuildDetail('
            + json.dumps({"id": "build-1", "title": "Review candidate", "proof": self.view["proof"]})
            + '))));')
        for element_id in ("build-review", "review-diff", "review-drafts", "review-threads", "review-status"):
            self.assertIn(f'id="{element_id}"', markup)
        self.assertIn('<h2 id="review-title">Review</h2>', markup)

    def test_selection_opens_a_draft_for_the_path_and_line_range(self):
        run_browser_tests(self, selection_only=True)


if __name__ == "__main__":
    unittest.main()
