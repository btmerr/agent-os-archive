"""One line-review round through the real Build review routes (roadmap C06).

Build A and its revision Build B share one planning Conversation on a
disposable PostgreSQL workspace and state root. Each Build's candidate is a
real commit in a disposable git repository, a real MissionService and
BuildProduct read both Builds, and the owner and the coding agent act only
through the registered /api/v1 and /api/agent/v1 review routes. Neither
BuildProduct nor the native reply Job acceptance is replaced.
"""

from __future__ import annotations

from types import SimpleNamespace
import uuid
from urllib.parse import urlsplit

from agentos import gate_reissue, review_threads as review, server
from agentos.ids import utc_now
from agentos.storage.job_views import JobViews
from tests.factories import NativeGraphCase
from tests.test_owner_effort import FakeRequest
from tests.test_review_threads import git

OWNER, AGENT = "owner@example.com", "codex"
SLUG = "acme/app"


class ReviewRoundNativeTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state = self.configure_native_state()
        self.service = self.make_service()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.base = self.commit("def a():\n    return 1\n\ndef b():\n    return 2\n")
        self.head_a = self.commit("def a():\n    return 1\n\ndef b():\n    return 3\n")
        self.conversation = self.graph.put_node("Conversation", {"engine": "codex"}, {"creator": "fixture"})

    def commit(self, text):
        (self.repo / "app.py").write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "candidate")
        return git(self.repo, "rev-parse", "HEAD")

    def build(self, mission_id, head, *, verification=None):
        """A Build proposed by the planning Conversation whose Run committed ``head``."""
        goal = "Make b return the reviewed value"
        self.workflow.create(self.graph.scope, self.graph.project, mission_id=mission_id, goal=goal,
                             key=mission_id, conversation_id=self.conversation.id, mission_payload={
                                 "goal": goal, "engine": "codex",
                                 "repository": {"root": str(self.repo), "slug": SLUG, "base_commit": self.base}})
        run = self.graph.put_node("Run", {"engine": "codex", "allocation": {}}, {"creator": "fixture"})
        self.graph.put_edge(mission_id, run.id, "executed_as")
        committed = self.graph.put_node("Event", {"kind": "harness.committed", "head": head, "at": utc_now()},
                                        {"creator": "fixture"})
        self.graph.put_edge(run.id, committed.id, "produced")
        if verification is not None:
            evidence = self.graph.put_node("Evidence", verification, {"creator": "fixture"})
            self.graph.put_edge(run.id, evidence.id, "produced")
        self.advance(mission_id, ("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"), run_id=run.id)
        return run

    def call(self, surface, build, *, body=None, suffix="", query="", owner=True, resource="review-threads"):
        """Dispatch one request through the server's route table as the owner's browser or the agent."""
        agent = surface == "agent"
        command = "GET" if body is None else "POST"
        actor = AGENT if agent else OWNER
        request = FakeRequest(command, body=body, actor=actor, browser_actor=OWNER,
                              principal=SimpleNamespace(principal_id=actor, owner=owner))
        request._native_browser_owner = owner
        request._agent_principal = request._post_ctx.principal
        path = ("/api/agent/v1" if agent else "/api/v1") + f"/builds/{build}/{resource}{suffix}"
        dispatch = server._dispatch_get_route if command == "GET" else server._dispatch_post_route
        self.assertTrue(dispatch(request, self.service, urlsplit(path + query),
                                 server._AUTH_AGENT if agent else server._AUTH_BROWSER))
        if agent and command == "POST":
            request._send_json.assert_not_called()
            return request._post_ctx.result_status, request._post_ctx.result
        response = request._send_json.call_args
        return response.kwargs.get("status", 200), response.args[0]

    def listed(self, build, **kwargs):
        status, listing = self.call("browser", build, **kwargs)
        self.assertEqual(status, 200, listing)
        return listing

    def mark(self, surface, build, thread, state, head, *, owner=True):
        return self.call(surface, build, suffix=f"/{thread}/mark", body={"state": state, "head": head},
                         owner=owner)

    def send(self, build):
        status, sent = self.call("browser", build, resource="review-feedback", body={})
        self.assertEqual(status, 200, sent)
        return sent

    def test_one_review_round_from_first_comment_to_owner_resolution_on_a_revised_build(self):
        run_a = self.build("build-a", self.head_a)

        # The owner comments on lines of Build A's candidate.
        status, made = self.call("browser", "build-a", body={
            "path": "app.py", "start": 4, "end": 5, "body": "b should return 4", "request_id": uuid.uuid4().hex})
        self.assertEqual(status, 200, made)
        thread = made["thread"]
        self.assertEqual((made["author"], made["repository"], made["base"], made["head"], made["path"],
                          made["start"], made["end"]), (OWNER, SLUG, self.base, self.head_a, "app.py", 4, 5))
        listing = self.listed("build-a")
        self.assertEqual(listing["head"], self.head_a)
        [row] = listing["threads"]
        self.assertEqual((row["thread"], row["state"], row["path"], row["start"], row["end"], row["edit"]),
                         (thread, "open", "app.py", 4, 5, None))
        self.assertEqual([file["path"] for file in listing["diff"]["files"]], ["app.py"])

        # Sending the feedback queues one native revision reply on A's planning Conversation.
        sent = self.send("build-a")
        self.assertEqual((sent["head"], sent["threads"], sent["text"], sent["already_sent"]),
                         (self.head_a, [thread], "app.py:4-5: b should return 4", 0))
        self.assertTrue(sent["revision"])
        job = JobViews(self.graph, self.graph.blobs).read(sent["revision"])
        self.assertEqual((job["kind"], job["status"]), ("reply", "queued"))
        self.assertEqual(job["association"], {"type": "conversation", "id": self.conversation.id})
        self.assertEqual((job["request"]["conversation_id"], job["request"]["actor"]),
                         (self.conversation.id, gate_reissue.ACTOR))
        self.assertTrue(job["request"]["message"].endswith(sent["text"]), job["request"]["message"])
        self.assertIn(self.head_a, job["request"]["message"])
        [marker] = self.graph.produced_events(run_a.id, kind=review.REVISION_REQUESTED)
        self.assertEqual({key: marker.payload[key] for key in ("mission_id", "head", "threads", "job_id")},
                         {"mission_id": "build-a", "head": self.head_a, "threads": [thread],
                          "job_id": sent["revision"]})
        again = self.send("build-a")
        self.assertEqual((again["threads"], again["already_sent"], again["revision"]), ([], 1, None))
        self.assertEqual(len(self.graph.produced_events(run_a.id, kind=review.REVISION_REQUESTED)), 1)

        # Revised Build B on the same Conversation changes the commented lines and records verification.
        head_b = self.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
        self.build("build-b", head_b, verification={
            "kind": "verification", "passed": True, "head_commit": head_b,
            "observations": [{"argv": ["python3", "-m", "unittest"], "exit_code": 0}]})

        # The agent reports it addressed; only the owner may resolve. The revision
        # rewrote the anchored lines, which the mark outranks.
        self.assertEqual([row["state"] for row in self.listed("build-b")["threads"]], ["outdated"])
        status, marked = self.mark("agent", "build-b", thread, "addressed", head_b, owner=False)
        self.assertEqual((status, marked["event"], marked["actor"], marked["head"]),
                         (200, "addressed", AGENT, head_b))
        before = (self.state / review.STORE).read_bytes()
        status, refused = self.mark("agent", "build-b", thread, "resolved", head_b, owner=False)
        self.assertEqual((status, refused["error"]), (403, "review.owner_required"))
        self.assertEqual((self.state / review.STORE).read_bytes(), before)

        # On B the thread reads addressed at its original anchor, with the edit and B's checks only.
        listing = self.listed("build-b")
        self.assertEqual(listing["head"], head_b)
        [row] = listing["threads"]
        self.assertEqual((row["thread"], row["state"], row["path"], row["start"], row["end"], row["commented_on"],
                          row["anchor"], row["checked_at_head"]),
                         (thread, "addressed", "app.py", 4, 5, self.head_a, made["anchor"], head_b))
        self.assertIn("+    return 4", row["edit"].splitlines())
        self.assertIn("-    return 3", row["edit"].splitlines())
        self.assertEqual(row["checks_status"], "fresh")
        [check] = row["checks"]
        self.assertEqual((check["passed"], check["commands"], check["head_commit"]), (True, 1, head_b))
        older = self.listed("build-b", query=f"?head={self.head_a}")
        self.assertEqual([(row["checks"], row["checks_status"]) for row in older["threads"]], [([], "missing")])
        self.assertEqual([(row["checks"], row["checks_status"]) for row in self.listed("build-a")["threads"]],
                         [([], "missing")])

        # The owner resolves on B; a later send at B's head sends nothing.
        status, resolved = self.mark("browser", "build-b", thread, "resolved", head_b)
        self.assertEqual((status, resolved["event"], resolved["actor"]), (200, "resolved", OWNER))
        self.assertEqual([row["state"] for row in self.listed("build-b")["threads"]], ["resolved"])
        later = self.send("build-b")
        self.assertEqual((later["head"], later["threads"], later["text"], later["revision"]),
                         (head_b, [], "", None))
