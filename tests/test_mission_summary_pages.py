"""Characterization of MissionSummaryPages on the native graph: the class is
constructed directly with injected fakes for the service-owned projections
(recovery hint, admission, host context), over a MissionService built on the
disposable PostgreSQL fixture — the mechanical proof that it stays
self-contained. Recovery successors and decisions come from the page's own
batched graph facts, so the fixtures record them as graph relations.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from agentos import policy as policy_mod
from agentos.service import (
    MISSION_PAGE_DEFAULT_LIMIT, MISSION_PAGE_MAX_LIMIT, MissionPageError,
    MissionSummaryPages)
from agentos.workflow import COMMAND, ObservedEvent, WorkflowCommand, trigger_kind
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class MissionSummaryPagesTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        # Page bounds read owner policy from the process-default store; pin
        # it to this test's state root, never a live override file.
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "state")}))
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)
        self.service = self.make_service()
        self.recovery_hints: dict[str, dict] = {}
        self.sequence = 0

    # -- fakes ---------------------------------------------------------

    def _recovery_hint(self, mission_id: str) -> dict:
        return self.recovery_hints.get(
            mission_id, {"mission_id": mission_id, "kind": None})

    @staticmethod
    def _unused(mission_id: str) -> None:
        raise AssertionError("native pages read this from batched graph facts")

    @staticmethod
    def _host_context(host: str, engine: str) -> dict:
        return {"host": host, "engine": engine, "pool": f"{host}/{engine}"}

    @staticmethod
    def _admission_projection(mission_id, payload, row, *, provisional=False):
        return {
            "status": "needs_you" if provisional else "immediate",
            "mission_id": mission_id,
        }

    def _pages(self) -> MissionSummaryPages:
        return MissionSummaryPages(
            graph=self.graph,
            recovery_hint=self._recovery_hint,
            admission_projection=self._admission_projection,
            mission_settlement=self.service._mission_settlement,
            known_recovery_successor=self._unused,
            recovery_decision_id=self._unused,
            host_context=self._host_context,
            mission_row=lambda mission_id: {"run_id": None},
        )

    # -- fixtures --------------------------------------------------------

    def _mission(self, *steps, payload: dict | None = None,
                 run_id: str | None = None) -> str:
        """A workflow-owned Mission walked through `steps` (to_state, trigger).

        Missions are written in call order, so later ones carry a later
        `updated_at` and sort first.
        """
        self.sequence += 1
        mission_id = f"mission-{self.sequence:03d}"
        self.mission(mission_id, goal="fixture", payload=payload)
        for version, (state, trigger) in enumerate(steps):
            request = WorkflowCommand if trigger_kind(trigger) == COMMAND else ObservedEvent
            self.workflow.apply(self.graph.scope, self.graph.project, request(
                mission_id=mission_id, to_state=state, trigger=trigger,
                expected_version=version, run_id=run_id), key=f"{mission_id}:{version}")
        return mission_id

    def _run(self, *, execution_host: str = "local",
             allocation: dict | None = None) -> str:
        payload = {"execution_host": execution_host}
        if allocation is not None:
            payload["allocation"] = allocation
        return self.graph.put_node("Run", payload, {"creator": "test"}).id

    def _closed_without_merge_fixture(self, run_id: str) -> None:
        """A closed-without-merge receipt for `run_id`, following the exact
        join shape `closed_without_merge_runs` scans for."""
        pr = self.graph.put_node("PullRequest", {}, {"creator": "test"})
        receipt = self.graph.put_node("Receipt", {
            "effect": "pull_request_closed", "run": run_id,
            "pull_request_state": "CLOSED", "merged": False,
        }, {"creator": "test"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of", kind="asserted")
        self.graph.put_edge(run_id, pr.id, "delivered_as", kind="asserted")

    # -- summary page: states, needs-you overlay, settlement -------------

    def test_summary_page_reflects_states_admission_and_settlement(self):
        cancelled_id = self._mission(("CANCELLED", "cancel"))
        successor = self.graph.put_node(
            "Mission", {"goal": "successor"}, {"creator": "test"})
        self.graph.put_edge(successor.id, cancelled_id, "supersedes", kind="asserted")

        merged_run = self._run()
        merged_id = self._mission(
            ("APPROVED", "approve"), ("RUNNING", "launch"),
            ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
            ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"),
            run_id=merged_run)

        spec_ready_id = self._mission()

        running_run = self._run(execution_host="remote")
        event = self.graph.put_node("Event", {"kind": "test"}, {"creator": "test"})
        self.graph.put_edge(running_run, event.id, "produced", kind="asserted")
        running_id = self._mission(
            ("APPROVED", "approve"), ("RUNNING", "launch"),
            run_id=running_run, payload={"engine": "codex"})
        decision = self.graph.put_node(
            "Decision", {"kind": "fix_exhausted_disposition"}, {"creator": "test"})
        self.graph.put_edge(decision.id, running_id, "decides", kind="asserted")
        self.recovery_hints[running_id] = {"mission_id": running_id, "kind": "retry"}

        pages = self._pages()
        page = pages.mission_summary_page()
        by_id = {row["mission_id"]: row for row in page["missions"]}

        running_row = by_id[running_id]
        self.assertEqual(running_row["state"], "RUNNING")
        self.assertEqual(running_row["execution_host"], "remote")
        self.assertEqual(running_row["event_count"], 1)
        self.assertEqual(running_row["admission"]["status"], "immediate")
        self.assertEqual(running_row["host_context"],
                         {"host": "remote", "engine": "codex", "pool": "remote/codex"})
        self.assertEqual(running_row["recovery_hint"],
                         {"mission_id": running_id, "kind": "retry"})
        self.assertEqual(running_row["decision_id"], decision.id)

        spec_ready_row = by_id[spec_ready_id]
        self.assertEqual(spec_ready_row["admission"]["status"], "needs_you")
        self.assertEqual(spec_ready_row["execution_host"], "local")
        self.assertEqual(spec_ready_row["event_count"], 0)

        merged_row = by_id[merged_id]
        self.assertTrue(merged_row["merged"])
        self.assertEqual(merged_row["displayed_state"], "MERGED")

        cancelled_row = by_id[cancelled_id]
        self.assertFalse(cancelled_row["merged"])
        self.assertEqual(cancelled_row["superseded_by"], successor.id)

        # Deterministic (updated_at, mission_id) descending order.
        self.assertEqual(
            [row["mission_id"] for row in page["missions"]],
            [running_id, spec_ready_id, merged_id, cancelled_id])

    def test_closed_without_merge_marks_only_the_exact_run(self):
        open_run = self._run()
        open_id = self._mission(
            ("APPROVED", "approve"), ("RUNNING", "launch"),
            ("CANCELLED", "cancel"), run_id=open_run)

        closed_run = self._run()
        self._closed_without_merge_fixture(closed_run)
        closed_id = self._mission(
            ("APPROVED", "approve"), ("RUNNING", "launch"),
            ("CANCELLED", "cancel"), run_id=closed_run)

        pages = self._pages()
        rows = [
            {"mission_id": closed_id, "run_id": closed_run, "state": "CANCELLED"},
            {"mission_id": open_id, "run_id": open_run, "state": "CANCELLED"},
        ]
        self.assertEqual(pages._closed_without_merge_runs(rows), {closed_run})

        page = pages.mission_summary_page(include_closed_without_merge=True)
        by_id = {row["mission_id"]: row for row in page["missions"]}
        self.assertTrue(by_id[closed_id]["closed_without_merge"])
        self.assertFalse(by_id[open_id]["closed_without_merge"])

        # Omitted entirely when the caller does not opt in.
        default_page = pages.mission_summary_page()
        self.assertNotIn(
            "closed_without_merge", default_page["missions"][0])

    # -- cursor encode/decode round-trip + invalid-cursor refusal --------

    def test_cursor_round_trips_and_refuses_a_malformed_token(self):
        pages = self._pages()
        cursor = pages._encode_mission_cursor("2026-01-01T00:00:00Z", "m-1")
        self.assertEqual(
            pages._decode_mission_cursor(cursor),
            ("2026-01-01T00:00:00Z", "m-1"))

        with self.assertRaises(MissionPageError) as caught:
            pages._decode_mission_cursor("not a real cursor!!")
        self.assertEqual(caught.exception.code, "mission_page.cursor_invalid")

        with self.assertRaises(MissionPageError) as caught:
            pages.mission_summary_page(cursor="not a real cursor!!")
        self.assertEqual(caught.exception.code, "mission_page.cursor_invalid")

        # A well-formed token whose bound the native keyset cannot read is
        # the same stable client error, never a restart from the top.
        unreadable = pages._encode_mission_cursor("not a timestamp", "m-1")
        with self.assertRaises(MissionPageError) as caught:
            pages.mission_summary_page(cursor=unreadable)
        self.assertEqual(caught.exception.code, "mission_page.cursor_invalid")

    def test_cursor_past_the_last_row_yields_an_empty_tail(self):
        self._mission()
        pages = self._pages()
        beyond = pages._encode_mission_cursor("2000-01-01T00:00:00.000000Z", "z")
        page = pages.mission_summary_page(cursor=beyond)
        self.assertEqual(page["missions"], [])
        self.assertFalse(page["pagination"]["has_more"])
        self.assertIsNone(page["pagination"]["next_cursor"])

    # -- page-limit resolution bounds -------------------------------------

    def test_page_limit_resolution_bounds(self):
        pages = self._pages()
        self.assertEqual(
            pages._resolve_page_limit(None), MISSION_PAGE_DEFAULT_LIMIT)
        self.assertEqual(
            pages._resolve_page_limit(MISSION_PAGE_MAX_LIMIT),
            MISSION_PAGE_MAX_LIMIT)
        self.assertEqual(pages._resolve_page_limit(1), 1)

        for bad in (0, -1, MISSION_PAGE_MAX_LIMIT + 1, "abc"):
            with self.subTest(limit=bad):
                with self.assertRaises(MissionPageError) as caught:
                    pages._resolve_page_limit(bad)
                self.assertEqual(caught.exception.code,
                                 "mission_page.limit_invalid")

    # -- execution-row snapshot token stability ---------------------------

    def test_execution_snapshot_token_is_stable_then_moves_on_mutation(self):
        mission_id = self._mission()
        pages = self._pages()
        first = pages.mission_execution_page()["snapshot_token"]
        second = pages.mission_execution_page()["snapshot_token"]
        self.assertEqual(first, second)
        self.assertRegex(first, r"^sha256:[0-9a-f]{64}$")

        # A new ownership edge between an existing Mission and Run moves it.
        run_id = self._run()
        self.graph.put_edge(mission_id, run_id, "executed_as", kind="asserted")
        third = pages.mission_execution_page()["snapshot_token"]
        self.assertNotEqual(first, third)

        # So does a mission row write.
        self._mission()
        self.assertNotEqual(
            third, pages.mission_execution_page()["snapshot_token"])

    def test_execution_page_carries_a_stable_snapshot_and_run_allocation(self):
        allocation = {
            "repository_root": "/repo", "base_commit": "a" * 40,
            "branch_name": "work", "worktree_path": "/repo/.worktrees/w",
        }
        run_id = self._run(allocation=allocation)
        mission_id = self._mission(
            ("APPROVED", "approve"), ("RUNNING", "launch"), run_id=run_id,
            payload={"repository": {
                "root": "/repo", "slug": "acme/repo", "base_branch": "main"}})
        self.graph.put_edge(mission_id, run_id, "executed_as", kind="asserted")

        pages = self._pages()
        page = pages.mission_execution_page()
        self.assertEqual(page["projection"], "execution")
        self.assertTrue(page["snapshot_token"].startswith("sha256:"))
        self.assertTrue(page["integrity"]["chain_healthy"])
        row = page["missions"][0]
        self.assertEqual(row["mission_id"], mission_id)
        self.assertEqual(row["repository"],
                         {"root": "/repo", "slug": "acme/repo", "base_branch": "main"})
        self.assertEqual(row["runs"], [{
            "run_id": run_id,
            "execution_context": {
                "repository_root": "/repo", "base_commit": "a" * 40,
                "branch_name": "work", "worktree_path": "/repo/.worktrees/w",
            },
        }])

    # -- the native page is one fresh scoped snapshot, never a cached page --

    def test_summary_reads_are_fresh_snapshots_that_observe_a_transition(self):
        mission_id = self._mission()
        pages = self._pages()

        first = pages.mission_summary_page()
        second = pages.mission_summary_page()
        self.assertIsNot(first, second)
        self.assertEqual(first["missions"], second["missions"])
        self.assertEqual(first["missions"][0]["state"], "SPEC_READY")
        # The integrity block is the background observation, with its
        # coverage and age stated rather than a cached page's frozen copy.
        for key in ("available", "stale", "scope", "verified_at"):
            self.assertIn(key, first["integrity"])

        self.transition_event_row(mission_id, "APPROVED", "approve")

        third = pages.mission_summary_page()
        self.assertEqual(third["missions"][0]["state"], "APPROVED")
        self.assertGreater(third["missions"][0]["updated_at"],
                           first["missions"][0]["updated_at"])


if __name__ == "__main__":
    unittest.main()
