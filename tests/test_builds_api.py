"""Build projection and product-action HTTP contracts."""

from contextlib import ExitStack
import json
import copy
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos.build_product import (
    BUILDING, COULD_NOT_FINISH, FINISHED, NEEDS_YOU, READY_TO_REVIEW,
    STOPPED, BuildProduct, product_state, project_build_summary,
)
from agentos.ids import ulid
from agentos.oracle.transport import OracleTurn
from agentos.product_copy import consumer_title
from agentos.server import TS_LOGIN_HEADER, make_handler
from agentos.repositories import RepositoryError, RepositoryRegistry
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import COMMAND, ObservedEvent, WorkflowCommand, trigger_kind
from tests.factories import NativeGraphCase, make_service
from tests.native_case import NativeCase
from tools.postgres_rehearsal import scoped_identity

ROOT = Path(__file__).resolve().parents[1]
BROWSER_LOGIN = "fixture-owner@example.test"


#: The workflow steps that bring a new Build to each state.
STEPS = {
    "SPEC_READY": (),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "DRAFT_READY": (("APPROVED", "approve"), ("RUNNING", "launch"),
                    ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                    ("DRAFT_READY", "delivered")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
               ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
    "CANCELLED": (("CANCELLED", "cancel"),),
}


class BuildFixture:
    """Builds on the native store. A native mission row records its own write
    time, so creation order is list order: create the older Build first."""

    def add_mission(self, goal="A useful result", state="RUNNING", *,
                    run_id=None, payload=None):
        mission_id = ulid()
        body = payload if payload is not None else {
            "goal": goal,
            "repository": {"root": "/repos/widget", "slug": "acme/widget"},
            "engine": "codex",
        }
        self.workflow.create(self.scope, self.project, mission_id=mission_id,
                             goal=goal, key=mission_id, mission_payload=body)
        for version, (target, trigger) in enumerate(STEPS[state]):
            request = (WorkflowCommand if trigger_kind(trigger) == COMMAND
                       else ObservedEvent)
            self.workflow.apply(self.scope, self.project, request(
                mission_id=mission_id, to_state=target, trigger=trigger,
                expected_version=version, run_id=run_id),
                key=f"{mission_id}:{version}")
        return self.graph.require(mission_id)

    def add_decision(self, mission):
        decision = self.graph.put_node("Decision", {
            "title": "Choose the launch scope",
            "question": "Which scope should continue?",
            "why_now": "The implementation needs one boundary.",
            "options": ["small", "large"],
            "default": "small",
        }, {"creator": "test"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        return decision


class BuildProductTest(BuildFixture, NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.product = BuildProduct(self.service)

    def assert_acceptance_presentation(self, view, expected):
        from tests.test_work_entry import render_js
        self.assertEqual(view["intent_trace"]["owner_acceptance"]["status"], expected)
        if view["outcome_receipt"]:
            accepted = next(row for row in view["outcome_receipt"]["proof_levels"] if row["key"] == "accepted")
            self.assertEqual(accepted["status"], expected)
            self.assertEqual(view["proof"]["outcome_receipt"], view["outcome_receipt"])
        html = render_js("console.log(JSON.stringify(buildDetailMarkup(normalizeBuildDetail("
                         + json.dumps(view) + "))));")
        label = {"confirmed": "Reached", "failed": "Not reached — failed",
                 "not_recorded": "Not reached — not recorded"}[expected]
        self.assertIn(f'<span>Owner acceptance</span><strong>{label}</strong>', html)
        self.assertIn(f'<strong>Owner acceptance</strong> · {label}', html)
        if expected in {"confirmed", "failed"} or view["intent_trace"]["status"] == "superseded":
            self.assertNotIn('id="confirm-build-result"', html)

    def test_acceptance_uses_current_canonical_run_and_candidate_binding(self):
        for case in ("missing", "current", "stale_run", "stale_head", "stale_manifest", "superseded"):
            with self.subTest(case=case):
                run = self.graph.put_node("Run", {"engine": "codex", "candidate_head": "a" * 40,
                    "manifest_digest": "sha256:current"}, {"creator": "test"})
                mission = self.add_mission("Exact result " + case,
                    state="DRAFT_READY" if case == "superseded" else "MERGED", run_id=run.id)
                self.graph.put_edge(mission.id, run.id, "executed_as")
                detail = self.service.show(mission.id)
                certificate = detail["outcome_receipt"]["completion_certificate"]
                binding = dict(certificate["candidate_binding"])
                self.assertEqual(binding["candidate_head"], "a" * 40)
                if case != "missing":
                    from agentos.result_acceptance import view as acceptance_view
                    payload = {"kind": "outcome.accepted", "run_id": run.id, "binding": binding,
                        "result_digest": acceptance_view(mission, detail["outcome_receipt"])["result_digest"],
                        "owner_observed": True, "observer": "owner", "passed": True}
                    if case == "stale_run":
                        payload["run_id"] = "earlier-run"
                    elif case == "stale_head":
                        binding["candidate_head"] = "b" * 40
                    elif case == "stale_manifest":
                        binding["manifest_digest"] = "sha256:earlier"
                    event = self.graph.put_node("Event", payload, {"creator": "fixture-owner"})
                    self.graph.put_edge(mission.id, event.id, "produced")
                if case == "superseded":
                    successor = self.add_mission("Replacement result", state="SPEC_READY")
                    self.service.cancel(mission.id, superseded_by=successor.id, reason={"tag": "owner_pivot"})
                events_before = list(self.graph.nodes_of_type("Event"))
                view = self.product.get(mission.id)
                self.assert_acceptance_presentation(view, "confirmed" if case == "current" else "not_recorded")
                self.assertEqual(list(self.graph.nodes_of_type("Event")), events_before)

    def test_acceptance_defaults_absence_and_conflicts_share_one_projection(self):
        from agentos.intent_trace import project_intent_trace
        mission = self.add_mission("Canonical acceptance", state="MERGED")
        original = self.service.show(mission.id)
        cases = (("confirmed", "not_recorded", "confirmed"),
                 ("confirmed", None, "confirmed"), (None, None, "not_recorded"),
                 (None, "not_recorded", "not_recorded"), ("not_recorded", None, "not_recorded"),
                 (None, "confirmed", "not_recorded"), ("not_recorded", "confirmed", "not_recorded"),
                 ("failed", "confirmed", "failed"), ("confirmed", "failed", "failed"))
        for receipt_status, trace_status, expected in cases:
            with self.subTest(receipt=receipt_status, trace=trace_status):
                detail = copy.deepcopy(original)
                if receipt_status is None:
                    detail.pop("outcome_receipt", None)
                else:
                    detail["outcome_receipt"]["claims"]["owner_accepted"]["status"] = receipt_status
                trace = project_intent_trace(self.graph, mission.id, detail)
                if trace_status is None:
                    trace.pop("owner_acceptance")
                else:
                    trace["owner_acceptance"]["status"] = trace_status
                with mock.patch.object(self.service, "show", return_value=detail), mock.patch(
                        "agentos.build_product.project_intent_trace", return_value=trace):
                    self.assert_acceptance_presentation(self.product.get(mission.id), expected)

    def test_detail_message_is_recomputed_after_delivery_adjustments(self):
        from agentos.build_product import project_build_detail
        mission = self.add_mission("Deploy the widget site", state="MERGED")
        detail = copy.deepcopy(self.service.show(mission.id))
        detail["outcome_receipt"].pop("requested_delivery")
        projected = project_build_detail(detail)["message"]
        self.assertEqual(projected["completion_level"]["still_needed"], [])
        with mock.patch.object(self.service, "show", return_value=detail):
            view = self.product.get(mission.id)
        self.assertEqual(view["delivery_action"]["remaining"], ["deployed"])
        self.assertEqual(view["state"], READY_TO_REVIEW)
        message = view["message"]
        self.assertEqual(message["completion_level"]["level"], "merged")
        self.assertEqual(message["completion_level"]["still_needed"], ["deployed"])
        self.assertEqual(
            message["consequence"],
            "A result is ready for your review. Delivery does not finish until you act.")
        self.assertEqual(message["billed_party"]["slots"]["execution"],
                         "provider_allowance")

    def test_six_product_states_are_total(self):
        self.assertEqual(product_state({"state": "RUNNING"}), BUILDING)
        self.assertEqual(product_state(
            {"state": "RUNNING"}, open_decision={}), NEEDS_YOU)
        self.assertEqual(product_state(
            {"state": "DRAFT_READY"}), READY_TO_REVIEW)
        self.assertEqual(product_state(
            {"state": "FAILED"}), COULD_NOT_FINISH)
        self.assertEqual(product_state(
            {"state": "RUNNING", "merged": True}), FINISHED)
        self.assertEqual(product_state(
            {"state": "CANCELLED"}), STOPPED)

    def test_consumer_title_is_concise_while_detail_keeps_the_goal(self):
        idea_id = "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        goal = (
            "K3v2 — verification process lifecycle "
            f"(supersedes mission {idea_id}; kernel idea {idea_id})"
        )
        mission = self.add_mission(goal)
        summary = project_build_summary({
            "mission_id": mission.id, "goal": goal, "state": "RUNNING",
        })
        detail = self.product.get(mission.id)
        self.assertEqual(summary["title"], "K3v2 — verification process lifecycle")
        self.assertEqual(detail["title"], summary["title"])
        self.assertEqual(detail["goal"], goal)

    def test_consumer_title_edge_inputs_are_bounded_and_deterministic(self):
        first_id = "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        second_id = "01KYWZ4T6RGZJ4HP7QRSGQM8YP"
        self.assertEqual(
            consumer_title("", fallback="Build"), "Build")
        self.assertEqual(
            consumer_title("Réparer la navigation — 保持上下文", fallback="Build"),
            "Réparer la navigation — 保持上下文",
        )
        first = consumer_title(
            f"Stable title (kernel idea {first_id})", fallback="Build")
        second = consumer_title(
            f"Stable title (kernel idea {second_id})", fallback="Build")
        self.assertEqual(first, second)
        long = consumer_title("word " * 80, fallback="Build")
        self.assertLessEqual(len(long), 89)
        self.assertTrue(long.endswith("…"))
        self.assertEqual(long, consumer_title("word " * 80, fallback="Build"))

    def test_list_is_bounded_and_detail_action_requires_open_decision(self):
        older = self.add_mission("Older")
        newer = self.add_mission("Newer")
        decision = self.add_decision(newer)
        page = self.product.list(limit=1)
        self.assertEqual(page["pagination"]["limit"], 1)
        self.assertEqual(page["pagination"]["returned"], 1)
        self.assertEqual(page["builds"][0]["id"], newer.id)
        self.assertEqual(page["builds"][0]["state"], NEEDS_YOU)

        detail = self.product.get(newer.id)
        self.assertEqual(detail["intent_trace"]["mission_id"], newer.id)
        self.assertEqual(detail["intent_trace"]["status"], "incomplete")
        self.assertIn(
            "accepted success criteria",
            detail["intent_trace"]["missing_links"])
        self.assertEqual(detail["current_action"]["decision_id"], decision.id)
        self.assertEqual(detail["current_action"]["title"], "Review decision")
        self.assertNotIn("mission", detail["current_action"]["title"].lower())
        self.assertEqual(detail["operator"]["raw_state"], "RUNNING")
        self.assertNotIn("RUNNING", json.dumps(detail["chronology"]))
        self.assertIsNone(self.product.get(older.id)["current_action"])
        answer = self.graph.put_node(
            "Answer", {"choice": "small"}, {"creator": "test"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self.assertIsNone(self.product.get(newer.id)["current_action"])
        approval = self.graph.put_node("Decision", {
            "title": "Approve mission: Newer",
            "question": "Approve this exact specification?",
            "options": ["approve", "revise", "discard"],
        }, {"creator": "test"})
        self.graph.put_edge(approval.id, newer.id, "decides")
        action = self.product.get(newer.id)["current_action"]
        self.assertEqual(action["title"], "Review Build")
        self.assertEqual(action["question"], "Approve this exact specification?")

    def test_conflicting_draft_is_ready_with_a_shared_warning(self):
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        mission = self.add_mission(
            "Conflicting draft", state="DRAFT_READY", run_id=run.id)
        self.graph.put_edge(mission.id, run.id, "executed_as")
        pull_request = self.graph.put_node("PullRequest", {
            "number": 168,
            "url": "https://example.test/pull/168",
            "repository": "acme/widget",
            "head_branch": "agentos/conflict",
            "head_commit": "a" * 40,
        }, {"creator": "test"})
        self.graph.put_edge(run.id, pull_request.id, "delivered_as")
        self.service._event(run.id, "delivery.pull_request_observed", {
            "pull_request_state": "OPEN",
            "recorded_head": "a" * 40,
            "observed_head": "a" * 40,
            "mergeable": "CONFLICTING",
            "merge_state_status": "DIRTY",
            "readiness": "conflicting",
            "provenance": "github_read_only_observation",
            "observed_via": "gh",
            "read_only": True,
        })

        listed = next(
            build for build in self.product.list(limit=20)["builds"]
            if build["id"] == mission.id)
        detailed = self.product.get(mission.id)

        self.assertEqual(listed["state"], READY_TO_REVIEW)
        self.assertIn(
            "conflicts with its base branch", listed["state_detail"])
        self.assertEqual(detailed["state"], READY_TO_REVIEW)
        self.assertIn(
            "conflicts with its base branch", detailed["state_detail"])
        self.assertIsNone(detailed["current_action"])
        self.assertIsNone(detailed["result_action"])
        self.assertNotIn("action", detailed["recovery"])
        self.assertIn(
            "conflicts with its base branch",
            detailed["recovery"]["hint"])
        risk = next(
            stage for stage in detailed["proof_spine"]
            if stage["key"] == "unresolved_risk")
        self.assertEqual(risk["status"], "failed")

        self.service._event(run.id, "delivery.pull_request_observed", {
            "pull_request_state": "MERGED",
            "recorded_head": "a" * 40,
            "observed_head": "b" * 40,
            "mergeable": "UNKNOWN",
            "merge_state_status": "UNKNOWN",
            "readiness": "head_changed",
            "provenance": "github_read_only_observation",
            "observed_via": "gh",
            "read_only": True,
        })
        terminal_mismatch = self.product.get(mission.id)
        self.assertEqual(terminal_mismatch["state"], READY_TO_REVIEW)
        self.assertIn(
            "head changed after review",
            terminal_mismatch["state_detail"])
        self.assertIsNone(terminal_mismatch["result_action"])
        self.assertNotIn("action", terminal_mismatch["recovery"])

    def test_list_cursor_reaches_the_next_build_page(self):
        older = self.add_mission("Older page")
        newer = self.add_mission("Newer page")
        first = self.product.list(limit=1)
        second = self.product.list(
            limit=1, cursor=first["pagination"]["next_cursor"])
        self.assertEqual(first["builds"][0]["id"], newer.id)
        self.assertEqual(second["builds"][0]["id"], older.id)

    def test_list_closure_copy_requires_a_valid_current_run_receipt(self):
        cases = (
            ("Valid closure", "CLOSED", False, True, True, True),
            ("Wrong state", "OPEN", False, True, True, False),
            ("Merged receipt", "CLOSED", True, True, True, False),
            ("Stale run", "CLOSED", False, False, True, False),
            ("Unlinked receipt", "CLOSED", False, True, False, False),
        )
        expected_copy = (
            "The delivered pull request was closed without merging."
        )
        expected = {}
        for index, (
            goal, pull_request_state, merged, current_run, linked, is_closed,
        ) in enumerate(cases):
            run = self.graph.put_node(
                "Run", {"engine": "codex"}, {"creator": "test"})
            mission = self.add_mission(goal, state="CANCELLED", run_id=run.id, payload={
                "goal": goal,
                "repository": {
                    "root": "/repos/widget", "slug": "acme/widget",
                },
            })
            self.graph.put_edge(mission.id, run.id, "executed_as")
            receipt_run = run
            if not current_run:
                receipt_run = self.graph.put_node(
                    "Run", {"engine": "codex"}, {"creator": "test"})
                self.graph.put_edge(mission.id, receipt_run.id, "executed_as")
            receipt = self.graph.put_node("Receipt", {
                "effect": "pull_request_closed",
                "run": receipt_run.id,
                "pull_request_state": pull_request_state,
                "merged": merged,
            }, {"creator": "test"})
            if linked:
                pull_request = self.graph.put_node(
                    "PullRequest", {
                        "url": f"https://example.test/pr/{index}",
                    }, {"creator": "test"})
                self.graph.put_edge(
                    receipt_run.id, pull_request.id, "delivered_as")
                self.graph.put_edge(
                    receipt.id, pull_request.id, "receipt_of")
            expected[mission.id] = is_closed

        rows = {
            build["id"]: build
            for build in self.product.list(limit=20)["builds"]
            if build["id"] in expected
        }
        self.assertEqual(set(rows), set(expected))
        for mission_id, is_closed in expected.items():
            with self.subTest(mission_id=mission_id):
                self.assertEqual(
                    rows[mission_id]["state_detail"],
                    expected_copy if is_closed else "This Build was stopped.",
                )

    def test_supersession_outranks_a_valid_closure_receipt(self):
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        mission = self.add_mission("Superseded closure", state="DRAFT_READY", run_id=run.id, payload={
            "goal": "Superseded closure",
            "repository": {
                "root": "/repos/widget", "slug": "acme/widget",
            },
        })
        self.graph.put_edge(mission.id, run.id, "executed_as")
        pull_request = self.graph.put_node("PullRequest", {
            "url": "https://example.test/pr/superseded",
        }, {"creator": "test"})
        self.graph.put_edge(run.id, pull_request.id, "delivered_as")
        receipt = self.graph.put_node("Receipt", {
            "effect": "pull_request_closed",
            "run": run.id,
            "pull_request_state": "CLOSED",
            "merged": False,
        }, {"creator": "test"})
        self.graph.put_edge(receipt.id, pull_request.id, "receipt_of")
        successor = self.add_mission(
            "Superseding Build", state="SPEC_READY")
        self.service.cancel(
            mission.id, superseded_by=successor.id,
            reason={"tag": "owner_pivot"})

        page = self.product.list(limit=20)["builds"]
        # The superseded attempt folds under its in-page successor; it
        # leaves the top level but keeps its own truthful state and detail.
        self.assertNotIn(mission.id, [build["id"] for build in page])
        successor_row = next(
            build for build in page if build["id"] == successor.id)
        self.assertEqual(successor_row["lineage"]["count"], 1)
        listed = successor_row["lineage"]["builds"][0]
        self.assertEqual(listed["id"], mission.id)
        detailed = self.product.get(mission.id)

        self.assertEqual(listed["state"], STOPPED)
        self.assertEqual(listed["state_detail"], "This Build was stopped.")
        self.assertEqual(detailed["state"], STOPPED)
        self.assertEqual(detailed["state_detail"], "This Build was stopped.")

    def test_web_builds_list_requests_and_renders_older_pages(self):
        api = (ROOT / "agentos/web/work-api.js").read_text()
        web = (ROOT / "agentos/web/work.js").read_text()
        self.assertIn(
            "export function listBuilds({ limit, cursor } = {})", api)
        for behavior in (
            "Load older Builds",
            "listBuilds({ limit: BUILD_PAGE_SIZE, cursor })",
            'olderBuildsState = "error"',
            "restoreExpandedBuilds && buildItems.length",
        ):
            self.assertIn(behavior, web)


class PlanningClaimTest(NativeGraphCase):
    """A planning claim on the native planning-job queue; it reads no Build page.

    The native planner plans a queued Idea only inside a claimed planning-job
    attempt, so the job runs through the leased worker, as a served one does.
    """

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.jobs = ServiceJobs(self.service)
        self.addCleanup(self.jobs.close)

    def test_snapshot_failure_requeues_append_only_planning_claim(self):
        queued = self.service.queue_idea(
            "Plan from GitHub", "/repos/widget", "brian")
        job_id = self.jobs.submit(kind="plan_queued_idea", request={
            "idea_id": queued["id"], "engine": "codex",
            "managed_planning_source": True}, launch=False)
        job = self.jobs.store.get(self.scope, self.project, job_id)
        claimed = self.jobs.store.claim(
            self.scope, self.project, job_id, expected_version=job["version"])
        # The worker plans on a service bound to the attempt's graph, so the
        # engine checks are stubbed on the class rather than on self.service.
        with mock.patch.object(MissionService, "check_engine_mix",
                               return_value={}), \
                mock.patch.object(MissionService, "_planning_execution_engines",
                                  return_value={"codex"}), \
                mock.patch(
                    "agentos.repositories.RepositoryRegistry."
                    "prepare_planning_snapshot",
                    side_effect=RepositoryError("repository.fetch_failed")):
            with self.assertRaises(RepositoryError):
                self.jobs.worker.run_claimed(job_id, claimed)
        root, head, lifecycle = self.service.idea_lifecycle(queued["id"])
        self.assertEqual(root.id, queued["id"])
        self.assertEqual(head.payload["status"], "queued")
        self.assertEqual(len(lifecycle), 3)
        self.assertEqual(head.provenance["planning_job"], job_id)
        self.assertEqual(
            self.service.assert_idea_plannable(queued["id"]).id, head.id)


class BuildsHTTPTest(BuildFixture, NativeCase):
    """Build reads over loopback HTTP on the native store. The tests share
    one project and one server, as they shared one SQLite graph before."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._serve()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _serve(cls):
        cls._resources = ExitStack()
        cls.root = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        cls.scope, _reader, cls.project, _private = scoped_identity(
            cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, cls.scope, cls.project)
        cls.workflow = WorkflowStore(database)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(cls.root / "blobs"),
            host=IdentityAdmin(cls.admin).host(cls.scope.workspace, "builds HTTP fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = make_service(cls.graph, cls.root / "state", persistence=persistence)
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        cls.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        handler = make_handler(cls.service, cls.jobs, ts_identity=BROWSER_LOGIN, _build_identity={
                "commit": "a" * 40, "tree": "b" * 40, "exact": True,
                "expected_match": True, "reason": None}, **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls._resources.callback(cls.server.server_close)
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls._resources.callback(cls.thread.join)
        cls._resources.callback(cls.server.shutdown)

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh project the server never sees.
        pass

    login_headers = {TS_LOGIN_HEADER: BROWSER_LOGIN}

    def request(self, path, *, method="GET", body=None, headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            method=method,
            data=(json.dumps(body).encode() if body is not None else None),
            headers={**self.login_headers, **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                raw = response.read()
                content = response.headers.get("Content-Type", "")
                payload = (json.loads(raw) if "application/json" in content
                           else raw)
                return response.status, dict(response.headers), payload
        except urllib.error.HTTPError as error:
            with error:
                return (error.code, dict(error.headers),
                        json.loads(error.read()))

    def csrf(self):
        status, headers, _ = self.request("/work-preview")
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        return {
            "Cookie": cookie,
            "X-Agentos-Csrf": cookie.split("=", 1)[1],
            "Content-Type": "application/json",
        }

    def test_loopback_build_reads_and_errors(self):
        older = self.add_mission("Older HTTP Build")
        mission = self.add_mission("HTTP Build")
        status, _, page = self.request("/api/v1/builds?limit=1")
        self.assertEqual((status, page["builds"][0]["id"]), (200, mission.id))
        status, _, older_page = self.request(
            "/api/v1/builds?limit=1&cursor="
            + urllib.parse.quote(page["pagination"]["next_cursor"]))
        self.assertEqual((status, older_page["builds"][0]["id"]),
                         (200, older.id))
        status, _, detail = self.request(f"/api/v1/builds/{mission.id}")
        self.assertEqual((status, detail["id"]), (200, mission.id))
        status, _, missing = self.request("/api/v1/builds/missing")
        self.assertEqual((status, missing["error"]), (404, "build.not_found"))
        status, _, invalid = self.request("/api/v1/builds?limit=0")
        self.assertEqual(
            (status, invalid["error"]), (400, "build.limit_invalid"))

    def test_build_detail_carries_message_without_changing_existing_fields(self):
        for state in ("RUNNING", "MERGED"):
            with self.subTest(state=state):
                mission = self.add_mission(f"Message HTTP Build {state}", state=state)
                status, _, detail = self.request(f"/api/v1/builds/{mission.id}")
                self.assertEqual(status, 200)
                message = detail["message"]
                self.assertEqual(sorted(message), [
                    "billed_party", "completion_level", "consequence", "recovery"])
                self.assertTrue(message["consequence"])
                for field in ("completion_level", "billed_party", "recovery"):
                    self.assertTrue(message[field]["text"])
                self.assertEqual(message["billed_party"]["slots"], {
                    "planning": "unknown", "execution": "provider_allowance",
                    "review": "unknown"})
                self.assertEqual(message["recovery"]["next_action"], None)
                with mock.patch("agentos.build_product._build_message",
                                return_value={}):
                    without = json.loads(json.dumps(
                        BuildProduct(self.service).get(mission.id)))
                for field in ("state", "state_detail", "recovery", "outcome_receipt"):
                    self.assertEqual(detail[field], without[field], field)
                self.assertEqual(
                    detail["outcome_receipt"] is None, state == "RUNNING")

    def test_build_page_renders_the_served_message(self):
        from tests.test_build_product import (
            build_page_message_section, escape_build_html, render_build_pages)
        details = []
        for state in ("RUNNING", "MERGED"):
            mission = self.add_mission(f"Message page Build {state}", state=state)
            status, _, detail = self.request(f"/api/v1/builds/{mission.id}")
            self.assertEqual(status, 200)
            details.append(detail)
        for state, detail, page in zip(
                ("RUNNING", "MERGED"), details, render_build_pages(details)):
            with self.subTest(state=state):
                message = detail["message"]
                section = build_page_message_section(page)
                self.assertIsNotNone(section)
                self.assertIn("What this means", section)
                for text in (message["consequence"],
                             message["completion_level"]["text"],
                             message["billed_party"]["text"],
                             message["recovery"]["text"]):
                    self.assertTrue(text)
                    self.assertIn(f"<dd>{escape_build_html(text)}</dd>", section)

    def test_builds_api_carries_exact_closed_result_copy(self):
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        mission = self.add_mission("Closed HTTP Build", state="CANCELLED", run_id=run.id, payload={
            "goal": "Closed HTTP Build",
            "repository": {
                "root": "/repos/widget", "slug": "acme/widget",
            },
        })
        self.graph.put_edge(mission.id, run.id, "executed_as")
        receipt = self.graph.put_node("Receipt", {
            "effect": "pull_request_closed",
            "run": run.id,
            "pull_request_state": "CLOSED",
            "merged": False,
        }, {"creator": "test"})
        pull_request = self.graph.put_node("PullRequest", {
            "url": "https://example.test/pr/closed",
        }, {"creator": "test"})
        self.graph.put_edge(run.id, pull_request.id, "delivered_as")
        self.graph.put_edge(receipt.id, pull_request.id, "receipt_of")

        status, _, page = self.request("/api/v1/builds?limit=100")

        self.assertEqual(status, 200)
        row = next(
            build for build in page["builds"] if build["id"] == mission.id)
        self.assertEqual(row["state"], STOPPED)
        self.assertEqual(
            row["state_detail"],
            "The delivered pull request was closed without merging.",
        )
        status, _, invalid = self.request(
            "/api/v1/builds?limit=1&cursor=not-a-cursor")
        self.assertEqual(
            (status, invalid["error"]), (400, "build.limit_invalid"))

    def test_detail_exposes_canonical_specification_for_open_approval(self):
        specification = {
            "outcome": "Deliver the complete canonical specification.",
            "included_scope": ["projection", "rendering"],
            "excluded_scope": ["persistence"],
            "success_criteria": ["Every value remains ordered"],
            "writable_paths": ["agentos/build_product.py", "agentos/web/work.js"],
            "verification_commands": [
                ["python3", "-m", "unittest", "tests.test_build_product"],
                ["node", "--check", "agentos/web/work.js"],
            ],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 6,
                       "max_diff_lines": 1200},
        }
        mission = self.add_mission("Approval detail", state="SPEC_READY", payload={
            "goal": "Approval detail",
            "repository": {
                "root": "/repos/widget", "slug": "acme/widget",
                "base_commit": "base-canonical",
            },
            "engine": "codex",
            **specification,
        })
        decision = self.graph.put_node("Decision", {
            "title": "Approve?", "options": ["approve", "revise", "discard"],
            "mission_digest": mission.digest,
            "base_commit": "base-canonical",
        }, {"creator": "test"})
        self.graph.put_edge(decision.id, mission.id, "decides")

        status, _, detail = self.request(f"/api/v1/builds/{mission.id}")

        self.assertEqual(status, 200)
        self.assertEqual(detail["approval_specification"], {
            **specification,
            "proof_requirements": detail["specification"]["proof_requirements"],
            "approval_digest": mission.digest,
            "base_commit": "base-canonical",
            "complete": True,
            "problems": [],
        })
        self.assertEqual(detail["proof"]["base_commit"], "base-canonical")
        self.assertEqual(detail["proof"]["mission_digest"], mission.digest)
        self.assertEqual(detail["specification"]["outcome"],
                         specification["outcome"])
        self.assertEqual(
            [stage["title"] for stage in detail["proof_spine"]],
            ["Requested outcome", "Build specification", "Execution controls",
             "Verification", "Independent review", "Delivery", "Merge",
             "Deploy", "Unresolved risk"],
        )
        self.assertEqual(
            detail["proof_spine"][1]["summary"],
            "Awaiting approval for this digest-bound specification.",
        )
        self.assertEqual(
            detail["proof_spine"][2]["status"], "not_recorded")
        self.assertNotIn("evidence_refs", str(detail["proof_spine"]))

        answer = self.graph.put_node(
            "Answer", {
                "choice": "approve",
                "digest": mission.digest,
                "base_commit": "base-canonical",
            }, {"creator": "test"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        approval_event = self.graph.put_node(
            "Event", {
                "kind": "workflow.transition",
                "prior_state": "SPEC_READY",
                "state": "APPROVED",
                "trigger": "approve",
                "input_kind": "command",
            }, {"creator": "agentos"})
        self.graph.put_edge(mission.id, approval_event.id, "produced")
        status, _, approved = self.request(f"/api/v1/builds/{mission.id}")
        self.assertEqual(status, 200)
        self.assertEqual(
            approved["proof_spine"][1]["status"], "confirmed")
        self.assertEqual(
            approved["proof_spine"][1]["summary"],
            "Approved as the digest-bound specification.",
        )


class WorkHandleHTTPTest(BuildFixture, NativeCase):
    """The Work handle over loopback HTTP on the native planning-job queue.

    The server is BuildsHTTPTest's, with one project the tests share. Its
    jobs stay queued (launch is a stand-in) until a test claims and runs one
    through the leased worker. These tests never read a Build page.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._serve()
        except BaseException:
            cls.tearDownClass()
            raise
        cls.state_root = cls.root / "state"
        # Each request composes its own service and ServiceJobs, so the
        # engine mix and the job launch are stubbed on the classes for as
        # long as the server runs. Accepted jobs stay queued.
        for patcher in (
                mock.patch.object(MissionService, "check_engine_mix", return_value={
                    "planning": "codex", "execution": "codex", "review": "auto"}),
                mock.patch.object(ServiceJobs, "launch")):
            patcher.start()
            cls._resources.callback(patcher.stop)

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    _serve = BuildsHTTPTest.__dict__["_serve"]
    setUp = BuildsHTTPTest.setUp
    login_headers = BuildsHTTPTest.login_headers
    request = BuildsHTTPTest.request
    csrf = BuildsHTTPTest.csrf

    def test_loopback_handle_csrf_plan_existing_build_and_conflicts(self):
        created = self.service.queue_idea(
            "Plan this Work", "/repos/widget", "test")
        work_id = f"idea-{created['id']}"
        status, _, denied = self.request(
            f"/api/v1/work/{work_id}/handle", method="POST", body={})
        self.assertEqual((status, denied["error"]), (403, "csrf_required"))

        csrf = self.csrf()
        status, _, stale = self.request(
            f"/api/v1/work/{work_id}/handle", method="POST",
            body={}, headers=csrf)
        self.assertEqual(
            (status, stale["error"]), (409, "work.revision_conflict"))
        with mock.patch(
                "agentos.repositories.RepositoryRegistry."
                "has_managed_planning_source",
                return_value=False), mock.patch(
                "agentos.repositories.RepositoryRegistry."
                "prepare_planning_snapshot") as prepare:
            status, _, accepted = self.request(
                f"/api/v1/work/{work_id}/handle", method="POST",
                body={"revision_digest": created["digest"]}, headers=csrf)
        self.assertEqual(status, 202, accepted)
        self.assertEqual(accepted["work_id"], work_id)
        planning_job = self.jobs.get(accepted["job_id"])
        self.assertIsNotNone(planning_job)
        self.assertNotIn("planning_repo_root", planning_job["request"])
        self.assertFalse(planning_job["request"]["managed_planning_source"])
        prepare.assert_not_called()

        mission = self.add_mission("Existing Build")
        self.graph.put_edge(mission.id, created["id"], "derived_from")
        status, _, existing = self.request(
            f"/api/v1/work/{work_id}/handle", method="POST",
            body={}, headers=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(
            existing["build"]["build_id"], f"build-{mission.id}")

        status, _, conflict = self.request(
            f"/api/v1/work/build-{mission.id}/handle", method="POST",
            body={}, headers=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(
            conflict["build"]["build_id"], f"build-{mission.id}")

    def test_native_bearer_handle_keeps_revision_and_actor_boundaries(self):
        from agentos.storage.bearer import CredentialAdmin
        created = self.service.queue_idea(
            "Plan this native Work", "/repos/widget", "test")
        work_id = f"idea-{created['id']}"
        # The native store resolves only a pre-enrolled Agent API principal.
        identities = IdentityAdmin(self.admin)
        workspace = self.scope.workspace
        agent = identities.principal(
            workspace, identities.person(workspace, "native agent"),
            provider="legacy-agent-api", subject="native-agent")
        # Idea lifecycle reads need the whole workspace visible, as the
        # owner's is: a member of every project, including the private one.
        for row in self.admin.execute(
                "SELECT id FROM agentos.projects WHERE workspace_id=%s",
                (workspace,)).fetchall():
            identities.membership(workspace, row[0], agent, "writer")
        CredentialAdmin(self.admin, workspace).enroll(
            "native-agent", "test-native-token")
        status, _, unauthorized = self.request(
            f"/api/v1/work/{work_id}/handle", method="POST",
            body={"revision_digest": created["digest"]},
            headers={"Authorization": "Bearer wrong"})
        # The native server answers 401 only on /api/agent/v1 routes; a
        # refused bearer on a browser route is 403 (storage/http_contexts.py).
        self.assertEqual(
            (status, unauthorized["error"]), (403, "unauthorized"))

        with mock.patch(
                "agentos.repositories.RepositoryRegistry."
                "has_managed_planning_source",
                return_value=False):
            status, _, accepted = self.request(
                f"/api/v1/work/{work_id}/handle", method="POST",
                body={
                    "revision_digest": created["digest"],
                    "actor": "caller-controlled",
                },
                headers={
                    "Authorization": "Bearer test-native-token",
                    "Content-Type": "application/json",
                })
        self.assertEqual(status, 202, accepted)
        request = self.jobs.get(accepted["job_id"])["request"]
        self.assertEqual(request["idea_id"], created["id"])
        # The authenticated principal, never the caller-supplied actor.
        self.assertEqual(request["actor"], str(agent))

    def test_linked_slug_requests_managed_snapshot_without_sync_preparation(self):
        selected = self.root / "linked-selected"
        selected.mkdir()
        subprocess.run(["git", "init", "-q", selected], check=True)
        subprocess.run([
            "git", "-C", selected, "remote", "add", "origin",
            "ssh://git@github.com/acme/linked.git",
        ], check=True)
        from agentos.repositories import RepositoryRegistry
        registry = RepositoryRegistry(self.state_root)
        registry._save({"Acme/Linked": {
            "slug": "Acme/Linked",
            "root": str(self.root / "different-linked-checkout"),
            "source": "github", "status": "linked",
        }})
        listed = registry.list(discovered=[{
            "root": str(selected), "slug": "acme/linked",
        }])
        self.assertEqual(
            [row["slug"] for row in listed if row.get("slug")],
            ["acme/linked"],
        )
        created = self.service.queue_idea(
            "Plan linked Work", str(selected), "test")
        csrf = self.csrf()
        with mock.patch(
                "agentos.repositories.RepositoryRegistry."
                "prepare_planning_snapshot") as prepare:
            status, _, accepted = self.request(
                f"/api/v1/work/idea-{created['id']}/handle", method="POST",
                body={"revision_digest": created["digest"]}, headers=csrf)
        self.assertEqual(status, 202)
        request = self.jobs.get(accepted["job_id"])["request"]
        self.assertTrue(request["managed_planning_source"])
        prepare.assert_not_called()

    def test_unknown_managed_source_capability_fails_before_enqueue(self):
        selected = self.root / "unreadable-registry-selected"
        selected.mkdir()
        subprocess.run(["git", "init", "-q", selected], check=True)
        subprocess.run([
            "git", "-C", selected, "remote", "add", "origin",
            "https://github.com/acme/unknown.git",
        ], check=True)
        created = self.service.queue_idea(
            "Do not weaken planning", str(selected), "test")
        csrf = self.csrf()
        before = len(self.jobs.snapshot())
        registry_path = self.state_root / "repositories.json"
        RepositoryRegistry(self.state_root)._save({})
        original_registry = registry_path.read_bytes()
        registry_path.write_text("[]", encoding="utf-8")
        try:
            status, _, failure = self.request(
                f"/api/v1/work/idea-{created['id']}/handle", method="POST",
                body={"revision_digest": created["digest"]}, headers=csrf)
        finally:
            registry_path.write_bytes(original_registry)
        self.assertEqual(status, 503)
        self.assertEqual(failure["error"], "repository.registry_unreadable")
        self.assertEqual(len(self.jobs.snapshot()), before)

        original_registry = registry_path.read_bytes()
        registry_path.write_text(json.dumps({
            "version": 1,
            "repositories": {
                "acme/unknown": {
                    "slug": "acme/unknown",
                    "root": str(selected),
                    "source": "github",
                    "status": "linkd",
                },
            },
        }), encoding="utf-8")
        try:
            status, _, failure = self.request(
                f"/api/v1/work/idea-{created['id']}/handle", method="POST",
                body={"revision_digest": created["digest"]}, headers=csrf)
        finally:
            registry_path.write_bytes(original_registry)
        self.assertEqual(status, 503)
        self.assertEqual(failure["error"], "repository.registry_unreadable")
        self.assertEqual(len(self.jobs.snapshot()), before)

        with mock.patch(
                "agentos.repositories.subprocess.run",
                side_effect=subprocess.TimeoutExpired(
                    ["git", "config"], timeout=10)):
            status, _, failure = self.request(
                f"/api/v1/work/idea-{created['id']}/handle", method="POST",
                body={"revision_digest": created["digest"]}, headers=csrf)
        self.assertEqual(status, 503)
        self.assertEqual(
            failure["error"],
            "repository.planning_source_observation_failed",
        )
        self.assertEqual(len(self.jobs.snapshot()), before)

    def test_zz_graph_only_handle_runs_existing_local_planning_job(self):
        repository = self.root / "graph-only-repo"
        repository.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", repository],
                       check=True)
        subprocess.run(["git", "-C", repository, "config", "user.name", "t"],
                       check=True)
        subprocess.run(["git", "-C", repository, "config", "user.email", "t@t"],
                       check=True)
        (repository / "tracked").write_text("one\n")
        subprocess.run(["git", "-C", repository, "add", "tracked"], check=True)
        subprocess.run(["git", "-C", repository, "commit", "-qm", "one"],
                       check=True)
        created = self.service.queue_idea(
            "Plan graph-only Work", str(repository), "test")
        csrf = self.csrf()
        status, _, accepted = self.request(
            f"/api/v1/work/idea-{created['id']}/handle", method="POST",
            body={"revision_digest": created["digest"]}, headers=csrf)
        self.assertEqual(status, 202)
        job_id = accepted["job_id"]
        self.assertFalse(
            self.jobs.get(job_id)["request"]["managed_planning_source"])

        proposal = {"kind": "proposal", "text": "Ready.",
                    "requirements": [{"id": "R1", "text": "Plan the graph-only repository"}],
                    "mission": {
            "covers": ["R1"],
            "goal": "Plan the graph-only repository",
            "outcome": "Local planning remains available",
            "why": "Managed snapshots require a linked GitHub slug",
            "included_scope": ["local planning"],
            "excluded_scope": ["repository linking"],
            "writable_paths": ["tracked"],
            "verification_commands": [["git", "status", "--short"]],
            "network": False,
            "limits": {"timeout_seconds": 1800, "max_files": 1,
                       "max_diff_lines": 20},
            "delivery": {"title": "Plan locally"},
            "success_criteria": ["A Mission is proposed"],
            "risks": [], "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }}

        class Transport:
            engine_id = "codex"

            def run_turn(self, **_kwargs):
                return OracleTurn(
                    "codex", "thread", json.dumps(proposal), 5, "")

        prior_transports = self.service.transports
        prior_engines = self.service.engines
        try:
            # The worker plans on a service bound to the attempt's graph: it
            # copies these collaborators, and the engine choice is stubbed
            # on the class.
            self.service.transports = {"codex": Transport()}
            self.service.engines = {"codex": object()}
            job = self.jobs.store.get(self.scope, self.project, job_id)
            claimed = self.jobs.store.claim(
                self.scope, self.project, job_id, expected_version=job["version"])
            self.assertEqual(self.jobs.get(job_id)["status"], "running")
            with mock.patch.object(MissionService, "_planning_execution_engines",
                                   return_value={"codex"}):
                self.jobs._run(job_id, claimed)
        finally:
            self.service.transports = prior_transports
            self.service.engines = prior_engines
        finished = self.jobs.get(job_id)
        self.assertEqual(finished["status"], "done", finished.get("error"))
        self.assertEqual(finished["result"]["state"], "SPEC_READY")
        status, _, missing = self.request(
            "/api/v1/work/idea-missing/handle", method="POST",
            body={}, headers=csrf)
        self.assertEqual((status, missing["error"]), (404, "work.not_found"))

        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        status, _, conflict = self.request(
            f"/api/v1/work/conversation-{conversation.id}/handle",
            method="POST", body={}, headers=csrf)
        self.assertEqual(
            (status, conflict["error"]),
            (409, "work.handle_not_actionable"))


if __name__ == "__main__":
    unittest.main()
