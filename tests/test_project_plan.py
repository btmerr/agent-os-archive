"""A project is defined up front, or planned whole by the planner, and built as checked groups."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentos import brain_delegation, project_plan
from agentos.errors import ServiceError
from agentos.ids import ulid
from agentos.oracle.planner import PREAMBLE_TEMPLATE, Planner
from agentos.oracle.transport import OracleError
from agentos.storage.workflow import WorkflowStore
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


REQUIREMENTS = ["The command lists items", "The web page shows items",
                "The phone shows items", "Search finds an item by title"]
GROUPS = [
    {"title": "Item list core", "requirements": ["R1", "R4"], "depends_on": [], "text": "Core."},
    {"title": "Item screens", "requirements": ["R2", "R3"], "depends_on": [0], "text": ""},
]


class ProjectCheckTest(unittest.TestCase):
    def _findings(self, requirements, groups):
        with self.assertRaises(ServiceError) as caught:
            project_plan.check(requirements, groups)
        self.assertEqual(caught.exception.code, "project.invalid")
        return caught.exception.detail

    def test_every_requirement_belongs_to_exactly_one_group(self):
        findings = self._findings(REQUIREMENTS, [
            {"title": "A", "requirements": ["R1", "R2"]},
            {"title": "B", "requirements": ["R2", "R9"]}])
        self.assertIn("groups[1]: R2 is already in groups[0]", findings)
        self.assertIn("groups[1]: unknown requirement R9", findings)
        self.assertIn("requirements in no group: R3, R4", findings)

    def test_dependencies_point_only_at_earlier_groups(self):
        findings = self._findings(REQUIREMENTS, [
            {"title": "A", "requirements": ["R1", "R2"], "depends_on": [1]},
            {"title": "B", "requirements": ["R3", "R4"], "depends_on": [0]}])
        self.assertEqual(findings, ["groups[0]: depends_on must list earlier group indexes"])

    def test_a_group_stays_small_enough_for_a_few_builds(self):
        many = [f"behavior {index}" for index in range(10)]
        findings = self._findings(many, [{"title": "All", "requirements": [f"R{index}" for index in range(1, 11)]}])
        self.assertIn("groups[0]: 10 requirements, over 8; split it", findings)

    def test_a_valid_split_is_normalized(self):
        requirements, groups = project_plan.check(REQUIREMENTS, GROUPS)
        self.assertEqual([item["id"] for item in requirements], ["R1", "R2", "R3", "R4"])
        self.assertEqual(groups[1]["depends_on"], [0])


class QueueCase(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.queue = self.make_idea_queue(mission_row=lambda identity: None)
        self.service = SimpleNamespace(
            graph=self.graph, idea_queue=self.queue, queue_idea=self.queue.queue,
            retire_idea=lambda idea_id, reason, actor: self.queue.retire(idea_id, reason, actor=actor))


class CallerPlannedProjectTest(QueueCase):
    def setUp(self):
        super().setUp()
        self.result = project_plan.queue_project(
            self.service, brief="Item list everywhere\nShip it on every surface.",
            repo_root="/repo", actor="owner", requirements=REQUIREMENTS, groups=GROUPS)

    def test_children_are_queued_with_fixed_scope_and_exact_dependencies(self):
        first, second = self.result["children"]
        self.assertEqual(second["depends_on"], [first["idea_id"]])
        child = self.graph.require(second["idea_id"])
        self.assertEqual([item["id"] for item in child.payload["requirements"]], ["R2", "R3"])
        self.assertEqual(child.payload["parent_project"], self.result["project_id"])
        self.assertIn(f"## Dependencies\n{first['idea_id']}", child.payload["text"])
        self.assertEqual(brain_delegation.unparseable_dependency_entries(
            self.graph, child.payload["text"]), [])
        # No Idea-to-Idea edge: Work lists each child as its own item.
        self.assertEqual(self.graph.neighbors(child.id, edge_type="derived_from", direction="out"), [])

    def test_a_group_can_wait_for_an_idea_outside_the_project(self):
        outside = self.queue.queue("Shared prerequisite", "/repo", "owner")
        result = project_plan.queue_project(
            self.service, brief="Second project", repo_root="/repo", actor="owner",
            requirements=["one behavior"],
            groups=[{"title": "Only", "requirements": ["R1"], "after_ideas": [outside["id"]]}])
        child = self.graph.require(result["children"][0]["idea_id"])
        self.assertIn(f"## Dependencies\n{outside['id']}", child.payload["text"])
        self.assertEqual(result["children"][0]["depends_on"], [outside["id"]])

    def test_the_project_itself_is_never_planned_as_a_build(self):
        queued = {item["idea_id"] for item in self.queue.queued()}
        self.assertEqual(queued, {child["idea_id"] for child in self.result["children"]})
        head = self.queue.lifecycle(self.result["project_id"])[1]
        self.assertEqual(head.payload["status"], "project")
        self.assertEqual(head.payload["project_plan"]["source"], "caller")

    def test_progress_reports_every_requirement(self):
        progress = project_plan.progress(self.service, self.result["project_id"])
        self.assertEqual(progress["counts"], {"delivered": 0, "open": 4, "deferred": 0, "unknown": 0})
        self.assertEqual(sorted(row["id"] for row in progress["requirements"]), ["R1", "R2", "R3", "R4"])

    def test_closing_without_delivery_never_reads_as_delivered(self):
        first, second = self.result["children"]
        self.queue.defer_requirements(first["idea_id"], ["R1", "R4"], "moved to v2", "brain")
        self.assertIsNone(project_plan.close_parent(self.service, first["idea_id"]))
        self.queue.defer_requirements(second["idea_id"], ["R2", "R3"], "moved to v2", "brain")
        closed = project_plan.close_parent(self.service, second["idea_id"])
        self.assertEqual(closed["payload"]["status"], "retired")
        self.assertTrue(closed["payload"]["retirement_reason"].startswith("Closed: all 2 child Ideas retired"))
        self.assertIn("0 requirements delivered, 4 deferred", closed["payload"]["retirement_reason"])

    def test_a_failure_part_way_writes_nothing(self):
        before = {node.id for node in self.graph.iter_type("Idea")}
        calls = []
        real = self.queue.queue

        def failing(*args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                raise RuntimeError("disk full")
            return real(*args, **kwargs)
        self.queue.queue = failing
        with self.assertRaises(RuntimeError):
            project_plan.queue_project(self.service, brief="Another project", repo_root="/repo",
                                       actor="owner", requirements=REQUIREMENTS, groups=GROUPS)
        self.queue.queue = real
        self.assertEqual({node.id for node in self.graph.iter_type("Idea")}, before)

    def test_a_brief_alone_is_queued_for_the_planner(self):
        queued = project_plan.queue_project(self.service, brief="Plan this whole thing",
                                            repo_root="/repo", actor="owner")
        self.assertEqual(queued["status"], "queued_for_planning")
        head = self.queue.lifecycle(queued["project_id"])[1]
        self.assertEqual((head.payload["status"], head.payload["tags"]), ("queued", ["project"]))

    def test_an_unknown_project_is_not_found(self):
        with self.assertRaises(ServiceError) as raised:
            project_plan.progress(self.service, "01UNKNOWNPROJECT0000000000")
        self.assertEqual(raised.exception.code, "project.not_found")

    def test_requirements_without_groups_are_refused_not_dropped(self):
        before = {node.id for node in self.graph.iter_type("Idea")}
        with self.assertRaises(ServiceError) as raised:
            project_plan.queue_project(self.service, brief="Plan this whole thing", repo_root="/repo",
                                       actor="owner", requirements=REQUIREMENTS)
        self.assertEqual(raised.exception.code, "project.invalid")
        self.assertIn("groups", raised.exception.detail[0])
        self.assertEqual({node.id for node in self.graph.iter_type("Idea")}, before)


STATUS_REQUIREMENTS = [f"behavior {index}" for index in range(1, 14)]
#: (group title, requirement ids, depends_on); one scenario per group.
STATUS_GROUPS = [
    ("Item list core", ["R1", "R2", "R13"], []),
    ("Item screens", ["R3"], []),
    ("Item checks", ["R4"], []),
    ("Item search", ["R5"], []),
    ("Item phone", ["R6"], [1]),
    ("Item export", ["R7"], []),
    ("Item import", ["R8"], []),
    ("Item archive", ["R9"], []),
    ("Item sorting", ["R10"], []),
    ("Item filters", ["R11"], []),
    ("Item sharing", ["R12"], []),
]
LONG_REASON = "Moved to the next release because " + "the import format is undecided " * 10
#: Requirement -> (ledger status before this change, progress_status, exact detail).
STATUS_TABLE = {
    "R1": ("delivered", "done", "Delivered by Build Ship the item list core, merged 2026-11-05."),
    "R2": ("deferred", "deferred", "Moved to v2."),
    "R13": ("deferred", "deferred", " ".join(LONG_REASON.split())[:159] + "…"),
    "R3": ("open", "landing_next", "Draft PR #42 is waiting to land."),
    "R4": ("open", "in_progress", "Running checks, 12 min."),
    "R5": ("open", "needs_you", "Approve the item search Build"),
    "R6": ("open", "waiting", "Waits for Item screens."),
    "R7": ("open", "blocked", "Checks failed: 3 tests fail."),
    "R8": ("open", "not_started", "Queued."),
    "R9": ("unknown", "no_record", "Closed without a delivery record."),
    "R10": ("open", "in_progress", "Planning, 5 min."),
    "R11": ("open", "needs_you", "1. Which page lists the items?"),
    "R12": ("open", "blocked", "Planning failed: The planner did not answer in 10 minutes."),
}


#: Workflow steps from SPEC_READY to each Build state the fixture uses.
BUILD_PATHS = {
    "SPEC_READY": (),
    "CANCELLED": (("CANCELLED", "cancel"),),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "VERIFYING": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin")),
    "DRAFT_READY": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                    ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
               ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch")),
}


class RequirementFixture(NativeGraphCase):
    """Every requirement gets one server-owned status, one detail line and its Build."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.queue = self.service.idea_queue
        self.claims = {}
        queued = project_plan.queue_project(
            self.service, brief="Items everywhere\nEvery surface lists items.", repo_root="/repo",
            actor="owner", requirements=STATUS_REQUIREMENTS,
            groups=[{"title": title, "requirements": ids, "depends_on": depends}
                    for title, ids, depends in STATUS_GROUPS])
        self.project_id = queued["project_id"]
        self.child = {title: child["idea_id"] for (title, _, _), child
                      in zip(STATUS_GROUPS, queued["children"])}
        self.builds = self._fixtures()

    def _revise(self, title, **changes):
        head = self.queue.lifecycle(self.child[title])[1]
        revision = self.graph.put_node("Idea", {**dict(head.payload), **changes}, {"creator": "test"})
        self.graph.put_edge(revision.id, head.id, "supersedes")
        return revision

    def _conversation(self, title, **payload):
        conversation = self.graph.put_node("Conversation", {"engine": "claude", **payload},
                                           {"creator": "oracle"})
        self.graph.put_edge(conversation.id, self.child[title], "derived_from")
        return conversation

    def _planning_job(self, title, status):
        """The child's planning job: accepted and claimed (running), or finished (done)."""
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        jobs = JobStore(self.database, BlobStore(self.root / "blobs"))
        job_id = f"job-{title}"
        if job_id not in self.claims:
            jobs.accept(self.scope, self.project, job_id=job_id, kind="plan_queued_idea",
                        request={"idea_id": self.child[title]})
            self.claims[job_id] = jobs.claim(self.scope, self.project, job_id, expected_version=0)
        if status == "done":
            jobs.finish(self.scope, self.project, job_id, self.claims[job_id]["token"], result={})

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # WorkflowStore dates a mission row with clock_timestamp(), which the
        # runtime resolves through search_path agentos,pg_catalog. A
        # transaction that puts this schema first reads its own pinned time.
        cls.admin.execute("CREATE SCHEMA test_clock")
        cls.admin.execute("GRANT USAGE ON SCHEMA test_clock TO aos_runtime")
        cls.admin.execute("CREATE FUNCTION test_clock.clock_timestamp() RETURNS timestamptz LANGUAGE sql "
                          "AS $$ SELECT current_setting('test_clock.at')::timestamptz $$")

    @contextmanager
    def _stamped(self, at):
        """Stamp WorkflowStore transitions at ``at``: its Python clock and its row's database clock."""
        stamp = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        apply = WorkflowStore.apply_in_transaction

        def stamped(conn, *args):
            conn.execute("SELECT set_config('search_path','test_clock,agentos,pg_catalog',true),"
                         "set_config('test_clock.at',%s,true)", (stamp,))
            return apply(conn, *args)

        with patch("agentos.storage.workflow.utc_now", return_value=stamp), \
                patch.object(WorkflowStore, "apply_in_transaction", staticmethod(stamped)):
            yield

    def _build(self, title, state, covers, goal, *, minutes_ago=60, at=None, blocked_reason=None):
        # ULID ids keep the Builds in creation order, as the planner's are.
        mission = self.mission(ulid(), goal=goal, payload={"covers": covers})
        self.graph.put_edge(self._conversation(title).id, mission.id, "proposes")
        steps = BUILD_PATHS[state]
        if state == "FAILED":
            steps = (*steps, ("FAILED", "provider_failed", blocked_reason))
        if steps:
            with self._stamped(at or self.now - timedelta(minutes=minutes_ago)):
                self.advance(mission.id, *steps)
        return mission.id

    def _fixtures(self) -> dict:
        planning = self._revise("Item sorting", status="planning")
        self.now = datetime.fromisoformat(planning.created_at.replace("Z", "+00:00")) + timedelta(minutes=5)
        self._conversation("Item sorting", status="proposed")
        self._planning_job("Item sorting", "running")
        builds = {}
        builds["R1"] = self._build("Item list core", "MERGED", ["R1"], "Ship the item list core",
                                   at=datetime(2026, 11, 5, 9, 30, tzinfo=timezone.utc))
        self._revise("Item list core", status="retired", delivered_requirements=["R1"],
                     deferred_requirements=[{"id": "R2", "reason": "Moved to v2."},
                                            {"id": "R13", "reason": LONG_REASON}])
        self._revise("Item screens", status="planning")
        builds["R3"] = self._build("Item screens", "DRAFT_READY", ["R3"], "Show items on every screen")
        run = self.graph.put_node("Run", {"mission_id": builds["R3"]}, {"creator": "agentos"})
        self.graph.put_edge(builds["R3"], run.id, "executed_as")
        pull = self.graph.put_node("PullRequest", {"number": 42, "is_draft": True}, {"creator": "agentos"})
        self.graph.put_edge(run.id, pull.id, "delivered_as")
        self._revise("Item checks", status="planning")
        older = [self._build("Item checks", "CANCELLED", ["R4"], f"Check items, try {index}")
                 for index in range(1, 4)]
        builds["R4"] = self._build("Item checks", "VERIFYING", ["R4"], "Check items", minutes_ago=12)
        builds["Item checks"] = [builds["R4"], *reversed(older[1:])]
        self._revise("Item search", status="planning")
        builds["R5"] = self._build("Item search", "SPEC_READY", ["R5"], "Search items by title")
        decision = self.graph.put_node("Decision", {
            "title": "Approve the item search Build", "question": "Approve?",
            "options": ["approve", "revise"]}, {"creator": "oracle"})
        self.graph.put_edge(decision.id, builds["R5"], "decides")
        self._revise("Item export", status="planning")
        builds["R7"] = self._build("Item export", "FAILED", ["R7"], "Export items",
                                   blocked_reason="Checks failed: 3 tests fail.\nfull log follows")
        self._revise("Item archive", status="retired", retirement_reason="dropped")
        self._revise("Item filters", status="planning")
        self._conversation("Item filters", planning_interview={
            "question_batch": "1. Which page lists the items?\n2. May the list page scroll?"})
        self._conversation("Item sharing", status="failed", planning_failure={
            "code": "oracle.timeout", "detail": "The planner did not answer in 10 minutes."})
        self._revise("Item sharing", status="queued")
        return builds

    def _progress(self):
        return project_plan.progress(self.service, self.project_id, now=self.now)


class RequirementStatusTest(RequirementFixture):
    def test_a_build_event_costs_no_second_graph_read(self):
        event = self.graph.put_node("Event", {"kind": "workflow.transition", "mission": self.builds["R3"]},
                                    {"creator": "test"})
        self.graph.put_edge(self.builds["R3"], event.id, "produced")
        kinds = {node.id: node.type for kind in ("Event", "Decision", "Run")
                 for node in self.graph.iter_type(kind)}
        with patch.object(self.graph, "neighbors", wraps=self.graph.neighbors) as read:
            progress = self._progress()
        read_kinds = [kinds.get(call.args[0]) for call in read.call_args_list]
        self.assertNotIn("Event", read_kinds)
        # The pull request on a Run and the card on a Build still date the project.
        self.assertIn("Run", read_kinds)
        self.assertIn("Decision", read_kinds)
        pull = max(node.created_at for node in self.graph.iter_type("PullRequest"))
        self.assertGreaterEqual(progress["last_change_at"], pull)

    def test_one_snapshot_reads_each_node_once_however_long_the_chains(self):
        # 2026-11-25: every node and neighbor read was a transaction of its
        # own, 1,307 statements for this project, about 2,000 round trips,
        # repeated on every worker heartbeat.
        from tests.test_database_budgets import count, recorded_statements
        first = self._progress()
        with recorded_statements() as seen:
            self.assertEqual(self._progress(), first)
        self.assertEqual(count(seen, "require_access("), 1, seen)
        self.assertLess(len(seen), 200, seen)
        for title in ("Item checks", "Item phone"):
            for index in range(4):
                self._revise(title, text=f"Revision {index}")
            self._conversation(title, status="proposed")
        with recorded_statements() as grown:
            self._progress()
        # Longer revision chains and more conversations add no per-node reads.
        self.assertLessEqual(len(grown), len(seen) + 4, grown)
        self.assertEqual(count(grown, "WITH anchor"), count(seen, "WITH anchor"), grown)

    def test_each_requirement_reports_its_status_detail_and_build(self):
        progress = self._progress()
        rows = {row["id"]: row for row in progress["requirements"]}
        self.assertEqual(set(rows), set(STATUS_TABLE))
        self.assertEqual({row["progress_status"] for row in rows.values()},
                         set(project_plan.PROGRESS_STATUSES))
        for identity, (ledger, status, detail) in STATUS_TABLE.items():
            with self.subTest(requirement=identity, status=status):
                row = rows[identity]
                self.assertEqual(row["status"], ledger)
                self.assertEqual(row["progress_status"], status)
                self.assertEqual(row["detail"], detail)
                self.assertLessEqual(len(row["detail"]), project_plan.DETAIL_LIMIT)
                self.assertEqual(row["build_id"], self.builds.get(identity))

    def test_counts_and_ledger_statuses_are_unchanged(self):
        progress = self._progress()
        self.assertEqual(progress["counts"], {"delivered": 1, "open": 9, "deferred": 2, "unknown": 1})
        self.assertEqual({row["id"]: row["status"] for row in progress["requirements"]},
                         {identity: ledger for identity, (ledger, _, _) in STATUS_TABLE.items()})
        self.assertEqual({row["id"]: row["reason"] for row in progress["requirements"] if "reason" in row},
                         {"R2": "Moved to v2.", "R13": LONG_REASON})

    def test_each_child_lists_what_it_waits_for_and_its_latest_three_builds(self):
        children = {child["idea_id"]: child for child in self._progress()["children"]}
        self.assertEqual(children[self.child["Item phone"]]["waits_for"], [self.child["Item screens"]])
        for title, idea_id in self.child.items():
            if title != "Item phone":
                self.assertEqual(children[idea_id]["waits_for"], [], title)
        checks = children[self.child["Item checks"]]["builds"]
        self.assertEqual([build["build_id"] for build in checks], self.builds["Item checks"])
        self.assertEqual([build["state"] for build in checks], ["Building", "Stopped", "Stopped"])
        self.assertEqual(checks[0]["title"], "Check items")
        landing = children[self.child["Item screens"]]["builds"]
        self.assertEqual([(build["build_id"], build["state"]) for build in landing],
                         [(self.builds["R3"], "Ready to review")])
        self.assertEqual(children[self.child["Item search"]]["builds"][0]["state"], "Needs you")
        self.assertEqual(children[self.child["Item export"]]["builds"][0]["state"], "Couldn’t finish")
        self.assertEqual(children[self.child["Item import"]]["builds"], [])

    def test_planning_with_no_job_and_no_live_build_reads_as_stalled(self):
        # E20, 2026-11-08: a "planning" head whose job ended read "Planning, 6 h."
        self._planning_job("Item sorting", "done")
        row = next(row for row in self._progress()["requirements"] if row["id"] == "R10")
        self.assertEqual((row["progress_status"], row["detail"]),
                         ("blocked", "No planning job or Build is running; planning began 5 min ago."))

    def test_a_dependency_that_lands_stops_the_wait(self):
        self._revise("Item screens", status="retired", delivered_requirements=["R3"],
                     retirement_reason="Delivered: mission reached MERGED")
        progress = self._progress()
        phone = next(child for child in progress["children"] if child["idea_id"] == self.child["Item phone"])
        self.assertEqual(phone["waits_for"], [])
        row = next(row for row in progress["requirements"] if row["id"] == "R6")
        self.assertEqual((row["progress_status"], row["detail"]), ("not_started", "Queued."))

    def test_the_detail_read_is_bounded(self):
        bounds = self._progress()["bounds"]
        self.assertEqual(bounds, {"children": 40, "requirements": 40, "builds_per_child": 3,
                                  "truncated": False})


class SummaryProjectionTest(RequirementFixture):
    def _tailer(self, **options):
        tailer = project_plan.SummaryTailer(self.service, **options)
        self.addCleanup(tailer.close)
        return tailer

    def _project(self, title, *, closed=False):
        result = project_plan.queue_project(
            self.service, brief=title, repo_root="/other", actor="owner", requirements=["A behavior"],
            groups=[{"title": "One group", "requirements": ["R1"]}])
        if closed:
            child = result["children"][0]["idea_id"]
            self.service.defer_requirements(child, ["R1"], "Later", actor="owner")
            project_plan.close_parent(self.service, child)
        return result["project_id"]

    def _full_rows(self):
        """Independent aggregation: scan every project, never use summary or the store."""
        identities = {self.queue.lifecycle(node.id)[0].id
                      for node in self.graph.iter_type("Idea", tags=["project"])}
        expected = {}
        for identity in identities:
            full = project_plan.progress(self.service, identity)
            counts = dict.fromkeys(project_plan.PROGRESS_STATUSES, 0)
            for requirement in full["requirements"]:
                counts[requirement["progress_status"]] += 1
            active = {build["build_id"] for child in full["children"] for build in child["builds"]
                      if build["state"] in {"Building", "Needs you", "Ready to review"}}
            expected[identity] = {
                "project_id": identity, "title": full["title"], "repository": full["repository"],
                "status": "closed" if full["status"] == "retired" else "open", "counts": counts,
                "open_question_count": len([child for child in full["children"] if child["question"]]),
                "active_build_count": len(active), "last_change_at": full["last_change_at"]}
        return expected

    def _assert_current(self):
        actual = {row["project_id"]: row for row in project_plan.read_rows(self.service.state_root, 100)}
        self.assertEqual(actual, self._full_rows())

    def test_a_spent_budget_stops_the_pass_and_the_next_one_resumes(self):
        # 2026-11-14: one unbounded pass stalled the worker's Driver loop for
        # eleven minutes. With no budget left a pass follows one new fact,
        # saves its position there, and later passes catch up without loss.
        tailer = self._tailer(budget_seconds=0.0)
        tailer.tick()  # Sets the horizon at the newest existing fact.
        key = "graph:" + tailer.source
        self._project("First")
        self._project("Second", closed=True)
        positions = [tailer.store.position(key)]
        for _ in range(500):
            tailer.tick()
            positions.append(tailer.store.position(key))
            if positions[-1] == positions[-2]:
                break
        else:
            self.fail("the tailer never caught up")
        steps = [pair for pair in zip(positions, positions[1:-1])]
        self.assertGreater(len(steps), 2, "each pass should stop after one fact")
        self.assertTrue(all(after > before for before, after in steps))
        self._assert_current()

    def test_one_pass_reads_each_idea_chain_once(self):
        # 2026-11-25: each revision the walk reached read the whole chain
        # again, n squared queries, and the worker loop stalled for minutes.
        title = STATUS_GROUPS[0][0]
        for index in range(6):
            self._revise(title, text=f"Revision {index}")
        head = self.queue.lifecycle(self.child[title])[1]
        tailer = self._tailer()
        tailer.tick()  # Opens the store.
        original, calls = self.queue.lifecycle, []

        def counted(identity):
            calls.append(identity)
            return original(identity)
        with patch.object(self.queue, "lifecycle", counted):
            projects = tailer._projects(head)
        self.assertIn(self.project_id, projects)
        chains = {original(identity)[0].id for identity in calls}
        self.assertEqual(len(calls), len(chains), calls)

    def test_every_summary_value_and_private_store(self):
        tailer = self._tailer()
        tailer.tick()
        row, = project_plan.read_rows(self.service.state_root)
        self.assertEqual(row, {
            "project_id": self.project_id, "title": "Items everywhere",
            "repository": {"root": "/repo", "slug": "repo"}, "status": "open",
            "counts": {"done": 1, "landing_next": 1, "in_progress": 2, "needs_you": 2,
                       "waiting": 1, "blocked": 2, "not_started": 1, "deferred": 2, "no_record": 1},
            "open_question_count": 2, "active_build_count": 3,
            "last_change_at": max(node.created_at for node in self.graph.iter_type("Idea"))})
        self.assertEqual(tailer.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(tailer.store.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self._assert_current()

    def test_incremental_batches_and_ownership_match_full_recomputation(self):
        closed = self._project("Closed project", closed=True)
        other = self._project("Unchanged project")
        tailer = self._tailer(batch=3)
        tailer.tick()
        # Replay fixture history in small real graph batches, including the
        # retried, failed and merged Builds and superseded/deferred children.
        key = "graph:" + tailer.source
        tailer.store.save([], {key: ""})
        with patch("agentos.progress_activity._read", wraps=__import__(
                "agentos.progress_activity", fromlist=["_read"])._read) as read:
            while True:
                before = tailer.store.position(key)
                tailer.tick()
                self._assert_current()
                if tailer.store.position(key) == before:
                    break
            self.assertTrue(all(call.kwargs["limit"] == 3 for call in read.call_args_list))
        conn = tailer.store.conn
        conn.executescript("""
            CREATE TEMP TABLE writes(project_id TEXT);
            CREATE TEMP TRIGGER summary_write AFTER UPDATE ON summaries
                BEGIN INSERT INTO writes VALUES(new.project_id); END;
        """)

        def changed(action, expected):
            conn.execute("DELETE FROM writes")
            action()
            tailer.tick()
            self.assertEqual([row[0] for row in conn.execute("SELECT project_id FROM writes")], expected)
            self._assert_current()

        changed(lambda: self._revise("Item import", text="An updated child Idea"), [self.project_id])
        changed(lambda: self.service.defer_requirements(
            self.child["Item import"], ["R8"], "Next release", actor="owner"), [self.project_id])
        # A retry introduces both a Build and Conversation; the row is written once.
        tailer.batch = 200
        builds = []
        changed(lambda: builds.append(self._build(
            "Item checks", "RUNNING", ["R4"], "Retry the checks")), [self.project_id])
        decision = []

        def ask():
            node = self.graph.put_node("Decision", {"title": "Which checks?", "options": ["all"]},
                                       {"creator": "owner"})
            self.graph.put_edge(node.id, builds[0], "decides")
            decision.append(node)
        changed(ask, [self.project_id])

        def answer():
            node = self.graph.put_node("Answer", {"choice": "all", "approver": "owner"},
                                       {"creator": "owner"})
            self.graph.put_edge(node.id, decision[0].id, "answers")
        changed(answer, [self.project_id])

        def fail():
            self.advance(builds[0], ("FAILED", "provider_failed"))
            node = self.graph.put_node("Event", {"kind": "workflow.transition", "mission": builds[0],
                                                  "state": "FAILED"}, {"creator": "test"})
            self.graph.put_edge(builds[0], node.id, "produced")
        changed(fail, [self.project_id])
        changed(lambda: self.queue.queue("Outside all projects", "/repo", "owner"), [])
        changed(lambda: self.graph.put_node("Event", {"kind": "unrelated.fact"}, {"creator": "test"}), [])
        self.assertEqual(self._full_rows()[closed]["status"], "closed")
        self.assertEqual(self._full_rows()[other]["counts"]["not_started"], 1)

    def test_backfill_is_bounded_resumable_and_skips_existing_rows(self):
        identities = {self.project_id, *(self._project(f"Project {index}", closed=index == 0)
                                         for index in range(7))}
        tailer = self._tailer(backfill_batch=2)
        previous = set()
        for _ in range(30):
            result = tailer.tick()
            current = {row["project_id"] for row in project_plan.read_rows(self.service.state_root, 100)}
            self.assertLessEqual(len(current - previous), 2)
            self.assertLessEqual(result["backfilled"], 2)
            previous = current
            if current == identities:
                break
            # Simulate a worker restart: both positions survive reopening.
            tailer.close()
        self.assertEqual(previous, identities)
        self._assert_current()
        self.assertEqual(tailer.tick()["updated"], 0)

    def test_external_dependency_changes_refresh_only_the_waiting_project(self):
        outside = self.queue.queue("Shared prerequisite", "/repo", "owner")["id"]
        waiting = project_plan.queue_project(
            self.service, brief="Waiting project", repo_root="/repo", actor="owner", requirements=["Works"],
            groups=[{"title": "One group", "requirements": ["R1"], "after_ideas": [outside]}])["project_id"]
        tailer = self._tailer()
        tailer.tick()
        self.assertEqual(self._full_rows()[waiting]["counts"]["waiting"], 1)
        self.service.retire_idea(outside, "Delivered: mission reached MERGED", actor="owner")
        with patch.object(project_plan, "progress", wraps=project_plan.progress) as compute:
            tailer.tick()
        self.assertEqual([call.args[1] for call in compute.call_args_list], [waiting])
        self.assertEqual(self._full_rows()[waiting]["counts"]["not_started"], 1)
        self._assert_current()

    def test_stored_reads_sort_page_and_never_read_children(self):
        self.assertEqual(project_plan.read_rows(self.service.state_root), [])
        older_closed = self._project("Older closed", closed=True)
        newer_open = self._project("Newest open")
        newest_closed = self._project("Newest closed", closed=True)
        self._tailer().tick()
        with patch.object(self.queue, "lifecycle", side_effect=AssertionError("child read")), \
                patch.object(self.graph, "get", side_effect=AssertionError("graph read")):
            first = project_plan.read_rows(self.service.state_root, 2)
            second = project_plan.read_rows(self.service.state_root, 2, first[-1]["project_id"])
            self.assertEqual([row["project_id"] for row in first + second],
                             [newer_open, self.project_id, newest_closed, older_closed])
            self.assertEqual(project_plan.read_rows(self.service.state_root, 2, second[-1]["project_id"]), [])
        self._assert_current()

    def test_failed_save_rolls_back_rows_and_both_positions(self):
        tailer = self._tailer()
        tailer.tick()
        rows = project_plan.read_rows(self.service.state_root)
        positions = list(tailer.store.conn.execute("SELECT * FROM positions ORDER BY source"))
        self._revise("Item import", text="Changed title")
        tailer.store.conn.execute("CREATE TRIGGER reject_position BEFORE UPDATE ON positions "
                                  "BEGIN SELECT RAISE(ABORT,'disk failure'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            tailer.tick()
        self.assertEqual(project_plan.read_rows(self.service.state_root), rows)
        self.assertEqual(list(tailer.store.conn.execute("SELECT * FROM positions ORDER BY source")), positions)
        tailer.store.conn.execute("DROP TRIGGER reject_position")
        tailer.tick()
        self._assert_current()

    def test_worker_heartbeat_owns_updating_and_server_never_calls_it(self):
        import ast
        from agentos import worker
        source = Path(worker.__file__).read_text()
        tree = ast.parse(source)
        loop = next(node for node in ast.walk(tree) if isinstance(node, ast.While)
                    and "stop.wait(heartbeat_interval)" in ast.unparse(node.test))
        self.assertIn("_tick_activity(summaries, 'project summaries')", ast.unparse(loop))
        self.assertIn("summaries = SummaryTailer.for_service(service)", source)
        server_source = Path(project_plan.__file__).with_name("server.py").read_text()
        self.assertNotIn("SummaryTailer", server_source)
        self.assertNotIn("SummaryStore", server_source)
        tailer = self._tailer()
        worker._tick_activity(tailer, "project summaries")
        self._assert_current()
        self.assertIsNone(project_plan.SummaryTailer.for_service(SimpleNamespace()))


class ProjectRouteTest(QueueCase):
    """GET /api/v1/projects/{id} is the browser twin of the Agent API route."""

    ROUTES = (("/api/agent/v1/projects/{}", "agent"), ("/api/v1/projects/{}", "browser"))

    def setUp(self):
        super().setUp()
        self.service.project_progress = lambda project_id: project_plan.progress(self.service, project_id)
        self.project_id = project_plan.queue_project(
            self.service, brief="Item list everywhere", repo_root="/repo", actor="owner",
            requirements=REQUIREMENTS, groups=GROUPS)["project_id"]

    def get(self, template, auth, project_id):
        from urllib.parse import urlsplit
        from agentos import server as server_module
        from tests.test_brain_trust import _RouteRequest
        path = template.format(project_id)
        request = _RouteRequest("GET", path)
        self.assertTrue(server_module._dispatch_get_route(
            request, self.service, urlsplit(path), getattr(server_module, f"_AUTH_{auth.upper()}")))
        return request.status, request.payload

    def test_both_routes_serve_the_same_project_detail(self):
        agent, browser = (self.get(path, auth, self.project_id) for path, auth in self.ROUTES)
        self.assertEqual(agent, browser)
        status, body = agent
        self.assertEqual(status, 200)
        self.assertEqual(body, project_plan.progress(self.service, self.project_id))
        self.assertEqual({row["progress_status"] for row in body["requirements"]},
                         {"not_started", "waiting"})

    def test_an_unknown_project_is_the_same_not_found_on_both_routes(self):
        agent, browser = (self.get(path, auth, "01UNKNOWNPROJECT0000000000") for path, auth in self.ROUTES)
        self.assertEqual(agent, browser)
        self.assertEqual(agent, (404, {"error": "not_found", "detail": "01UNKNOWNPROJECT0000000000",
                                       "service_code": "project.not_found"}))

    def test_the_browser_route_needs_browser_authority(self):
        from urllib.parse import urlsplit
        from agentos import server as server_module
        from tests.test_brain_trust import _RouteRequest
        path = f"/api/v1/projects/{self.project_id}"
        self.assertFalse(server_module._dispatch_get_route(
            _RouteRequest("GET", path), self.service, urlsplit(path), server_module._AUTH_AGENT))


class ProjectListRouteTest(NativeGraphCase):
    """GET /api/agent/v1/projects and its browser twin page the stored summary rows."""

    ROUTES = (("/api/agent/v1/projects", "agent"), ("/api/v1/projects", "browser"))
    FIELDS = {"project_id", "title", "repository", "status", "counts", "open_question_count",
              "active_build_count", "last_change_at"}

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.queue = self.service.idea_queue
        self.closed = set()
        for index in range(8):
            result = project_plan.queue_project(
                self.service, brief=f"Project {index}", repo_root=f"/repo{index % 2}", actor="owner",
                requirements=["A behavior", "Another behavior"],
                groups=[{"title": "One group", "requirements": ["R1", "R2"]}])
            if index in (1, 4, 6):
                child = result["children"][0]["idea_id"]
                self.service.defer_requirements(child, ["R1", "R2"], "Later", actor="owner")
                project_plan.close_parent(self.service, child)
                self.closed.add(result["project_id"])
        tailer = project_plan.SummaryTailer(self.service)
        self.addCleanup(tailer.close)
        tailer.tick()
        self.stored = {row["project_id"]: row for row in project_plan.read_rows(self.service.state_root, 100)}
        self.assertEqual(len(self.stored), 8)

    def get(self, path, auth="agent"):
        from urllib.parse import urlsplit
        from agentos import server as server_module
        from tests.test_brain_trust import _RouteRequest
        request = _RouteRequest("GET", path)
        self.assertTrue(server_module._dispatch_get_route(
            request, self.service, urlsplit(path), getattr(server_module, f"_AUTH_{auth.upper()}")))
        return request.status, request.payload

    def both(self, query=""):
        agent, browser = (self.get(path + query, auth) for path, auth in self.ROUTES)
        self.assertEqual(agent, browser)
        return agent

    def pages(self, limit):
        projects, cursor, sizes = [], None, []
        while True:
            status, body = self.both(f"?limit={limit}" + (f"&cursor={cursor}" if cursor else ""))
            self.assertEqual(status, 200)
            self.assertEqual(set(body), {"projects", "next_cursor"})
            sizes.append(len(body["projects"]))
            projects += body["projects"]
            cursor = body["next_cursor"]
            if cursor is None:
                return projects, sizes

    def test_both_routes_serve_the_same_stored_summaries(self):
        status, body = self.both()
        self.assertEqual(status, 200)
        self.assertIsNone(body["next_cursor"])
        self.assertEqual(len(body["projects"]), 8)
        for row in body["projects"]:
            with self.subTest(project=row["project_id"]):
                self.assertEqual(set(row), self.FIELDS)
                self.assertEqual(set(row["counts"]), set(project_plan.PROGRESS_STATUSES))
                self.assertEqual(row["status"], "closed" if row["project_id"] in self.closed else "open")
                self.assertEqual(row, project_plan.summary(project_plan.progress(self.service, row["project_id"])))
                self.assertEqual(row, self.stored[row["project_id"]])

    def test_paging_returns_each_project_once_open_first_then_newest_change(self):
        projects, sizes = self.pages(2)
        identities = [row["project_id"] for row in projects]
        self.assertEqual(sorted(identities), sorted(self.stored))
        self.assertEqual(len(identities), len(set(identities)))
        self.assertTrue(all(size <= 2 for size in sizes))
        self.assertEqual(sizes, [2, 2, 2, 2])
        self.assertEqual([row["status"] for row in projects], ["open"] * 5 + ["closed"] * 3)
        for status in ("open", "closed"):
            changes = [row["last_change_at"] for row in projects if row["status"] == status]
            self.assertEqual(changes, sorted(changes, reverse=True), status)
        expected = sorted(projects, key=lambda row: row["project_id"])
        expected.sort(key=lambda row: row["last_change_at"], reverse=True)
        expected.sort(key=lambda row: row["status"] == "closed")
        self.assertEqual(projects, expected)

    def test_limit_defaults_to_25_and_stops_at_50(self):
        store = project_plan.SummaryStore(self.service.state_root)
        self.addCleanup(store.close)
        store.save([{**self.stored[next(iter(self.stored))], "project_id": f"01SYNTHETIC{index:015d}",
                     "last_change_at": f"2020-01-01T00:00:{index:02d}Z"} for index in range(50)], {})
        status, body = self.both()
        self.assertEqual((status, len(body["projects"])), (200, 25))
        self.assertIsNotNone(body["next_cursor"])
        status, body = self.both("?limit=50")
        self.assertEqual((status, len(body["projects"])), (200, 50))
        projects, _ = self.pages(50)
        self.assertEqual(len(projects), 58)
        self.assertEqual(len({row["project_id"] for row in projects}), 58)

    def test_a_bad_limit_or_cursor_is_refused_on_both_routes(self):
        import base64
        shaped = base64.urlsafe_b64encode(b'["open","2026-01-01","x"]').decode()
        for query in ("?limit=0", "?limit=51", "?limit=abc", "?limit=2.5", "?limit=-1", "?limit=",
                      "?cursor=%%%", "?cursor=bm90LWpzb24", "?cursor=", f"?cursor={shaped}",
                      "?limit=2&cursor=W10"):
            with self.subTest(query=query):
                status, body = self.both(query)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"], "project.limit_invalid")

    def test_the_browser_route_needs_browser_authority(self):
        from urllib.parse import urlsplit
        from agentos import server as server_module
        from tests.test_brain_trust import _RouteRequest
        self.assertFalse(server_module._dispatch_get_route(
            _RouteRequest("GET", "/api/v1/projects"), self.service, urlsplit("/api/v1/projects"),
            server_module._AUTH_AGENT))

    def _statements(self, query):
        """SQL statements one page runs on the summary store, plus every
        transaction it opens on the graph's database."""
        import sqlite3
        statements, real = [], sqlite3.connect

        def traced(*args, **kwargs):
            conn = real(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn
        with patch.object(project_plan.sqlite3, "connect", traced), \
                patch.object(self.database, "transaction", wraps=self.database.transaction) as opened, \
                patch.object(self.database, "read_snapshot", wraps=self.database.read_snapshot) as snapshots:
            result = self.both(query)
        return result, len(statements) + opened.call_count + snapshots.call_count

    def _node_count(self):
        return self.admin.execute("SELECT COUNT(*) FROM agentos.graph_nodes WHERE workspace_id=%s",
                                  (self.scope.workspace,)).fetchone()[0]

    def test_page_statements_ignore_graph_history_and_never_read_children(self):
        cursor_query = f"?limit=2&cursor={self.both('?limit=2')[1]['next_cursor']}"
        before = [self._statements(query) for query in ("?limit=2", cursor_query)]
        history = self._node_count()
        for index in range(9 * history):
            self.graph.put_node("Event", {"kind": "unrelated.fact", "index": index}, {"creator": "test"})
        self.assertGreaterEqual(self._node_count(), 10 * history)
        after = [self._statements(query) for query in ("?limit=2", cursor_query)]
        self.assertEqual(after, before)
        self.assertTrue(all(count > 0 for _, count in after))
        failing = AssertionError("list read touched a child Idea or the graph")
        with patch.object(self.queue, "lifecycle", side_effect=failing), \
                patch.object(self.graph, "get", side_effect=failing), \
                patch.object(self.graph, "require", side_effect=failing), \
                patch.object(self.graph, "neighbors", side_effect=failing), \
                patch.object(self.graph, "iter_type", side_effect=failing), \
                patch.object(project_plan, "progress", side_effect=failing):
            projects, _ = self.pages(2)
            self.assertEqual(sorted(row["project_id"] for row in projects), sorted(self.stored))


class PlannerProjectTest(QueueCase):
    def setUp(self):
        super().setUp()
        queued = self.queue.queue("Item list everywhere", "/repo", "owner", tags=["project"])
        self.idea = self.graph.require(queued["id"])
        planning = self.graph.put_node("Idea", {**dict(self.idea.payload), "status": "planning"},
                                       {"creator": "agentos"})
        self.graph.put_edge(planning.id, self.idea.id, "supersedes")
        self.conversation = self.graph.put_node("Conversation", {
            "engine": "claude", "work_binding": {"work_id": f"idea-{self.idea.id}"}},
            {"creator": "oracle"})
        self.graph.put_edge(self.conversation.id, self.idea.id, "derived_from")
        self.planner = Planner.__new__(Planner)
        self.planner.graph = self.graph

    def _plan(self, groups, correction=None, payload=None):
        conversation = self.conversation if payload is None else SimpleNamespace(
            id=self.conversation.id, payload=payload)
        return self.planner._plan_project(conversation, {
            "kind": "project_plan", "text": "plan", "requirements": REQUIREMENTS, "groups": groups},
            idea=self.idea, correction=correction)

    def test_an_accepted_plan_queues_every_group(self):
        view = self._plan(GROUPS)
        self.assertEqual(view["state"], "PROJECT_PLANNED")
        head = self.queue.lifecycle(self.idea.id)[1]
        self.assertEqual(head.payload["status"], "project")
        self.assertEqual(head.payload["project_plan"]["source"], f"planner:{self.conversation.id}")
        self.assertEqual(len(head.payload["children"]), 2)
        self.assertEqual({item["idea_id"] for item in self.queue.queued()}, set(head.payload["children"]))
        events = list(self.graph.iter_events(kind="oracle.project_planned"))
        self.assertEqual(events[0].payload["requirement_count"], 4)

    def test_a_failed_check_gets_a_correction_turn(self):
        prompts = []

        def correction(prompt):
            prompts.append(prompt)
            return json.dumps({"kind": "project_plan", "text": "fixed", "sense": None,
                               "mission": None, "requirements": REQUIREMENTS, "groups": GROUPS,
                               "follow_ups": None})
        view = self._plan([{"title": "Only some", "requirements": ["R1"]}], correction)
        self.assertEqual(view["state"], "PROJECT_PLANNED")
        self.assertEqual(len(prompts), 1)
        self.assertIn("requirements in no group: R2, R3, R4", prompts[0])

    def test_a_plan_that_stays_invalid_fails_the_attempt(self):
        bad = json.dumps({"kind": "project_plan", "text": "still bad", "sense": None, "mission": None,
                          "requirements": REQUIREMENTS, "groups": [{"title": "x", "requirements": ["R1"]}],
                          "follow_ups": None})
        with self.assertRaises(OracleError) as caught:
            self._plan([{"title": "x", "requirements": ["R1"]}], lambda prompt: bad)
        self.assertEqual(caught.exception.code, "oracle.proposal_incomplete")
        self.assertEqual(self.queue.lifecycle(self.idea.id)[1].payload["status"], "planning")

    def test_a_planned_project_cannot_be_planned_again(self):
        self._plan(GROUPS)
        with self.assertRaises(OracleError) as caught:
            self._plan(GROUPS)
        self.assertIn("already project", str(caught.exception.detail))
        self.assertEqual(len(self.queue.lifecycle(self.idea.id)[1].payload["children"]), 2)

    def test_the_planning_conversation_is_settled_and_a_crash_replay_finds_the_plan(self):
        view = self.planner._plan_project(self.conversation, {
            "kind": "project_plan", "text": "plan", "requirements": REQUIREMENTS, "groups": GROUPS},
            idea=self.idea, correction=None, planning_job_id="job-1")
        _, _, ids = self.queue.lifecycle(self.idea.id)
        self.assertEqual(self.queue.current_conversations(ids), [])
        replay = self.planner.completed_job("job-1")
        self.assertEqual((replay["state"], replay["project_id"]), ("PROJECT_PLANNED", view["project_id"]))
        self.assertEqual(len(replay["children"]), 2)

    def test_an_open_build_from_the_idea_blocks_the_project(self):
        mission = self.mission(ulid(), goal="first piece")
        self.graph.put_edge(self.conversation.id, mission.id, "proposes")
        with self.assertRaises(OracleError) as caught:
            self._plan(GROUPS)
        self.assertIn("still open", str(caught.exception.detail))

    def test_only_a_project_brief_becomes_a_project(self):
        plain = self.queue.queue("A large idea", "/repo", "owner")
        with self.assertRaises(OracleError) as caught:
            self.planner._plan_project(self.conversation, {
                "kind": "project_plan", "text": "plan", "requirements": REQUIREMENTS,
                "groups": GROUPS}, idea=self.graph.require(plain["id"]), correction=None)
        self.assertIn("only an idea queued as a project brief", str(caught.exception.detail))

    def test_an_idea_with_fixed_requirements_never_becomes_a_project(self):
        with self.assertRaises(OracleError):
            self._plan(GROUPS, payload={"work_binding": {"work_id": "x"}, "requirements_fixed": True})

    def test_the_planner_is_told_when_and_how_to_plan_a_project(self):
        text = " ".join(PREAMBLE_TEMPLATE.text.split())
        self.assertIn('reply kind="project_plan"', text)
        self.assertIn("only when the idea is a project brief", text)
        self.assertIn("every requirement in exactly one group", text)
        self.assertIn("Never return a project plan for an idea whose requirements are fixed", text)


if __name__ == "__main__":
    unittest.main()
