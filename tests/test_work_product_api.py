"""Work product projection and browser API contracts."""

import base64
import copy
import hashlib
import hmac
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import warnings
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos.graph import NODE_TYPES
from agentos.intent_trace import (
    WorkMembershipDataHealthWarning, resolve_work_origin_idea,
)
from agentos.mission import mission_digest
from agentos.oracle.jobs import Jobs
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleTurn
from agentos.repositories import RepositoryError, RepositoryRegistry
from agentos.server import TS_LOGIN_HEADER, make_handler
from agentos.service import MissionService
from agentos.work_product import WorkProduct, WorkProductError
from agentos.ids import ulid
from agentos.storage.conversations import ConversationStore
from agentos.storage.runtime import http_authority
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import wait_until

# The workflow steps that walk a new Build from SPEC_READY to each state.
_APPROVED = (("APPROVED", "approve"),)
_RUNNING = _APPROVED + (("RUNNING", "launch"),)
_REVIEWING = _RUNNING + (("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"))
STATE_STEPS = {
    "SPEC_READY": (),
    "APPROVED": _APPROVED,
    "RUNNING": _RUNNING,
    "VERIFYING": _RUNNING + (("VERIFYING", "verify_begin"),),
    "REVIEWING": _REVIEWING,
    "DRAFT_READY": _REVIEWING + (("DRAFT_READY", "delivered"),),
    "FAILED": _RUNNING + (("FAILED", "provider_failed"),),
    "RECOVERY_REQUIRED": _RUNNING + (("RECOVERY_REQUIRED", "supervisor_lost"),),
    "CANCELLED": (("CANCELLED", "cancel"),),
}
STATE_STEPS["MERGED"] = STATE_STEPS["DRAFT_READY"] + (("MERGED", "merge_finalized"),)


class CanvasWork:
    """Canvas save helpers shared by the native Work tests."""

    def canvas_save(self, base, items, *, view="canvas", **kwargs):
        return self.product.revise(
            base["work_id"], base_revision_digest=base["revision"]["digest"],
            content={"canvas": {"view": view, "items": items}}, **kwargs)

    def canvas_work(self):
        created = self.product.create(
            text="Canvas contract", repo_root="/repos/widget")
        return self.canvas_save(created, [
            {"id": "a", "x": 10, "y": 20, "note": "Original annotation"},
            {"id": "b", "x": 30, "y": 40},
        ])

    def assert_canvas_conflict(self, base, items, **kwargs):
        before = list(self.graph.iter_type("Idea"))
        head = self.product.get(base["work_id"])["revision"]
        with self.assertRaises(WorkProductError) as caught:
            self.canvas_save(base, items, **kwargs)
        self.assertEqual(caught.exception.code, "work.revision_conflict")
        self.assertEqual(caught.exception.detail, {
            "revision_id": head["id"], "revision_digest": head["digest"],
        })
        self.assertEqual(list(self.graph.iter_type("Idea")), before)


class NativeWorkCase(NativeGraphCase):
    """A WorkProduct over a MissionService on the PostgreSQL project graph."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(refuse_sqlite_graph())

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.product = WorkProduct(self.service)

    def mission(self, goal: str, state: str, *, updated="2026-07-26T12:00:00Z", mission_id=None):
        """A Build the workflow walked to ``state``.

        Its workflow Events record ``updated``. Its operational row records
        the database clock (see row_updated_at).
        """
        mission_id = mission_id or ulid()
        with mock.patch("agentos.storage.workflow.utc_now", return_value=updated):
            self.workflow.create(self.graph.scope, self.graph.project, mission_id=mission_id,
                                 goal=goal, key=mission_id, mission_payload={
                                     "goal": goal,
                                     "repository": {"root": "/repos/widget", "slug": "acme/widget"},
                                 })
            self.advance(mission_id, *STATE_STEPS[state])
        return self.graph.require(mission_id)

    def enroll_agent(self, subject):
        """A bearer token for an enrolled Agent API principal that owns the project."""
        from agentos.storage.bearer import CredentialAdmin
        workspace = self.scope.workspace
        principal = self.identities.principal(
            workspace, self.identities.person(workspace, subject),
            provider="legacy-agent-api", subject=subject)
        # Idea lifecycle reads need the whole workspace visible, as the
        # owner's is: a member of every project, including the private one.
        for project in (self.project, self.private):
            self.identities.membership(workspace, project, principal, "owner")
        # Credential hashes are unique across the shared cluster.
        token = f"{subject}-token-{ulid()}"
        CredentialAdmin(self.admin, workspace).enroll(subject, token)
        self.agent_principal = str(principal)
        return token

    @staticmethod
    def settled(send):
        """Repeat ``send`` while a cold native Work projection answers 503,
        as a client does, and return the first other response."""
        answer = {}

        def answered():
            answer["value"] = response = send()
            payload = response[-1]
            return not (response[0] == 503 and isinstance(payload, dict) and payload.get("error") in {
                "work_refresh_pending", "read_unavailable"})

        wait_until(answered, describe="the Work projection to answer")
        return answer["value"]

    def row_updated_at(self, mission):
        return self.graph.mission_rows(mission_ids=[mission.id], limit=100)[0]["updated_at"]

    def record_conversation(self, conversation):
        """The native operational row of a conversation with no Build yet."""
        ConversationStore(self.database).bind(
            self.graph.scope, self.graph.project, conversation.id,
            expected_version=-1, key=f"bind:{conversation.id}")


class WorkProductProjectionTest(CanvasWork, NativeWorkCase):

    def test_create_uses_existing_idea_without_growing_taxonomy(self):
        before = NODE_TYPES
        created = self.product.create(
            text="Improve the first run", repo_root="/repos/widget",
            actor="brian", tags=["onboarding"])
        self.assertEqual(created["status_label"], "Note")
        self.assertEqual(created["repository"]["slug"], "widget")
        self.assertEqual(created["source_ref"]["kind"], "idea")
        self.assertTrue(created["work_id"].startswith("idea-"))
        self.assertEqual(NODE_TYPES, before)
        source = self.graph.require(created["source_ref"]["id"])
        self.assertEqual(source.type, "Idea")
        self.assertEqual(source.payload["status"], "queued")

    def test_authored_title_wins_and_legacy_copy_is_concise(self):
        authored = "Keep this exact. Second sentence."
        created = self.product.create(
            text=authored, repo_root="/repos/widget", actor="brian")
        self.assertEqual(created["title"], authored)

        idea_id = "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        raw = (
            "P1 shared consumer-title projection. Direct evidence from the "
            f"simulator audit (kernel idea {idea_id})."
        )
        legacy = self.service.queue_idea(raw, "/repos/widget", "test")
        projected = self.product.get(f"idea-{legacy['id']}")
        self.assertEqual(projected["title"], "P1 shared consumer-title projection")
        self.assertIn(
            raw,
            [section.get("body") for section in projected["content"]["sections"]],
        )

    def test_canvas_state_persists_on_the_revision_line(self):
        """Behavioral cover for the Canvas contract: the calibration test
        asserts source strings, which cannot fail if the validation itself is
        wrong. These exercise it."""
        created = self.product.create(
            text="Arrange this Work", repo_root="/repos/widget", actor="brian")
        self.assertEqual(
            created["content"]["canvas"], {"view": "note", "items": []})
        saved = self.product.revise(
            created["work_id"],
            base_revision_digest=created["revision"]["digest"],
            content={"canvas": {"view": "canvas", "items": [
                {"id": "a", "x": 12, "y": 34},
                {"id": "b", "x": -5, "y": 99_999},
            ]}})
        canvas = saved["content"]["canvas"]
        self.assertEqual(canvas["view"], "canvas")
        self.assertEqual(saved["status_label"], "Canvas")
        # Positions clamp into the bounded plane rather than being rejected.
        self.assertEqual(canvas["items"],
                         [{"id": "a", "x": 12, "y": 34},
                          {"id": "b", "x": 0, "y": 1600}])
        # The arrangement survives a fresh read of the Work.
        fresh = self.product.get(created["work_id"])
        self.assertEqual(fresh["content"]["canvas"], canvas)
        self.assertEqual(fresh["status_label"], "Canvas")

    def test_canvas_rejects_unbounded_or_ambiguous_arrangements(self):
        created = self.product.create(
            text="Guard this Work", repo_root="/repos/widget", actor="brian")
        digest = created["revision"]["digest"]
        cases = {
            "not an object": ["not-a-dict"],
            "unknown view": {"view": "gallery"},
            "unbounded items": {"items": [{"id": str(n)} for n in range(101)]},
            "duplicate ids": {"items": [{"id": "dup"}, {"id": "dup"}]},
            "non-integer position": {"items": [{"id": "a", "x": "left"}]},
        }
        for case, canvas in cases.items():
            with self.subTest(case=case):
                with self.assertRaisesRegex(
                        WorkProductError, "work.canvas_invalid"):
                    self.product.revise(
                        created["work_id"], base_revision_digest=digest,
                        content={"canvas": canvas})

    def test_canvas_item_notes_trim_validate_and_survive_fresh_reads(self):
        base = self.canvas_work()
        items = [{"id": "a", "x": 10, "y": 20, "note": "界" * 500},
                 {"id": "plain", "x": 0, "y": 0}]
        saved = self.canvas_save(base, [
            {**items[0], "note": "  " + items[0]["note"] + "\n"}, items[1]])
        fresh = WorkProduct(self.service).get(base["work_id"])
        self.assertEqual(saved["content"]["canvas"]["items"], items)
        self.assertEqual(fresh["content"]["canvas"]["items"], items)
        before = list(self.graph.iter_type("Idea"))
        for note in ("x" * 501, None, True, 12, [], {}):
            with self.subTest(note=note):
                with self.assertRaisesRegex(WorkProductError, "work.canvas_invalid"):
                    self.canvas_save(saved, [{**items[0], "note": note}])
        self.assertEqual(list(self.graph.iter_type("Idea")), before)

    def test_canvas_changes_describe_only_the_immediate_predecessor(self):
        created = self.product.create(text="Compare Canvas", repo_root="/repos/widget")
        self.assertEqual(created["content"]["canvas_changes"], {
            "previous_revision_number": None,
            "moved": [], "added": [], "removed": [], "annotated": [],
        })
        base = self.canvas_save(created, [
            {"id": key, "x": 0, "y": 0, "note": "Before"}
            for key in ("z", "b", "a", "d")])
        saved = self.canvas_save(base, [
            {"id": key, "x": 10, "y": 20, "note": "After"}
            for key in ("b", "a", "y", "c")])
        self.assertEqual(saved["content"]["canvas_changes"], {
            "previous_revision_number": base["revision"]["number"],
            "moved": ["a", "b"], "added": ["c", "y"],
            "removed": ["d", "z"], "annotated": ["a", "b"],
        })
        removed_note = self.canvas_save(saved, [
            {"id": "b", "x": 10, "y": 20},
            *saved["content"]["canvas"]["items"][1:]])
        self.assertEqual(removed_note["content"]["canvas_changes"]["annotated"], ["b"])
        note_saved = self.product.revise(
            saved["work_id"], base_revision_digest=removed_note["revision"]["digest"],
            content={"draft_question": "Only the Note changed"})
        self.assertEqual(note_saved["content"]["canvas_changes"], {
            "previous_revision_number": removed_note["revision"]["number"],
            "moved": [], "added": [], "removed": [], "annotated": [],
        })

    def test_canvas_undo_restores_positions_notes_and_view_as_a_new_revision(self):
        base = self.canvas_work()
        note_saved = self.product.revise(
            base["work_id"], base_revision_digest=base["revision"]["digest"],
            content={"draft_question": "Keep the current Note"})
        self.assertFalse(note_saved["canvas_undo_available"])
        saved = self.canvas_save(note_saved, [
            {"id": "a", "x": 50, "y": 60, "note": "Changed annotation"},
            {"id": "c", "x": 70, "y": 80},
        ], view="note")
        self.assertTrue(self.product.get(base["work_id"])["canvas_undo_available"])
        with self.assertRaisesRegex(WorkProductError, "work.revision_conflict"):
            self.product.undo(base["work_id"],
                              base_revision_digest=note_saved["revision"]["digest"])
        undone = self.product.undo(
            base["work_id"], base_revision_digest=saved["revision"]["digest"])
        self.assertEqual(undone["content"]["canvas"], note_saved["content"]["canvas"])
        self.assertEqual(undone["content"]["sections"], note_saved["content"]["sections"])
        self.assertEqual(undone["content"]["draft_question"], "Keep the current Note")
        self.assertEqual(undone["revision"]["number"], saved["revision"]["number"] + 1)
        self.assertFalse(undone["canvas_undo_available"])
        node = self.graph.require(undone["revision"]["id"])
        self.assertEqual(node.provenance["work_operation"], "undo")
        self.assertEqual(node.provenance["reverts"], saved["revision"]["id"])
        self.assertEqual(
            [other.id for _, other in self.graph.neighbors(
                node.id, edge_type="supersedes", direction="out")],
            [saved["revision"]["id"]])
        with self.assertRaisesRegex(WorkProductError, "work.undo_unavailable"):
            self.product.undo(base["work_id"],
                              base_revision_digest=undone["revision"]["digest"])

    def test_canvas_undo_rejects_mixed_and_unchanged_saves(self):
        base = self.canvas_work()
        unchanged = self.canvas_save(base, base["content"]["canvas"]["items"])
        mixed = self.product.revise(
            base["work_id"], base_revision_digest=unchanged["revision"]["digest"],
            title="Also change the title", content={"canvas": {"items": []}})
        self.assertFalse(unchanged["canvas_undo_available"])
        self.assertFalse(mixed["canvas_undo_available"])
        with self.assertRaisesRegex(WorkProductError, "work.undo_unavailable"):
            self.product.undo(base["work_id"],
                              base_revision_digest=mixed["revision"]["digest"])

    def test_stale_canvas_saves_merge_distinct_items_and_keep_current_note(self):
        base = self.canvas_work()
        a, b = base["content"]["canvas"]["items"]
        head = self.canvas_save(base, [{**a, "x": 100}, b])
        note_head = self.product.revise(
            head["work_id"], base_revision_digest=head["revision"]["digest"],
            title="Current title", content={"draft_question": "Current Note"})
        merged = self.canvas_save(base, [a, {**b, "note": "Other device"}])
        self.assertEqual(merged["content"]["canvas"]["items"], [
            {**a, "x": 100}, {**b, "note": "Other device"}])
        self.assertEqual(merged["title"], "Current title")
        self.assertEqual(merged["content"]["draft_question"], "Current Note")
        self.assertEqual(merged["revision"]["number"], note_head["revision"]["number"] + 1)
        self.assertEqual(merged["content"]["canvas_changes"], {
            "previous_revision_number": note_head["revision"]["number"],
            "moved": [], "added": [], "removed": [], "annotated": ["b"],
        })
        self.assertTrue(merged["canvas_undo_available"])
        undone = self.product.undo(
            merged["work_id"], base_revision_digest=merged["revision"]["digest"])
        self.assertEqual(undone["content"]["canvas"], note_head["content"]["canvas"])
        self.assertEqual(undone["content"]["draft_question"], "Current Note")

    def test_stale_canvas_merges_additions_deletions_and_preserves_head_view(self):
        base = self.canvas_work()
        a, b = base["content"]["canvas"]["items"]
        c, d = {"id": "c", "x": 1, "y": 2}, {"id": "d", "x": 3, "y": 4}
        self.canvas_save(base, [a, c], view="note")
        merged = self.canvas_save(base, [b, d])
        self.assertEqual(merged["content"]["canvas"], {
            "view": "note", "items": [c, d],
        })

    def test_stale_canvas_does_not_merge_note_or_title_payloads_or_foreign_bases(self):
        base = self.canvas_work()
        a, b = base["content"]["canvas"]["items"]
        self.canvas_save(base, [{**a, "x": 100}, b])
        self.assert_canvas_conflict(base, [a, {**b, "x": 200}], title=base["title"])
        with self.assertRaisesRegex(WorkProductError, "work.revision_conflict"):
            self.product.revise(
                base["work_id"], base_revision_digest=base["revision"]["digest"],
                content={"canvas": {"items": [a, {**b, "x": 200}]},
                         "draft_question": "A stale Note"})
        foreign = self.product.create(text="Foreign Work", repo_root="/repos/widget")
        self.assert_canvas_conflict(
            {**base, "revision": foreign["revision"]}, [a, b])
        self.assert_canvas_conflict({**base, "revision": {"digest": "unknown"}}, [a, b])

    def test_stale_canvas_merge_base_must_be_in_the_last_50_revisions(self):
        base = self.canvas_work()
        current = base
        for index in range(49):
            current = self.product.revise(
                current["work_id"], base_revision_digest=current["revision"]["digest"],
                content={"draft_question": f"Note revision {index}"})
        a, b = base["content"]["canvas"]["items"]
        merged = self.canvas_save(base, [a, {**b, "x": 200}])
        self.assertEqual(merged["revision"]["number"], current["revision"]["number"] + 1)
        self.assert_canvas_conflict(base, [{**a, "x": 300}, b])

    def test_stale_canvas_conflicts_on_any_shared_item_change_without_writes(self):
        cases = ("move", "annotate", "remove", "same change", "same addition")
        for case in cases:
            with self.subTest(case=case):
                base = self.canvas_work()
                a, b = base["content"]["canvas"]["items"]
                moved = {**a, "x": 99}
                self.canvas_save(base, [moved, b])
                clients = {
                    "move": [{**a, "y": 99}, b],
                    "annotate": [{**a, "note": "Conflicting annotation"}, b],
                    "remove": [b], "same change": [moved, b],
                }
                if case == "same addition":
                    base = self.product.create(text="Concurrent additions", repo_root="/repo")
                    self.canvas_save(base, [a])
                    clients[case] = [a]
                self.assert_canvas_conflict(base, clients[case])

    def test_browser_revision_route_saves_and_reads_canvas_notes_without_a_socket(self):
        base = self.canvas_work()
        jobs = Jobs()
        self.addCleanup(jobs.close)
        # The native host configuration links its one browser owner explicitly.
        self.graph.runtime_config = {"browser_login": "owner@example.test"}
        with mock.patch("agentos.server._served_build", return_value={}):
            handler = make_handler(self.service, jobs, ts_identity="owner@example.test",
                                   **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)

        def request(method, path, body=None):
            encoded = json.dumps(body).encode() if body is not None else b""
            wire = (f"{method} {path} HTTP/1.0\r\nHost: localhost\r\n"
                    "Tailscale-User-Login: owner@example.test\r\n"
                    "Cookie: agentos_csrf=canvas-test\r\n"
                    "X-Agentos-Csrf: canvas-test\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(encoded)}\r\n\r\n").encode() + encoded
            output = io.BytesIO()
            connection = mock.Mock()
            connection.makefile.return_value = io.BytesIO(wire)
            connection.sendall.side_effect = output.write
            handler(connection, ("127.0.0.1", 12345), mock.Mock())
            headers, payload = output.getvalue().split(b"\r\n\r\n", 1)
            return int(headers.split()[1]), json.loads(payload)

        route = f"/api/v1/work/{base['work_id']}"
        status, saved = request("POST", route + "/revisions", {
            "base_revision_digest": base["revision"]["digest"],
            "content": {"canvas": {"view": "canvas", "items": [
                {**item, "note": " Browser annotation "}
                for item in base["content"]["canvas"]["items"]]}},
        })
        self.assertEqual(status, 201)
        status, fresh = request("GET", route)
        self.assertEqual(status, 200)
        self.assertEqual(fresh["content"]["canvas"], saved["content"]["canvas"])
        self.assertEqual(fresh["content"]["canvas"]["items"][0]["note"], "Browser annotation")
        self.assertEqual(fresh["content"]["canvas_changes"], {
            "previous_revision_number": base["revision"]["number"],
            "moved": [], "added": [], "removed": [], "annotated": ["a", "b"],
        })

    def test_failed_planning_returns_work_to_editable_note(self):
        created = self.product.create(
            text="Recover this Work", repo_root="/repos/widget",
            actor="brian")
        root_id = created["work_id"].split("-", 1)[1]
        source = self.graph.require(root_id)
        planning = self.graph.put_node(
            "Idea", {**dict(source.payload), "status": "planning"},
            {"creator": "planner", "planning_job": "failed-job"})
        self.graph.put_edge(planning.id, source.id, "supersedes")
        partial = self.graph.put_node(
            "Conversation", {
                "turns": [
                    {"role": "owner", "text": "Recover this Work"},
                    {"role": "oracle", "kind": "proposal",
                     "text": "Incomplete proposal"},
                ]},
            {"creator": "oracle", "planning_job": "failed-job"})
        self.graph.put_edge(partial.id, source.id, "derived_from")
        failed = self.graph.put_node(
            "Conversation", {
                **dict(partial.payload), "status": "failed",
                "planning_failure": {
                    "code": "oracle.proposal_incomplete",
                    "detail": "oracle.proposal_incomplete",
                },
            },
            {"creator": "planner", "planning_job": "failed-job"})
        self.graph.put_edge(failed.id, partial.id, "supersedes")
        requeued = self.graph.put_node(
            "Idea", {**dict(source.payload), "status": "queued"},
            {"creator": "planner", "planning_job": "failed-job"})
        self.graph.put_edge(requeued.id, planning.id, "supersedes")
        time.sleep(0.002)
        late_failed = self.graph.put_node("Conversation", {
            "status": "failed", "work_binding": {"work_id": created["work_id"]},
        }, {"creator": "planner"})

        recovered = self.product.get(created["work_id"])
        self.assertEqual(recovered["status"], "note")
        self.assertEqual(recovered["revision"]["id"], requeued.id)
        self.assertNotEqual(
            self.product.list(limit=10)["work"][0]["updated_at"],
            late_failed.created_at)
        target = self.product.handle_target(
            created["work_id"],
            revision_digest=recovered["revision"]["digest"])
        self.assertEqual(target["kind"], "plan_queued_idea")
        self.assertEqual(target["idea_id"], requeued.id)
        revised = self.product.revise(
            created["work_id"],
            base_revision_digest=recovered["revision"]["digest"],
            content={"draft_question": "Keep the narrowed scope."})
        self.assertEqual(
            revised["content"]["draft_question"],
            "Keep the narrowed scope.")
        with self.assertRaisesRegex(
                WorkProductError, "work.revision_conflict"):
            self.product.revise(
                created["work_id"],
                base_revision_digest=created["revision"]["digest"],
                title="Stale edit")

    def test_list_is_bounded_normalized_and_newest_first(self):
        first = self.product.create(
            text="First", repo_root="/repos/first", actor="test")
        second = self.product.create(
            text="Second", repo_root="/repos/second", actor="test")
        page = self.product.list(limit=1)
        self.assertEqual(
            {key: page["pagination"][key] for key in
             ("limit", "returned", "total", "truncated")},
            {"limit": 1, "returned": 1, "total": 2, "truncated": True})
        self.assertTrue(page["pagination"]["next_cursor"])
        self.assertEqual(page["work"][0]["work_id"], second["work_id"])
        self.assertNotEqual(first["work_id"], second["work_id"])
        with self.assertRaisesRegex(WorkProductError, "work.limit_invalid"):
            self.product.list(limit=0)

    def test_non_work_provenance_edges_do_not_merge_work_rows(self):
        first = self.product.create(
            text="First independent Work", repo_root="/repos/widget",
            actor="test")
        second = self.product.create(
            text="Second independent Work", repo_root="/repos/widget",
            actor="test")
        first_root = first["work_id"].split("-", 1)[1]
        second_root = second["work_id"].split("-", 1)[1]
        first_conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Plan first"}],
            "work_binding": {"revision_id": first_root},
        }, {"creator": "test"})
        second_conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Plan second"}],
            "work_binding": {"revision_id": second_root},
        }, {"creator": "test"})
        first_mission = self.mission("Build first Work", "RUNNING")
        second_mission = self.mission("Build second Work", "RUNNING")
        self.graph.put_edge(
            first_conversation.id, first_root, "derived_from")
        self.graph.put_edge(
            second_conversation.id, second_root, "derived_from")
        self.graph.put_edge(
            first_mission.id, first_conversation.id, "proposes")
        self.graph.put_edge(
            second_mission.id, second_conversation.id, "proposes")

        # ``derived_from`` is also a generic provenance edge. It may connect
        # non-Work artifacts without asserting that their Work lineages are
        # the same. Traversing through this Memory used to make both list rows
        # project the newest title and both Builds.
        bridge = self.graph.put_node(
            "Memory", {"kind": "test", "text": "Shared prior art"},
            {"creator": "test"})
        self.graph.put_edge(
            first_conversation.id, bridge.id, "derived_from")
        self.graph.put_edge(
            bridge.id, second_conversation.id, "derived_from")

        rows = {
            row["work_id"]: row for row in self.product.list(limit=10)["work"]
        }
        self.assertEqual(rows[first["work_id"]]["title"],
                         "First independent Work")
        self.assertEqual(rows[second["work_id"]]["title"],
                         "Second independent Work")
        self.assertEqual(
            [row["build_id"] for row in
             rows[first["work_id"]]["related_builds"]],
            [f"build-{first_mission.id}"],
        )
        self.assertEqual(
            [row["build_id"] for row in
             rows[second["work_id"]]["related_builds"]],
            [f"build-{second_mission.id}"],
        )

    def test_superseding_builds_keep_one_stable_work_row(self):
        original = self.product.create(
            text="Original Work", repo_root="/repos/widget", actor="test")
        replacement = self.product.create(
            text="Replacement Work", repo_root="/repos/widget", actor="test")
        original_root = original["work_id"].split("-", 1)[1]
        replacement_root = replacement["work_id"].split("-", 1)[1]
        original_conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Original Work"}],
            "work_binding": {"revision_id": original_root},
        }, {"creator": "test"})
        replacement_conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Replacement Work"}],
            "work_binding": {"revision_id": replacement_root},
        }, {"creator": "test"})
        original_mission = self.mission("Original Build", "FAILED")
        replacement_mission = self.mission("Replacement Build", "RUNNING")
        self.graph.put_edge(
            original_conversation.id, original_root, "derived_from")
        self.graph.put_edge(
            original_conversation.id, original_mission.id, "proposes")
        self.graph.put_edge(
            replacement_conversation.id, replacement_root, "derived_from")
        self.graph.put_edge(
            replacement_conversation.id, replacement_mission.id, "proposes")
        self.graph.put_edge(
            replacement_mission.id, original_mission.id, "supersedes")

        page = self.product.list(limit=10)

        self.assertEqual(page["pagination"]["total"], 1)
        self.assertEqual(len(page["work"]), 1)
        row = page["work"][0]
        self.assertEqual(row["work_id"], original["work_id"])
        self.assertEqual(row["title"], "Replacement Work")
        self.assertEqual(row["status"], "building")
        self.assertEqual(
            [build["build_id"] for build in row["related_builds"]],
            [f"build-{replacement_mission.id}"],
        )

    def test_binding_wins_over_conflicting_lineage_across_list_detail_and_builds(self):
        """Every projection honors a binding over conflicting lineage."""
        note = self.product.create(
            text="Prior-art exclusion", repo_root="/repos/widget", actor="test")
        note_mission = self.graph.put_node("Mission", {
            "work_binding": {"work_id": note["work_id"]}}, {"creator": "test"})
        with mock.patch("agentos.work_product.prior_art", return_value=[]) as prior:
            self.product.get(note["work_id"])
        self.assertEqual(prior.call_args.kwargs["exclude_ids"], {note_mission.id})
        other_work = self.product.create(
            text="Other work", repo_root="/repos/widget", actor="test")
        bound_work = self.product.create(
            text="Bound work", repo_root="/repos/widget", actor="test")
        bound_root = bound_work["work_id"].split("-", 1)[1]
        other_root = other_work["work_id"].split("-", 1)[1]
        bound_revision = self.product.revise(
            bound_work["work_id"],
            base_revision_digest=bound_work["revision"]["digest"],
            title="Bound work, revised")
        binding = {"work_id": f"idea-{bound_revision['revision']['id']}"}
        older_proposer = self.graph.put_node("Conversation", {
            "work_binding": {"work_id": other_work["work_id"]}},
            {"creator": "test"})
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Plan the bound work"}],
            "work_binding": dict(binding),
        }, {"creator": "test"})
        mission = self.mission("Deliver the bound work", "RUNNING")
        self.graph.put_edge(conversation.id, other_root, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.graph.put_edge(older_proposer.id, mission.id, "proposes")
        bound_lineage = self.graph.put_node(
            "Conversation", {"status": "proposed"}, {"creator": "test"})
        self.graph.put_edge(bound_lineage.id, bound_root, "derived_from")
        self.graph.put_edge(conversation.id, bound_lineage.id, "supersedes")

        # Each conflicting node warns once per process, not once per read (#1241).
        with warnings.catch_warnings(record=True) as raised:
            warnings.simplefilter("always")
            for _ in range(100):
                page = self.product.list(limit=10)
        reported = [str(warning.message) for warning in raised
                    if issubclass(warning.category, WorkMembershipDataHealthWarning)]
        self.assertEqual(len(reported), len(set(reported)))
        self.assertEqual(len([text for text in reported if f"Mission {mission.id} " in text]), 1)
        rows = {row["work_id"]: row for row in page["work"]}

        self.assertEqual(resolve_work_origin_idea(
            self.graph, mission).id, bound_root)
        self.assertEqual(
            [build["build_id"] for build in
             rows[bound_work["work_id"]]["related_builds"]],
            [f"build-{mission.id}"])
        self.assertEqual(rows[bound_work["work_id"]]["title"],
                         "Bound work, revised")
        self.assertEqual(rows[other_work["work_id"]]["related_builds"], [])

        with warnings.catch_warnings(record=True) as raised:
            warnings.simplefilter("always")
            bound_detail = self.product.get(bound_work["work_id"])
        self.assertFalse([warning for warning in raised if issubclass(
            warning.category, WorkMembershipDataHealthWarning)], "already reported")
        self.assertEqual([build["build_id"] for build in
                          bound_detail["related_builds"]],
                         [f"build-{mission.id}"])
        self.assertEqual(bound_detail["title"], "Bound work, revised")

        self.assertEqual(self.product.get(
            other_work["work_id"])["related_builds"], [])

    def test_bindingless_component_has_one_root_in_list_and_intent_trace(self):
        works = [self.product.create(
            text=f"{name} lineage", repo_root="/repos/widget", actor="test")
            for name in ("First", "Second")]
        ids = [work["work_id"].split("-", 1)[1] for work in works]
        conversations = [self.graph.put_node(
            "Conversation", {}, {"creator": "test"}) for _ in works]
        missions = [self.graph.put_node(
            "Mission", {}, {"creator": "test"}) for _ in works]
        for conversation, mission, idea_id in zip(conversations, missions, ids):
            self.graph.put_edge(conversation.id, idea_id, "derived_from")
            self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.graph.put_edge(missions[1].id, missions[0].id, "supersedes")

        page = self.product.list(limit=10)
        self.assertEqual(page["pagination"]["total"], 1)
        self.assertEqual(page["work"][0]["work_id"], works[0]["work_id"])
        self.assertEqual(
            resolve_work_origin_idea(self.graph, missions[1]).id, ids[0])
        self.service.retire_idea(ids[0], "First lineage retired", actor="test")
        page = self.product.list(limit=10)
        self.assertEqual(page["pagination"]["total"], 1)
        self.assertEqual(page["work"][0]["work_id"], works[1]["work_id"])
        self.assertEqual(
            resolve_work_origin_idea(self.graph, missions[1]).id, ids[1])
        matching = self.graph.put_node("Conversation", {
            "work_binding": {"work_id": works[1]["work_id"]}}, {"creator": "test"})
        self.graph.put_edge(matching.id, missions[1].id, "proposes")
        with mock.patch("agentos.work_product.warn_membership_once") as warning:
            self.product.list(limit=10)
        warning.assert_not_called()

    def test_retired_work_is_not_listed_as_active_work(self):
        created = self.product.create(
            text="Retire this Work", repo_root="/repos/widget", actor="test")
        conversation = self.graph.put_node("Conversation", {}, {"creator": "test"})
        mission = self.graph.put_node("Mission", {"goal": "History"}, {"creator": "test"})
        self.graph.put_edge(conversation.id, created["source_ref"]["id"], "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")

        self.service.retire_idea(
            created["source_ref"]["id"], "No longer active", actor="test")

        page = self.product.list(limit=10)
        self.assertEqual(page["work"], [])
        self.assertEqual(page["pagination"]["total"], 0)
        self.assertEqual(
            self.product.get(created["work_id"])["work_id"],
            created["work_id"],
        )
        self.assertEqual(resolve_work_origin_idea(self.graph, mission).id, created["source_ref"]["id"])

    def test_cursor_traversal_validation_and_concurrent_newer_work(self):
        created = [
            self.product.create(
                text=f"Work {index}", repo_root="/repos/widget", actor="test")
            for index in range(105)
        ]
        first = self.product.list(limit=3)
        expected_first = [row["work_id"] for row in first["work"]]
        newest = self.product.create(
            text="Arrived later", repo_root="/repos/widget", actor="test")
        revised = self.product.revise(
            created[0]["work_id"],
            base_revision_digest=created[0]["revision"]["digest"],
            title="Old Work with newer activity",
        )
        seen = list(expected_first)
        page = first
        while page["pagination"].get("next_cursor"):
            page = self.product.list(
                limit=3, cursor=page["pagination"]["next_cursor"])
            self.assertEqual(page["pagination"]["total"], 105)
            seen.extend(row["work_id"] for row in page["work"])
        self.assertEqual(len(seen), 105)
        self.assertEqual(len(set(seen)), 105)
        self.assertNotIn(newest["work_id"], seen)
        self.assertIn(revised["work_id"], seen)
        self.assertEqual(seen, [row["work_id"] for row in reversed(created)])
        self.assertTrue(page["pagination"]["truncated"])
        valid_cursor = first["pagination"]["next_cursor"]
        decoded = json.loads(base64.urlsafe_b64decode(
            valid_cursor + "=" * (-len(valid_cursor) % 4)))
        invalid_payloads = [
            {**decoded, "v": 1},
            {key: value for key, value in decoded.items()
             if key != "snapshot_edge_id"},
            {**decoded, "snapshot_node_rowid": -1},
        ]
        invalid_cursors = [
            base64.urlsafe_b64encode(
                json.dumps(payload).encode()).decode().rstrip("=")
            for payload in invalid_payloads
        ]
        for cursor in (
                "", "not-base64", "e30", "a" * 2049, *invalid_cursors):
            with self.subTest(cursor=cursor), self.assertRaisesRegex(
                    WorkProductError, "work.cursor_invalid"):
                self.product.list(limit=3, cursor=cursor)

    def test_cursor_freezes_edges_between_preexisting_work(self):
        ideas = [
            self.product.create(
                text=f"Idea {index}", repo_root="/repos/widget", actor="test")
            for index in range(6)
        ]
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Separate planning"}],
            "engine": "stub",
        }, {"creator": "test"})
        self.record_conversation(conversation)
        first = self.product.list(limit=3)
        original_ids = {
            *(item["work_id"] for item in ideas),
            f"conversation-{conversation.id}",
        }
        oldest_idea = ideas[0]["work_id"].split("-", 1)[1]
        self.graph.put_edge(conversation.id, oldest_idea, "derived_from")

        seen = [row["work_id"] for row in first["work"]]
        page = first
        while page["pagination"].get("next_cursor"):
            page = self.product.list(
                limit=3, cursor=page["pagination"]["next_cursor"])
            seen.extend(row["work_id"] for row in page["work"])
        self.assertEqual(set(seen), original_ids)
        self.assertEqual(len(seen), len(original_ids))

    def rebind_conversation(self, conversation, mission, *, expected_version):
        """Point a conversation's native binding at a Mission it proposed."""
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        ConversationStore(self.database).bind(
            self.graph.scope, self.graph.project, conversation.id, mission.id,
            expected_version=expected_version,
            key=f"bind:{conversation.id}:{mission.id}")

    def test_cursor_keeps_conversation_that_started_planning_later(self):
        ideas = [
            self.product.create(
                text=f"Idea {index}", repo_root="/repos/widget", actor="test")
            for index in range(6)
        ]
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Plan later"}],
            "engine": "stub",
        }, {"creator": "test"})
        self.record_conversation(conversation)
        first = self.product.list(limit=3)
        original_ids = {
            *(item["work_id"] for item in ideas),
            f"conversation-{conversation.id}",
        }
        mission = self.mission("Plan later", "SPEC_READY")
        self.rebind_conversation(conversation, mission, expected_version=0)

        seen = [row["work_id"] for row in first["work"]]
        page = first
        while page["pagination"].get("next_cursor"):
            page = self.product.list(
                limit=3, cursor=page["pagination"]["next_cursor"])
            seen.extend(row["work_id"] for row in page["work"])
        self.assertEqual(set(seen), original_ids)
        self.assertEqual(len(seen), len(original_ids))
        self.assertNotIn(f"build-{mission.id}", seen)

    def test_cursor_ignores_repointed_conversation_projection(self):
        ideas = [
            self.product.create(
                text=f"Idea {index}", repo_root="/repos/widget", actor="test")
            for index in range(6)
        ]
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Replace this plan"}],
            "engine": "stub",
        }, {"creator": "test"})
        original = self.mission("Original plan", "SPEC_READY")
        self.rebind_conversation(conversation, original, expected_version=-1)
        first = self.product.list(limit=3)
        self.assertEqual(first["pagination"]["total"], 7)
        original_ids = {
            *(item["work_id"] for item in ideas),
            f"build-{original.id}",
        }

        replacement = self.mission("Replacement plan", "SPEC_READY")
        self.rebind_conversation(conversation, replacement, expected_version=0)

        seen = [row["work_id"] for row in first["work"]]
        totals = [first["pagination"]["total"]]
        page = first
        while page["pagination"].get("next_cursor"):
            page = self.product.list(
                limit=3, cursor=page["pagination"]["next_cursor"])
            totals.append(page["pagination"]["total"])
            seen.extend(row["work_id"] for row in page["work"])
        self.assertEqual(totals, [7, 7, 7])
        self.assertEqual(set(seen), original_ids)
        self.assertEqual(len(seen), len(original_ids))
        self.assertNotIn(f"build-{replacement.id}", seen)
        self.assertTrue(page["pagination"]["truncated"])

    def test_limit_one_profile_records_observation_without_time_verdict(self):
        for index in range(40):
            created = self.product.create(
                text=f"Profile Work {index}", repo_root="/repos/widget",
                actor="test")
            idea_id = created["work_id"].split("-", 1)[1]
            conversation = self.graph.put_node("Conversation", {
                "turns": [{"role": "owner", "text": f"Plan {index}"}],
                "work_binding": {"work_id": created["work_id"]},
            }, {"creator": "test"})
            mission = self.graph.put_node("Mission", {
                "goal": f"Build {index}",
                "work_binding": {"work_id": created["work_id"]},
            }, {"creator": "test"})
            self.graph.put_edge(conversation.id, idea_id, "derived_from")
            self.graph.put_edge(conversation.id, mission.id, "proposes")

        started = time.perf_counter()
        page = self.product.list(limit=1)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        observation = {
            "dataset": {"ideas": 40, "conversations": 40, "missions": 40},
            "limit": 1, "elapsed_ms": elapsed_ms, "interaction_threshold_ms": 100,
            "within_threshold": elapsed_ms <= 100,
            "durable_index_justified": elapsed_ms > 100}
        print("WORK_LIMIT_ONE_PROFILE=" + json.dumps(observation, sort_keys=True))
        self.assertEqual(page["pagination"]["returned"], 1)
        self.assertEqual(page["pagination"]["total"], 40)

    def test_cursor_uses_pre_snapshot_mission_activity(self):
        missions = [
            self.mission(
                f"Build {index}", "RUNNING",
                updated="2026-07-26T12:00:00Z")
            for index in range(6)
        ]
        first = self.product.list(limit=3)
        original_ids = {f"build-{mission.id}" for mission in missions}
        unseen = missions[0]
        event = self.graph.put_node("Event", {
            "kind": "workflow.transition", "at": "9999-01-01T00:00:00Z",
            "mission": unseen.id, "state": "VERIFYING",
        }, {"creator": "test"})
        self.graph.put_edge(unseen.id, event.id, "produced")
        # The Build's operational row moves after the snapshot too.
        with mock.patch("agentos.storage.workflow.utc_now",
                        return_value="9999-01-01T00:00:00Z"):
            self.advance(unseen.id, ("VERIFYING", "verify_begin"))

        seen = [row["work_id"] for row in first["work"]]
        page = first
        while page["pagination"].get("next_cursor"):
            page = self.product.list(
                limit=3, cursor=page["pagination"]["next_cursor"])
            seen.extend(row["work_id"] for row in page["work"])
        self.assertEqual(set(seen), original_ids)
        self.assertEqual(len(seen), len(original_ids))

    def test_snapshot_membership_does_not_wait_for_operational_rows(self):
        mission = self.graph.put_node("Mission", {
            "goal": "Unadopted but recorded",
            "repository": {
                "root": "/repos/widget", "slug": "acme/widget",
            },
        }, {"creator": "test"})
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Unindexed conversation"}],
            "engine": "stub",
        }, {"creator": "test"})
        page = self.product.list(limit=10)
        self.assertEqual(
            {row["work_id"] for row in page["work"]},
            {f"build-{mission.id}", f"conversation-{conversation.id}"})
        self.assertEqual(page["pagination"]["total"], 2)

    def test_detail_has_source_and_related_build_without_internal_copy(self):
        mission = self.mission("Ship calm Work", "SPEC_READY")
        detail = self.product.get(f"build-{mission.id}")
        self.assertEqual(detail["status"], "building")
        self.assertEqual(detail["status_label"], "Building")
        self.assertEqual(detail["source_ref"], {
            "id": mission.id, "kind": "build"})
        self.assertEqual(detail["related_builds"][0]["build_id"],
                         f"build-{mission.id}")
        visible = json.dumps(detail["content"])
        for internal in ("Mission", "SPEC_READY", "artifact graph"):
            self.assertNotIn(internal, visible)

    def test_product_state_mapping_is_total_for_recorded_states(self):
        expected = {
            "APPROVED": "building",
            "RUNNING": "building",
            "VERIFYING": "building",
            "REVIEWING": "building",
            "SPEC_READY": "building",
            "DRAFT_READY": "ready_to_review",
            "FAILED": "couldnt_finish",
            "RECOVERY_REQUIRED": "couldnt_finish",
            "CANCELLED": "stopped",
        }
        for index, (state, product_state) in enumerate(expected.items()):
            with self.subTest(state=state):
                mission = self.mission(
                    state, state,
                    updated=f"2026-07-26T12:{index:02d}:00Z")
                self.assertEqual(
                    self.product.get(f"build-{mission.id}")["status"],
                    product_state)

    def test_unknown_and_wrong_type_ids_have_one_stable_error(self):
        idea = self.graph.put_node(
            "Idea", {"text": "x", "repository_root": "/r",
                     "status": "queued"}, {"creator": "test"})
        for work_id in ("unknown", "idea-01DOESNOTEXIST",
                        f"build-{idea.id}"):
            with self.subTest(work_id=work_id):
                with self.assertRaises(WorkProductError) as raised:
                    self.product.get(work_id)
                self.assertEqual(raised.exception.code, "work.not_found")
                self.assertEqual(
                    raised.exception.detail, "Work does not exist")

    def test_saved_revisions_keep_one_stable_work_identity(self):
        created = self.product.create(
            text="Improve durable Work", repo_root="/repos/widget",
            actor="brian", tags=["durability"])
        first = created["revision"]
        revised = self.product.revise(
            created["work_id"], base_revision_digest=first["digest"],
            title="Improve durable Work safely",
            content={"draft_question": "What must survive reload?"},
            actor="brian")

        self.assertEqual(revised["work_id"], created["work_id"])
        self.assertEqual(revised["revision"]["number"], 2)
        self.assertEqual(
            revised["content"]["draft_question"],
            "What must survive reload?")
        self.assertEqual(self.product.list()["pagination"]["total"], 1)
        self.assertEqual(len(self.graph.nodes_of_type("Idea", limit=10)), 2)
        predecessor = self.graph.neighbors(
            revised["revision"]["id"], edge_type="supersedes",
            direction="out")
        self.assertEqual([node.id for _, node in predecessor],
                         [first["id"]])

        with self.assertRaisesRegex(
                WorkProductError, "work.revision_conflict"):
            self.product.revise(
                created["work_id"],
                base_revision_digest=first["digest"],
                content={"draft_question": "stale"})
        self.assertEqual(len(self.graph.nodes_of_type("Idea", limit=10)), 2)

    def test_real_suggestion_accept_and_undo_append_history(self):
        self.mission(
            "Improve durable Work reload persistence", "DRAFT_READY")
        created = self.product.create(
            text="Improve durable Work reload persistence",
            repo_root="/repos/widget", actor="brian")
        detail = self.product.get(created["work_id"])
        self.assertTrue(detail["suggestions"])
        suggestion = detail["suggestions"][0]
        source = self.graph.require(suggestion["source_ref"]["id"])
        self.assertEqual(source.type, "Mission")
        self.assertEqual(suggestion["source_ref"]["digest"], source.digest)

        accepted = self.product.accept_suggestion(
            created["work_id"], suggestion["id"],
            base_revision_digest=detail["revision"]["digest"])
        accepted_work = accepted["work"]
        self.assertTrue(accepted["undo_available"])
        self.assertEqual(
            accepted_work["content"]["accepted_suggestions"][0]["id"],
            suggestion["id"])
        self.assertEqual(accepted_work["content"]["draft_question"], "")
        self.assertEqual(accepted_work["related_builds"], [])

        undone = self.product.undo(
            created["work_id"],
            base_revision_digest=accepted_work["revision"]["digest"])
        self.assertEqual(undone["content"]["accepted_suggestions"], [])
        self.assertEqual(undone["revision"]["number"], 3)
        self.assertEqual(len(self.graph.nodes_of_type("Idea", limit=10)), 3)
        head = self.graph.require(undone["revision"]["id"])
        self.assertEqual(head.provenance["work_operation"], "undo")

    def test_planner_copies_exact_work_binding_into_mission_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            repo_root = Path(directory)
            subprocess.run(
                ["git", "init", "-q", str(repo_root)], check=True)
            (repo_root / "agentos").mkdir()
            (repo_root / "agentos/work_product.py").write_text(
                "# Placeholder Work product module.\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(repo_root), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(repo_root), "-c", "user.name=agentos-test",
                 "-c", "user.email=test@example.invalid", "commit", "-q",
                 "-m", "init"], check=True)
            created = self.product.create(
                text="Bind Work into a planned Build",
                repo_root=str(repo_root), actor="brian")
            binding = self.product.work_binding(created["work_id"].split("-", 1)[1])
            proposal = {"kind": "proposal", "text": "Ready.",
                        "requirements": [{"id": "R1", "text": "Bind Work into a planned Build"}],
                        "mission": {
                "covers": ["R1"],
                "goal": "Bind Work into a planned Build",
                "outcome": "The binding is approval-bound",
                "included_scope": ["Work binding"],
                "excluded_scope": ["unrelated changes"],
                "writable_paths": ["agentos/work_product.py"],
                "verification_commands": [
                    ["python3", "-m", "unittest",
                     "tests.test_work_product_api"]],
                "network": False,
                "limits": {"timeout_seconds": 1800, "max_files": 2,
                           "max_diff_lines": 300},
                "delivery": {"title": "Bind Work"},
                "success_criteria": ["The exact Work revision is recorded"],
                "risks": [], "size_judgment": "small-code", "executor": None,
                "planning_effort": None, "reviewer_tier": None,
            }}

            class Transport:
                engine_id = "stub"

                def run_turn(self, **_kwargs):
                    return OracleTurn(
                        "stub", "thread-1", json.dumps(proposal), 7, "")

            source = self.graph.require(created["revision"]["id"])
            planner = Planner(
                self.graph, {"stub": Transport()}, execution_engines={"codex"})
            with mock.patch(
                "agentos.oracle.planner.spec_gate.evaluate",
                return_value={"ready": True, "checks": []},
            ):
                result = planner.start(
                    idea_text=str(source.payload["text"]), repo_root=str(repo_root),
                    engine="stub", source_idea=source, work_binding=binding)

            conversation = self.graph.require(result["conversation_id"])
            mission = self.graph.require(result["mission_id"])
            self.assertEqual(conversation.payload["work_binding"], binding)
            self.assertEqual(mission.payload["work_binding"], binding)
            self.assertEqual(result["mission_digest"],
                             mission_digest(dict(mission.payload)))
            changed = {**dict(mission.payload), "work_binding": {
                **binding, "revision_digest": "different"}}
            self.assertNotEqual(mission_digest(changed),
                                result["mission_digest"])

    def test_bound_revision_prefers_recorded_binding_over_derived_edge(self):
        created = self.product.create(
            text="Bind an exact revision", repo_root="/repos/widget",
            actor="brian")
        root_id = created["work_id"].split("-", 1)[1]
        revised = self.product.revise(
            created["work_id"],
            base_revision_digest=created["revision"]["digest"],
            title="Bind an exact revision, narrowed")
        binding = self.product.work_binding(root_id)
        self.assertEqual(binding["revision_id"], revised["revision"]["id"])
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Bind an exact revision"}],
            "work_binding": dict(binding),
        }, {"creator": "oracle"})
        # the edge alone would resolve the ROOT; the binding names the HEAD
        self.graph.put_edge(conversation.id, root_id, "derived_from")
        snapshot = self.product._snapshot()
        late = self.product.create(
            text="Late Work", repo_root="/repos/widget", actor="brian")
        self.graph.put_edge(root_id, late["source_ref"]["id"], "supersedes")

        root = self.graph.require(root_id)
        g = self.product._work_graph(snapshot)
        bound = self.product._bound_revision(
            g, self.product._members(g, root, "Conversation"), root)
        self.assertEqual(bound.id, revised["revision"]["id"])

    def test_bound_revision_walks_the_conversation_revision_chain(self):
        created = self.product.create(
            text="Resolve through the revision chain",
            repo_root="/repos/widget", actor="brian")
        root_id = created["work_id"].split("-", 1)[1]
        origin = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Resolve through the chain"}],
        }, {"creator": "oracle"})
        self.graph.put_edge(
            origin.id, created["revision"]["id"], "derived_from")
        revised = self.graph.put_node("Conversation", {
            "turns": [
                {"role": "owner", "text": "Resolve through the chain"},
                {"role": "oracle", "kind": "message", "text": "Follow-up?"}],
        }, {"creator": "oracle"})
        self.graph.put_edge(revised.id, origin.id, "supersedes")

        root = self.graph.require(root_id)
        g = self.product._work_graph(self.product._snapshot())
        bound = self.product._bound_revision(
            g, self.product._members(g, root, "Conversation"), root)
        self.assertEqual(bound.id, created["revision"]["id"])

    def test_repeated_handle_reuses_active_planning_job(self):
        created = self.product.create(
            text="Plan this once", repo_root="/repos/widget", actor="brian")
        jobs = Jobs(self.service)
        try:
            job_id = jobs.submit(
                kind="plan_queued_idea",
                request={"idea_id": created["revision"]["id"]},
                launch=False)
            partial = self.graph.put_node(
                "Conversation", {
                    "turns": [
                        {"role": "owner", "text": "Plan this once"},
                        {"role": "oracle", "kind": "message",
                         "text": "1. Which constraint matters most?"},
                    ]},
                {"creator": "oracle"})
            self.graph.put_edge(
                partial.id, created["revision"]["id"], "derived_from")
            target = self.product.handle_target(
                created["work_id"],
                revision_digest=created["revision"]["digest"])
            self.assertEqual(target, {
                "kind": "planning",
                "conversation_id": None,
                "job_id": job_id,
                "work_id": created["work_id"],
            })
            detail = self.product.get(created["work_id"])
            self.assertEqual(detail["status"], "planning")
            self.assertEqual(
                detail["revision"]["digest"],
                created["revision"]["digest"])
        finally:
            jobs.close()

    def test_handle_selects_current_actionable_build_with_stable_fallback(self):
        created = self.product.create(
            text="Continue the current Build",
            repo_root="/repos/widget", actor="brian")
        root_id = created["work_id"].split("-", 1)[1]
        actionable = self.mission(
            "Current owner decision", "SPEC_READY",
            updated="2026-07-26T13:00:00Z")
        stopped = self.mission(
            "Stopped first attempt", "CANCELLED",
            updated="2026-07-26T12:00:00Z")
        self.graph.put_edge(actionable.id, root_id, "derived_from")
        self.graph.put_edge(stopped.id, root_id, "derived_from")

        with mock.patch.object(
                self.service, "show", wraps=self.service.show) as show:
            detail = self.product.get(created["work_id"])
        self.assertEqual(
            show.call_count, 0,
            "related Build ordering must not fan out through Build detail",
        )
        self.assertEqual(detail["status"], "building")
        self.assertEqual(
            [row["build_id"] for row in detail["related_builds"]],
            [f"build-{actionable.id}", f"build-{stopped.id}"],
        )
        self.assertEqual(
            self.product.handle_target(created["work_id"])["build"],
            detail["related_builds"][0],
        )
        self.assertEqual(detail["related_builds"][0]["status"], "building")
        # The native operational row records the database clock.
        self.assertEqual(
            detail["related_builds"][0]["updated_at"],
            self.row_updated_at(actionable),
        )
        listed = next(
            row for row in self.product.list()["work"]
            if row["work_id"] == created["work_id"]
        )
        self.assertEqual(listed["status"], "building")
        self.assertEqual(
            listed["related_builds"][0]["build_id"],
            f"build-{actionable.id}",
        )

        fallback_work = self.product.create(
            text="Inspect the latest settled Build",
            repo_root="/repos/widget", actor="brian")
        fallback_root = fallback_work["work_id"].split("-", 1)[1]
        failed = self.mission(
            "Earlier failed Build", "FAILED",
            updated="2026-07-26T14:00:00Z")
        latest_stopped = self.mission(
            "Latest stopped Build", "CANCELLED",
            updated="2026-07-26T15:00:00Z")
        self.graph.put_edge(failed.id, fallback_root, "derived_from")
        self.graph.put_edge(
            latest_stopped.id, fallback_root, "derived_from")

        first = self.product.handle_target(fallback_work["work_id"])["build"]
        second = self.product.handle_target(fallback_work["work_id"])["build"]
        self.assertEqual(first, second)
        self.assertEqual(first["build_id"], f"build-{latest_stopped.id}")
        self.assertEqual(first["status"], "stopped")

    def test_list_bounds_projection_for_250_roots_with_exact_total(self):
        for index in range(250):
            self.graph.put_node("Idea", {
                "text": f"Work {index:03d}",
                "repository_root": "/repos/widget",
                "status": "queued"}, {"creator": "test"})
        newest = self.graph.nodes_of_type("Idea", limit=3)
        with mock.patch.object(
                WorkProduct, "_project_candidate",
                wraps=self.product._project_candidate) as project, \
                mock.patch.object(
                    self.graph, "nodes_of_type",
                    wraps=self.graph.nodes_of_type) as nodes_of_type, \
                mock.patch.object(WorkProduct, "_root_detail") as detail, \
                mock.patch.object(WorkProduct, "_suggestions") as suggestions, \
                mock.patch("agentos.work_product.prior_art") as prior, \
                mock.patch.object(MissionService, "show") as show, \
                mock.patch.object(
                    MissionService, "mission_summary_page") as summary_page:
            page = self.product.list(limit=3)
        self.assertEqual(
            {key: page["pagination"][key] for key in
             ("limit", "returned", "total", "truncated")},
            {"limit": 3, "returned": 3, "total": 250, "truncated": True})
        self.assertEqual(
            [row["work_id"] for row in page["work"]],
            [f"idea-{node.id}" for node in newest])
        # SQLite read the open Decision page through nodes_of_type once. The
        # native store reads open Decisions in a scoped statement, so the
        # list reads no node type through nodes_of_type at all.
        nodes_of_type.assert_not_called()
        self.assertLessEqual(project.call_count, 3)
        for forbidden in (detail, suggestions, prior, show, summary_page):
            forbidden.assert_not_called()
        candidates, total, _ = self.product._list_candidates(3)
        self.assertEqual(total, 250)
        self.assertLessEqual(len(candidates), 4)

    def test_connected_activity_promotes_root_once_with_stable_id(self):
        created = self.product.create(
            text="Old durable Work", repo_root="/repos/widget", actor="brian")
        root_id = created["work_id"].split("-", 1)[1]
        revised = self.product.revise(
            created["work_id"],
            base_revision_digest=created["revision"]["digest"],
            title="Old durable Work revised")
        self.assertEqual(revised["work_id"], created["work_id"])
        self.product.create(
            text="Newer quiet note", repo_root="/repos/widget", actor="brian")
        mission = self.mission(
            "Old durable Work revised", "RUNNING",
            updated="2027-01-01T00:00:00Z")
        activity = self.graph.put_node("Event", {
            "kind": "workflow.transition", "at": "2027-01-01T00:00:00Z",
            "mission": mission.id, "state": "RUNNING",
        }, {"creator": "test"})
        self.graph.put_edge(mission.id, activity.id, "produced")
        self.graph.put_edge(mission.id, root_id, "derived_from")

        page = self.product.list(limit=10)
        self.assertEqual(page["pagination"], {
            "limit": 10, "returned": 2, "total": 2, "truncated": False})
        work_ids = [row["work_id"] for row in page["work"]]
        self.assertEqual(work_ids.count(created["work_id"]), 1)
        self.assertEqual(work_ids[0], created["work_id"])
        first = page["work"][0]
        self.assertEqual(first["updated_at"], "2027-01-01T00:00:00Z")
        self.assertEqual(first["status"], "building")
        self.assertEqual(first["related_builds"], [{
            "build_id": f"build-{mission.id}",
            "title": "Old durable Work revised",
            "status": "building", "status_label": "Building",
            "updated_at": self.row_updated_at(mission)}])

    def test_standalone_planning_conversation_is_listed_once(self):
        conversation = self.graph.put_node("Conversation", {
            "turns": [{"role": "owner", "text": "Plan the next thing"}],
            "engine": "stub"}, {"creator": "test"})
        self.record_conversation(conversation)
        page = self.product.list(limit=10)
        self.assertEqual(page["pagination"], {
            "limit": 10, "returned": 1, "total": 1, "truncated": False})
        row = page["work"][0]
        self.assertEqual(row["work_id"], f"conversation-{conversation.id}")
        self.assertEqual(row["status"], "planning")
        self.assertEqual(row["title"], "Plan the next thing")
        self.assertEqual(row["updated_at"], conversation.created_at)

    def test_over_100_standalone_missions_exact_total_and_newest_page(self):
        missions = [
            self.mission(
                f"Standalone build {index:03d}", "RUNNING",
                updated=f"2026-07-26T{10 + index // 60:02d}"
                        f":{index % 60:02d}:00Z")
            for index in range(150)
        ]
        page = self.product.list(limit=5)
        self.assertEqual(
            {key: page["pagination"][key] for key in
             ("limit", "returned", "total", "truncated")},
            {"limit": 5, "returned": 5, "total": 150, "truncated": True})
        self.assertEqual(
            [row["work_id"] for row in page["work"]],
            [f"build-{mission.id}" for mission in reversed(missions[-5:])])
        wide = self.product.list(limit=100)
        self.assertEqual(
            {key: wide["pagination"][key] for key in
             ("limit", "returned", "total", "truncated")},
            {"limit": 100, "returned": 100, "total": 150, "truncated": True})


class WorkProductHTTPSourceContractTest(unittest.TestCase):
    """Static module paths stay constrained to the explicit allowlist."""

    @classmethod
    def setUpClass(cls):
        cls.server = (
            Path(__file__).parents[1] / "agentos" / "server.py").read_text()

    def test_parallel_work_modules_are_allowlisted_without_path_traversal(self):
        self.assertIn(
            're.fullmatch(r"/work-[A-Za-z0-9-]+\\.js", route)', self.server)
        self.assertNotIn('route.lstrip("/"), "text/javascript', self.server.split(
            're.fullmatch(r"/work-[A-Za-z0-9-]+\\.js", route)', 1)[0])


class _WorkProductServer(NativeWorkCase):
    """One loopback server over a private PostgreSQL project per test class.

    The tests share one project and one server, as they shared one SQLite
    graph before. Every request carries the browser login the host links.
    """

    LOGIN = "work-owner@example.test"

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
        from contextlib import ExitStack
        from agentos.storage.blobs import BlobStore
        from agentos.storage.database import Database
        from agentos.storage.identity import IdentityAdmin
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.service import PostgresServicePersistence
        from agentos.storage.service_jobs import ServiceJobs
        from agentos.storage.workflow import WorkflowStore
        from tests.factories import make_service
        from tools.postgres_rehearsal import scoped_identity

        cls._resources = ExitStack()
        cls.root = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        cls.scope, _reader, cls.project, cls.private = scoped_identity(
            cls.admin, cls.__qualname__)
        cls.identities = IdentityAdmin(cls.admin)
        cls.database = Database(cls.runtime_dsn)
        cls._resources.callback(cls.database.close)
        cls.graph = ProjectGraph(cls.database, cls.scope, cls.project)
        cls.workflow = WorkflowStore(cls.database)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(cls.root / "blobs"),
            host=cls.identities.host(cls.scope.workspace, "work HTTP fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = make_service(cls.graph, cls.root, persistence=persistence)
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        cls.graph.runtime_config = {"browser_login": cls.LOGIN}
        with mock.patch("agentos.server._served_build", return_value={
                "commit": "a" * 40, "tree": "b" * 40, "exact": True,
                "expected_match": True, "reason": None}):
            handler = make_handler(cls.service, cls.jobs, ts_identity=cls.LOGIN,
                                   **http_authority(cls.graph))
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

    def request(self, path, *, method="GET", body=None, headers=None, login=True):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            method=method,
            data=(json.dumps(body).encode() if body is not None else None),
            headers={**({TS_LOGIN_HEADER: self.LOGIN} if login else {}),
                     **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                raw = response.read()
                content = response.headers.get("Content-Type", "")
                payload = (json.loads(raw) if "application/json" in content
                           else raw)
                return response.status, dict(response.headers), payload
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), json.loads(error.read())


def git_repository(root: Path, remote: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", remote], check=True)


class RepositoryIdentityTest(unittest.TestCase):
    """The repository registry trusts a root only on a positive live match."""

    git_repository = staticmethod(git_repository)

    def test_repository_identity_requires_positive_live_match(self):
        remote_a = "ssh://git@github.com/acme/anchor-a.git"
        remote_b = "ssh://git@github.com/acme/anchor-b.git"
        remote_c = "ssh://git@github.com/acme/unlinked-c.git"
        with tempfile.TemporaryDirectory(
                prefix="repository-identity-edge-") as root_name:
            root = Path(root_name)
            primary = root / "primary"
            second = root / "second"
            stale_other = root / "stale-other"
            no_origin = root / "no-origin"
            self.git_repository(primary, remote_a)
            self.git_repository(second, remote_b)
            self.git_repository(stale_other, remote_c)
            no_origin.mkdir()
            subprocess.run(
                ["git", "init", "-q", str(no_origin)], check=True)
            registry = RepositoryRegistry(root / "state")
            registry._save({
                "acme/anchor-a": {
                    "slug": "acme/anchor-a", "root": str(primary),
                    "source": "github", "status": "linked",
                },
                "acme/anchor-b": {
                    "slug": "acme/anchor-b", "root": str(second),
                    "source": "github", "status": "linked",
                },
            })
            discovered = [
                {"root": str(primary), "slug": "acme/anchor-a"},
                {"root": str(stale_other), "slug": "acme/anchor-a"},
                {"root": str(stale_other), "slug": "acme/anchor-a"},
                {"root": str(no_origin), "slug": "acme/anchor-a"},
            ]
            with mock.patch.object(
                    registry, "_observed_github_slug",
                    wraps=registry._observed_github_slug) as observed:
                listed = registry.list(discovered=discovered)
            self.assertEqual(observed.call_count, 2)
            by_root = {row["root"]: row for row in listed}
            self.assertEqual(
                by_root[str(stale_other)]["slug"], "acme/unlinked-c")
            self.assertIsNone(by_root[str(no_origin)]["slug"])
            canonical_aliases = {
                alias
                for row in listed if row.get("source") == "github"
                for alias in row.get("aliases") or []
            }
            self.assertNotIn(str(stale_other), canonical_aliases)
            self.assertNotIn(str(no_origin), canonical_aliases)

            subprocess.run([
                "git", "-C", str(primary), "remote", "set-url", "origin",
                remote_b,
            ], check=True)
            with mock.patch.object(
                    registry, "_observed_github_slug",
                    wraps=registry._observed_github_slug) as observed_anchor:
                with self.assertRaises(RepositoryError) as caught:
                    registry.canonical_root(primary)
            self.assertEqual(
                caught.exception.code,
                "repository.registered_root_origin_diverged")
            observed_anchor.assert_called()



class WorkProductHTTPTest(_WorkProductServer):
    """Browser identity, CSRF and repository-alias routes on the native server.

    The native server resolves request identity before the handler
    (agentos/storage/http_contexts.py): a request without the linked
    browser login is refused before any route runs."""

    git_repository = staticmethod(git_repository)

    def csrf(self):
        status, headers, _ = self.request("/work-preview")
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        return {"Cookie": cookie, "X-Agentos-Csrf": cookie.split("=", 1)[1],
                "Content-Type": "application/json"}

    def bind(self, *roots):
        """Enroll checkouts, as the native server serves only enrolled ones."""
        for root in roots:
            self.identities.bind_checkout(
                self.scope.workspace, self.service.registry.host, str(root), self.project)

    def test_csrf_less_product_post_is_forbidden(self):
        status, _, denied = self.request(
            "/api/v1/work", method="POST", body={"text": "No CSRF"})
        self.assertEqual((status, denied["error"]), (403, "csrf_required"))

    def test_valid_hmac_webhook_is_the_only_identity_bypass(self):
        raw = json.dumps({}).encode()
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Delivery": "work-product-auth-order",
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": "sha256=" + hmac.new(
                b"work-product-webhook-secret", raw,
                hashlib.sha256).hexdigest(),
        }
        with mock.patch.dict(os.environ, {
                "AGENTOS_GITHUB_WEBHOOK_SECRET": "work-product-webhook-secret"}):
            status, _, result = self.request(
                "/api/v1/github/webhook", method="POST",
                body={}, headers=headers, login=False)
            self.assertEqual(status, 200, result)
            status, _, denied = self.request(
                "/api/v1/work", method="POST",
                body={"text": "No identity"}, login=False)
            self.assertEqual(
                (status, denied["error"]), (403, "identity_required"))

    def test_get_product_routes_require_identity(self):
        routes = (
            "/api/v1/work",
            "/api/v1/work/missing",
            "/api/v1/builds",
            "/api/v1/builds/missing",
            "/api/v1/library/knowledge",
        )
        for route in routes:
            with self.subTest(route=route):
                status, _, denied = self.request(route, login=False)
                self.assertEqual(
                    (status, denied["error"]), (403, "identity_required"))

    def test_repository_choices_suppress_and_canonicalize_verified_aliases(self):
        from agentos.storage.service_jobs import ServiceJobs

        remote = "ssh://git@github.com/acme/repository-identity.git"
        alias = self.root / "deploy-checkout"
        primary = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="durable-primary-"))).resolve()
        alternate = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="durable-alternate-"))).resolve()
        for repository in (primary, alternate, alias):
            self.git_repository(repository, remote)
        registry = RepositoryRegistry(self.root)
        for managed in (
                alias,
                self.root / "planning-snapshots" / "job" / "worktree",
                Path("/private/tmp/agentos-recovery-deploy.fixture")):
            self.assertTrue(registry.is_managed_root(managed))
        self.assertFalse(registry.is_managed_root(alternate))
        registry._save({
            "acme/repository-identity": {
                "slug": "acme/repository-identity",
                "root": str(primary),
                "source": "github",
                "status": "linked",
                "linked_at": "2026-07-27T12:00:00Z",
                "defaults": {
                    "planning": "codex", "execution": "codex",
                    "review": "auto",
                },
            },
        })
        unresolved = self.root / "planning-snapshots" / "missing" / "worktree"
        unknown_custom = alternate / "missing-custom-root"
        self.bind(primary, alias, alternate, unresolved, unknown_custom)
        for repository in (alias, alternate):
            self.graph.put_node("Mission", {
                "goal": f"Observe {repository.name}",
                "repository": {
                    "root": str(repository),
                    "slug": "acme/repository-identity",
                },
            }, {"creator": "test"})
        canonical_id = ulid()
        self.workflow.create(
            self.graph.scope, self.graph.project, mission_id=canonical_id,
            goal="Canonical repository mission", key=canonical_id,
            mission_payload={
                "goal": "Canonical repository mission",
                "repository": {
                    "root": str(primary),
                    "slug": "acme/repository-identity",
                },
            })
        self.advance(canonical_id, *STATE_STEPS["RUNNING"])

        status, _, repositories = self.request("/api/v1/repos")
        self.assertEqual(status, 200)
        roots = [row["root"] for row in repositories]
        self.assertEqual(roots[0], str(primary))
        self.assertNotIn(str(alias), roots)
        self.assertNotIn(str(alternate), roots)
        self.assertCountEqual(
            next(row for row in repositories
                 if row["root"] == str(primary))["aliases"],
            [str(alias), str(alternate)],
        )
        shutil.rmtree(alias)

        csrf = self.csrf()
        status, _, work = self.request(
            "/api/v1/work", method="POST",
            body={"text": "Canonical Work", "repo_root": str(alias)},
            headers=csrf)
        self.assertEqual(status, 201, work)
        self.assertEqual(work["repository"]["root"], str(primary))
        status, _, alternate_work = self.request(
            "/api/v1/work", method="POST",
            body={"text": "Alternate Work", "repo_root": str(alternate)},
            headers=csrf)
        self.assertEqual(status, 201, alternate_work)
        self.assertEqual(alternate_work["repository"]["root"], str(primary))

        status, _, backlog = self.request(
            "/api/v1/backlog", method="POST",
            body={"text": "Canonical backlog", "repo_root": str(alias)},
            headers=csrf)
        self.assertEqual(status, 200, backlog)
        self.assertEqual(backlog["payload"]["repository_root"], str(primary))

        # Each native request composes its own service and job runner, so
        # the patches apply to their classes.
        with mock.patch.object(MissionService, "check_engine_mix", return_value={}), \
                mock.patch.object(ServiceJobs, "launch"):
            status, _, planned = self.request(
                "/api/v1/ideas", method="POST",
                body={"text": "Canonical idea", "repo_root": str(alias)},
                headers=csrf)
        self.assertEqual(status, 202, planned)
        self.assertEqual(
            self.jobs.get(planned["job_id"])["request"]["repo_root"],
            str(primary),
        )

        encoded_alias = urllib.parse.quote(str(alias), safe="")
        status, _, mission_page = self.request(
            f"/api/v1/missions?repo_root={encoded_alias}")
        self.assertEqual(status, 200, mission_page)
        self.assertEqual(
            [row["mission_id"] for row in mission_page["missions"]],
            [canonical_id],
        )
        encoded_alternate = urllib.parse.quote(str(alternate), safe="")
        status, _, alternate_page = self.request(
            f"/api/v1/missions?repo_root={encoded_alternate}")
        self.assertEqual(status, 200, alternate_page)
        self.assertEqual(
            [row["mission_id"] for row in alternate_page["missions"]],
            [canonical_id],
        )

        encoded_unresolved = urllib.parse.quote(str(unresolved), safe="")
        status, _, rejected_read = self.request(
            f"/api/v1/missions?repo_root={encoded_unresolved}")
        self.assertEqual(
            (status, rejected_read["error"]),
            (400, "repository.managed_alias_unresolved"),
        )
        status, _, custom_page = self.request(
            "/api/v1/missions?repo_root="
            + urllib.parse.quote(str(unknown_custom), safe=""))
        self.assertEqual((status, custom_page["missions"]), (200, []))
        status, _, custom_work = self.request(
            "/api/v1/work", method="POST",
            body={"text": "Custom Work", "repo_root": str(unknown_custom)},
            headers=csrf)
        self.assertEqual(status, 201, custom_work)
        self.assertEqual(custom_work["repository"]["root"], str(unknown_custom))

        ideas_before = len(self.graph.nodes_of_type("Idea", limit=1000))
        jobs_before = len(self.jobs.snapshot())
        rejected_routes = (
            ("/api/v1/work", "Rejected Work"),
            ("/api/v1/backlog", "Rejected backlog"),
            ("/api/v1/ideas", "Rejected idea"),
        )
        with mock.patch.object(MissionService, "check_engine_mix", return_value={}):
            for route, text in rejected_routes:
                status, _, rejected = self.request(
                    route, method="POST",
                    body={"text": text, "repo_root": str(unresolved)},
                    headers=csrf)
                self.assertEqual(
                    (status, rejected["error"]),
                    (400, "repository.managed_alias_unresolved"),
                )

        agent_headers = {
            "Authorization": f"Bearer {self.enroll_agent(f'repository-agent-{ulid()}')}",
            "Content-Type": "application/json",
        }
        status, _, agent_page = self.request(
            f"/api/agent/v1/missions?repo_root={encoded_alias}",
            headers=agent_headers, login=False)
        self.assertEqual(status, 200, agent_page)
        self.assertEqual(
            [row["mission_id"] for row in agent_page["missions"]],
            [canonical_id],
        )
        status, _, rejected_agent_read = self.request(
            f"/api/agent/v1/missions?repo_root={encoded_unresolved}",
            headers=agent_headers, login=False)
        self.assertEqual(
            (status, rejected_agent_read["error"]),
            (400, "repository.managed_alias_unresolved"),
        )
        for route in ("/api/agent/v1/backlog", "/api/agent/v1/ideas"):
            status, _, rejected = self.request(
                route, method="POST",
                body={"text": "Rejected agent request",
                      "repo_root": str(unresolved)},
                headers=agent_headers, login=False)
            self.assertEqual(
                (status, rejected["error"]),
                (400, "repository.managed_alias_unresolved"),
            )
        self.assertEqual(
            len(self.graph.nodes_of_type("Idea", limit=1000)), ideas_before)
        self.assertEqual(len(self.jobs.snapshot()), jobs_before)

    def test_http_create_list_detail_not_found_and_csrf(self):
        status, _, page = self.settled(lambda: self.request("/api/v1/work?limit=10"))
        self.assertEqual((status, page["work"]), (200, []))

        self.bind("/repo")
        status, _, denied = self.request(
            "/api/v1/work", method="POST",
            body={"text": "New Work", "repo_root": "/repo"})
        self.assertEqual((status, denied["error"]), (403, "csrf_required"))

        csrf = self.csrf()
        status, _, created = self.request(
            "/api/v1/work", method="POST",
            body={"text": "New Work", "repo_root": "/repo"}, headers=csrf)
        self.assertEqual(status, 201, created)
        self.assertEqual(created["title"], "New Work")

        status, _, detail = self.request(
            f"/api/v1/work/{created['work_id']}")
        self.assertEqual((status, detail["work_id"]),
                         (200, created["work_id"]))
        status, _, revised = self.request(
            f"/api/v1/work/{created['work_id']}/revisions", method="POST",
            body={
                "base_revision_digest": detail["revision"]["digest"],
                "content": {"draft_question": "Keep this after reload"},
            }, headers=csrf)
        self.assertEqual(status, 201)
        self.assertEqual(revised["work_id"], created["work_id"])
        self.assertEqual(
            revised["content"]["draft_question"], "Keep this after reload")
        status, _, conflict = self.request(
            f"/api/v1/work/{created['work_id']}/revisions", method="POST",
            body={
                "base_revision_digest": detail["revision"]["digest"],
                "content": {"draft_question": "stale"},
            }, headers=csrf)
        self.assertEqual((status, conflict["error"]),
                         (409, "work.revision_conflict"))
        status, _, handoff_conflict = self.request(
            f"/api/v1/work/{created['work_id']}/handle", method="POST",
            body={"revision_digest": detail["revision"]["digest"]},
            headers=csrf)
        self.assertEqual((status, handoff_conflict["error"]),
                         (409, "work.revision_conflict"))
        status, _, missing = self.request("/api/v1/work/idea-missing")
        self.assertEqual((status, missing), (404, {
            "error": "work.not_found", "detail": "Work does not exist"}))




class WorkProductAgentTwinHTTPTest(_WorkProductServer):
    """Agent API Work and Build twins match their browser routes."""

    def setUp(self):
        self.TOKEN = self.enroll_agent(f"work-agent-{ulid()}")

    def agent(self, path, *, method="GET", body=None, token=None, key=None):
        headers = {"Authorization": f"Bearer {token or self.TOKEN}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        return self.request(path, method=method, body=body, headers=headers)

    def test_agent_reads_match_browser_twins_without_csrf(self):
        idea = self.service.queue_idea("Twin Work", "/repos/widget", "test")
        mission = self.mission("Twin Build", "MERGED")
        cases = (
            ("/work?limit=10", 200, None),
            (f"/work/idea-{idea['id']}", 200, None),
            ("/work/idea-missing", 404, "work.not_found"),
            ("/work?limit=0", 400, "work.limit_invalid"),
            ("/builds?limit=10", 200, None),
            (f"/builds/{mission.id}", 200, None),
            ("/builds/missing", 404, "build.not_found"),
            ("/builds?limit=0", 400, "build.limit_invalid"),
        )
        for suffix, status, error in cases:
            with self.subTest(route=suffix):
                browser = self.settled(lambda: self.request("/api/v1" + suffix))
                agent = self.settled(lambda: self.agent("/api/agent/v1" + suffix))
                self.assertEqual(browser[0], status)
                self.assertEqual((agent[0], agent[2]), (browser[0], browser[2]))
                if error:
                    self.assertEqual(agent[2]["error"], error)
        self.assertIn(f"idea-{idea['id']}", [
            row["work_id"] for row in self.settled(lambda: self.agent(
                "/api/agent/v1/work?limit=10"))[2]["work"]])

    def test_readiness_corrections_of_a_conversation_are_readable(self):
        root = self.graph.put_node("Conversation", {"engine": "stub", "turns": []}, {"creator": "test"})
        head = self.graph.put_node("Conversation", {"engine": "stub", "turns": [{}]}, {"creator": "test"})
        self.graph.put_edge(head.id, root.id, "supersedes")
        for index, conversation in enumerate((root.id, head.id, "conv-other")):
            self.graph.put_node("Event", {
                "kind": "oracle.readiness_correction", "engine": "stub",
                "conversation_id": conversation,
                "blocking_check_ids": ["planning_consistency"],
                "blocking": [{"id": "planning_consistency", "severity": "blocking",
                              "remedy": f"fix {index}", "findings": []}],
                "corrective_reply": f"correct {index}", "restored": [{"field": "outcome"}],
                "accepted": index == 1, "outcome": "accepted" if index == 1 else "still_blocked",
            }, {"creator": "oracle"})
        # The root id finds the correction recorded on the superseding head too.
        status, _, payload = self.agent(f"/api/agent/v1/conversations/{root.id}/readiness")
        self.assertEqual(status, 200)
        self.assertEqual(payload["conversation_id"], root.id)
        self.assertEqual(payload["chain"], sorted([root.id, head.id]))
        self.assertEqual([row["corrective_reply"] for row in payload["corrections"]],
                         ["correct 1", "correct 0"], "newest first, this conversation chain only")
        self.assertEqual(payload["corrections"][0]["conversation_id"], head.id)
        self.assertEqual(payload["corrections"][0]["blocking"][0]["remedy"], "fix 1")
        self.assertEqual(payload["corrections"][0]["restored"], [{"field": "outcome"}])
        self.assertTrue(payload["corrections"][0]["accepted"])
        self.assertEqual(self.agent("/api/agent/v1/conversations/none/readiness")[2]["corrections"], [])
        self.assertNotEqual(self.agent(f"/api/agent/v1/conversations/{root.id}/readiness", token="wrong")[0], 200)

    def test_agent_reads_reject_a_wrong_bearer(self):
        for path in ("/work", "/work/idea-missing",
                     "/builds", "/builds/missing"):
            with self.subTest(path=path):
                status, _, denied = self.agent(
                    "/api/agent/v1" + path, token="wrong")
                self.assertEqual(
                    (status, denied["error"]), (401, "unauthorized"))

    def test_agent_handle_plans_once_under_one_idempotency_key(self):
        created = self.service.queue_idea(
            "Plan this agent Work", "/repos/widget", "test")
        work_id = f"idea-{created['id']}"
        body = {"revision_digest": created["digest"],
                "actor": "caller-controlled"}
        # Each native request composes its own service and job runner, so
        # the patches apply to their classes.
        from agentos.storage.service_jobs import ServiceJobs
        with mock.patch.object(ServiceJobs, "launch") as launch, \
                mock.patch.object(MissionService, "check_engine_mix"), \
                mock.patch(
                    "agentos.repositories.RepositoryRegistry."
                    "has_managed_planning_source", return_value=False):
            status, _, accepted = self.agent(
                f"/api/agent/v1/work/{work_id}/handle", method="POST",
                body=body, key="agent-handle-1")
            self.assertEqual(status, 202, accepted)
            self.assertEqual(
                (accepted["status"], accepted["work_id"],
                 accepted["revision"]["digest"]),
                ("planning_requested", work_id, created["digest"]))
            launch.assert_called_once_with(accepted["job_id"])
            replay_status, _, replayed = self.agent(
                f"/api/agent/v1/work/{work_id}/handle", method="POST",
                body=body, key="agent-handle-1")
            self.assertEqual((replay_status, replayed), (202, accepted))
            launch.assert_called_once()
        job = self.jobs.get(accepted["job_id"])
        # The server records the authenticated principal, never the body's actor.
        self.assertEqual(job["request"]["actor"], self.agent_principal)
        self.assertEqual(job["request"]["idea_id"], created["id"])
        self.assertEqual(
            [row["job_id"] for row in self.jobs.snapshot()
             if (row.get("association") or {}).get("id") == created["id"]],
            [accepted["job_id"]])

    def test_agent_work_suggestion_accept_and_undo_are_native_twins(self):
        goal = "Preserve native suggestion parity for the zebra workflow"
        mission = self.mission(goal, "DRAFT_READY")
        # The native server serves a repository only once it is enrolled.
        self.identities.bind_checkout(
            self.scope.workspace, self.service.registry.host, "/repos/widget", self.project)
        create_status, _, created = self.agent(
            "/api/agent/v1/work", method="POST",
            body={"text": goal, "repo_root": "/repos/widget"},
            key="native-suggestion-create")
        self.assertEqual(create_status, 201, created)
        suggestion = next(
            row for row in created["suggestions"]
            if row["source_ref"]["id"] == mission.id)

        accept_status, _, accepted = self.agent(
            f"/api/agent/v1/work/{created['work_id']}"
            f"/suggestions/{suggestion['id']}/accept", method="POST",
            body={"base_revision_digest": created["revision"]["digest"],
                  "actor": "untrusted-body-actor"},
            key="native-suggestion-accept")
        self.assertEqual(accept_status, 201, accepted)
        self.assertTrue(accepted["undo_available"])
        accepted_work = accepted["work"]
        self.assertEqual(accepted_work["revision"]["number"], 2)
        self.assertEqual(
            accepted_work["content"]["accepted_suggestions"][0]["id"],
            suggestion["id"])
        # The server records the authenticated principal, never the body's actor.
        accepted_source = self.graph.require(accepted_work["source_ref"]["id"])
        self.assertEqual(accepted_source.provenance["creator"], self.agent_principal)

        undo_status, _, undone = self.agent(
            f"/api/agent/v1/work/{created['work_id']}/undo", method="POST",
            body={"base_revision_digest": accepted_work["revision"]["digest"],
                  "actor": "untrusted-body-actor"},
            key="native-suggestion-undo")
        self.assertEqual(undo_status, 201, undone)
        self.assertEqual(undone["revision"]["number"], 3)
        self.assertEqual(undone["content"]["accepted_suggestions"], [])
        undone_source = self.graph.require(undone["source_ref"]["id"])
        self.assertEqual(undone_source.provenance["creator"], self.agent_principal)

    def test_agent_handle_stale_digest_and_unknown_work(self):
        created = self.service.queue_idea(
            "Stale agent Work", "/repos/widget", "test")
        status, _, conflict = self.agent(
            f"/api/agent/v1/work/idea-{created['id']}/handle", method="POST",
            body={"revision_digest": "stale"})
        self.assertEqual((status, conflict["error"], conflict["service_code"]),
                         (409, "work.revision_conflict",
                          "work.revision_conflict"))
        self.assertEqual(conflict["detail"]["revision_digest"],
                         created["digest"])
        status, _, missing = self.agent(
            "/api/agent/v1/work/idea-missing/handle", method="POST", body={})
        self.assertEqual((status, missing["error"]), (404, "work.not_found"))
        self.assertEqual(
            [row for row in self.jobs.snapshot()
             if (row.get("association") or {}).get("id") == created["id"]],
            [])


if __name__ == "__main__":
    unittest.main()


class DefaultPlanningEngineTest(NativeGraphCase):
    """The web handoff must not route Builds into a dead default engine."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(refuse_sqlite_graph())

    def _service_with_canaries(self, results):
        from agentos.engine_health import record_canary_event
        from agentos.storage.project_graph import ProjectGraph
        import time as _time
        # Each call starts from a project with no canary history.
        workspace = self.scope.workspace
        project = self.identities.project(workspace, f"canaries-{ulid()}")
        self.identities.membership(workspace, project, self.scope.principal, "owner")
        self.graph = ProjectGraph(self.database, self.scope, project)
        service = self.make_service()
        service.engines = {name: object() for name in results}
        for name, passed in results.items():
            record_canary_event(self.graph, {
                "engine": name, "passed": passed, "latency_ms": 5,
                "observed_at": _time.time(),
                **({} if passed else
                   {"failure_kind": "nonzero_exit", "error": "x"}),
            })
        return service

    def test_claude_is_default_while_alive(self):
        from agentos.server import default_planning_engine
        service = self._service_with_canaries(
            {"codex": True, "claude": True})
        self.assertEqual(default_planning_engine(service), "claude")

    def test_dead_claude_routes_to_the_next_live_vendor_in_order(self):
        from agentos.server import default_planning_engine
        service = self._service_with_canaries(
            {"claude": False, "codex": True, "kimi": True})
        self.assertEqual(default_planning_engine(service), "codex")
        service = self._service_with_canaries(
            {"claude": False, "codex": False, "kimi": True, "grok": True})
        self.assertEqual(default_planning_engine(service), "grok")

    def test_no_live_canaries_fall_back_to_claude_when_configured(self):
        from agentos.server import default_planning_engine
        service = self._service_with_canaries(
            {"codex": False, "claude": False})
        self.assertEqual(default_planning_engine(service), "claude")

    def test_no_live_canaries_without_claude_keep_codex(self):
        from agentos.server import default_planning_engine
        service = self._service_with_canaries({"codex": False, "kimi": False})
        self.assertEqual(default_planning_engine(service), "codex")


WORK_CONTRACT_ROOT = Path(__file__).parent / "fixtures" / "work_contract"


def work_contract_cases():
    """Named top-level response fields are shared by all three consumers.

    Bodies deliberately omit volatile timestamps, generated digests and other
    fields outside this contract. The API checks every named field exactly.
    """
    return [case for name in ("lifecycle", "errors", "eligibility")
            for case in json.loads((WORK_CONTRACT_ROOT / f"{name}.json").read_text())]


def assert_work_contract(test, case, status, payload):
    """Validate the fields consumers read as well as the recorded values."""
    route = urllib.parse.urlsplit(case["route"]).path
    if case["status"] >= 400:
        required = {"error"}
    elif route.endswith("/work"):
        required = {"work", "pagination"}
    elif route.endswith("/builds"):
        required = {"builds", "pagination"}
    elif "/builds/" in route:
        required = {"id", "state", "current_action"}
    else:
        required = {"work_id", "title", "status"}
    test.assertLessEqual(required, case["body"].keys())
    test.assertEqual(status, case["status"])
    for field, value in case["body"].items():
        test.assertIn(field, payload)
        test.assertEqual(payload[field], value, field)


def renamed_work_contract_case():
    case = copy.deepcopy(next(case for case in work_contract_cases()
                              if case["name"] == "build_detail"))
    case["body"]["renamed_state"] = case["body"].pop("state")
    return case


class WorkContractTest(NativeWorkCase):
    """Exercise real agent handlers with the existing socket-free wire harness."""

    def setUp(self):
        super().setUp()
        self.jobs = Jobs()
        self.addCleanup(self.jobs.close)
        self.token = self.enroll_agent("contract-agent")
        with mock.patch("agentos.server._served_build", return_value={}):
            self.handler = make_handler(self.service, self.jobs, ts_identity=None,
                                        **http_authority(self.graph))
        self.addCleanup(self.handler.close_contexts)

    def seed_contract(self, scenario):
        if scenario == "work":
            self.graph.put_node("Idea", {"text": "Contract Work", "status": "queued",
                                        "repo_root": "/repos/widget"},
                                {"creator": "test"}, node_id="contract-work")
        elif scenario != "empty":
            state = {"merged": "MERGED", "awaiting_approval": "SPEC_READY"}.get(scenario, "RUNNING")
            mission = self.mission("Contract Build", state, mission_id="contract-build")
            if scenario == "awaiting_approval":
                decision = self.graph.put_node("Decision", {
                    "question": "Proceed?", "options": ["approve", "reject"]},
                    {"creator": "test"}, node_id="contract-decision")
                self.graph.put_edge(decision.id, mission.id, "decides")

    def contract_request(self, case):
        """One agent request, repeated while the cold Work projection builds."""
        return self.settled(lambda: self._contract_request(case))

    def _contract_request(self, case):
        encoded = json.dumps(case["request"]).encode() if "request" in case else b""
        token = "wrong" if case["status"] == 401 else self.token
        wire = (f"{case['method']} {case['route']} HTTP/1.0\r\nHost: localhost\r\n"
                f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\n\r\n").encode() + encoded
        output = io.BytesIO()
        connection = mock.Mock()
        connection.makefile.return_value = io.BytesIO(wire)
        connection.sendall.side_effect = output.write
        self.handler(connection, ("127.0.0.1", 12345), mock.Mock())
        headers, payload = output.getvalue().split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(payload)

    def test_shared_agent_contract(self):
        # Each case starts with its own graph, so list fixtures remain isolated.
        for case in work_contract_cases():
            with self.subTest(case=case["name"]):
                instance = WorkContractTest("test_shared_agent_contract")
                instance.setUp()
                try:
                    instance.seed_contract(case["scenario"])
                    status, payload = instance.contract_request(case)
                    assert_work_contract(self, case, status, payload)
                finally:
                    instance.doCleanups()
                    instance.tearDown()

    def test_shared_contract_rejects_renamed_field(self):
        case = renamed_work_contract_case()
        self.seed_contract(case["scenario"])
        status, payload = self.contract_request(case)
        with self.assertRaises(AssertionError):
            assert_work_contract(self, case, status, payload)
