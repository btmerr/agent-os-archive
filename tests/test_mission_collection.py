"""The bounded, cursor-paginated mission collection on the native graph.

These exercise the service projection directly over the disposable
PostgreSQL fixture: page bounds, deterministic `(updated_at, mission_id)`
keyset traversal past the former latest-200 boundary, opaque-cursor and limit
validation, the page's integrity evidence (a background observation for
summaries, an in-snapshot proof for execution ownership) with zero per-row
`show()`, the bounded summary field set, and the complete internal
enumeration `list_missions()` still offers its callers.
"""

import base64
import os
import unittest
from unittest import mock

from agentos import policy as policy_mod
from agentos.service import (
    MISSION_PAGE_DEFAULT_LIMIT, MISSION_PAGE_MAX_LIMIT, MissionPageError)
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# The workflow steps that carry a fresh SPEC_READY Mission to each fixture
# state; the first step is the approving command, the rest are observations.
_PATHS = {
    "SPEC_READY": (),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("FAILED", "provider_failed")),
    "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"),
               ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
               ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized")),
}


class NativeCollectionCase(NativeGraphCase):
    """A MissionService on the native fixture, with owner policy pinned.

    The service reads owner policy (e.g. ``missions.page_max``) through the
    process-default store, which follows ``AGENTOS_STATE_ROOT``. Bare
    ``unittest`` runs on an operator machine would otherwise inherit the LIVE
    override file and flip these assertions.
    """

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "state")}))
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)
        self.service = self.make_service()

    def seed(self, mission_id, state="SPEC_READY", *, payload=None, run_id=None):
        """One workflow-owned Mission, walked to `state`."""
        self.mission(mission_id, goal=(payload or {}).get("goal", mission_id),
                     payload=payload)
        if state == "CANCELLED":
            self.seed_cancel(mission_id)
        elif _PATHS[state]:
            self.advance(mission_id, *_PATHS[state], run_id=run_id)
        return mission_id

    def seed_cancel(self, mission_id):
        self.transition_event_row(mission_id, "CANCELLED", "cancel")

    def make_missions(self, count, *, state="SPEC_READY", start=0, payload=None):
        """Create `count` missions in order; return [(mission_id, updated_at)].

        Each workflow write stamps a later `updated_at`, so creation order is
        the keyset order. The stamps are read back, never assumed.
        """
        ids = []
        for i in range(start, start + count):
            body = dict(payload) if payload else {}
            body.setdefault("goal", f"mission {i}")
            body.setdefault("engine", "codex")
            body.setdefault("repository", {
                "root": f"/repos/r{i}", "slug": f"acme/r{i}",
                "base_branch": "main", "base_commit": "a" * 40})
            ids.append(self.seed(f"mission-{i:04d}", state, payload=body))
        stamps = {row["mission_id"]: row["updated_at"]
                  for row in self.graph.mission_rows(mission_ids=ids, limit=len(ids))}
        return [(mission_id, stamps[mission_id]) for mission_id in ids]

    @staticmethod
    def expected_desc(created):
        return [mid for mid, _ in
                sorted(created, key=lambda t: (t[1], t[0]), reverse=True)]

    def drain(self, *, limit=None):
        """Follow next_cursor to the end; return (ids_in_order, page_count)."""
        ids, pages, cursor = [], 0, None
        while True:
            page = self.service.mission_summary_page(limit=limit, cursor=cursor)
            ids.extend(m["mission_id"] for m in page["missions"])
            pages += 1
            self.assertLessEqual(page["pagination"]["returned"],
                                 page["pagination"]["limit"])
            if not page["pagination"]["has_more"]:
                return ids, pages
            cursor = page["pagination"]["next_cursor"]
            self.assertIsNotNone(cursor)


class MissionPageProjectionTest(NativeCollectionCase):
    def test_default_page_is_bounded_and_reports_envelope(self):
        created = self.make_missions(250)
        self.graph.verify_integrity()
        page = self.service.mission_summary_page()
        self.assertEqual(page["pagination"]["limit"], MISSION_PAGE_DEFAULT_LIMIT)
        self.assertEqual(len(page["missions"]), MISSION_PAGE_DEFAULT_LIMIT)
        self.assertEqual(page["pagination"]["returned"], MISSION_PAGE_DEFAULT_LIMIT)
        self.assertEqual(page["pagination"]["total"], 250)
        self.assertTrue(page["pagination"]["has_more"])
        self.assertTrue(page["pagination"]["truncated"])
        self.assertIsNotNone(page["pagination"]["next_cursor"])
        # Integrity is request-level and evidence-shaped.
        self.assertTrue(page["integrity"]["chain_healthy"])
        self.assertEqual(page["integrity"]["evidence_claim"]["level"],
                         "locally-integrity-checked")
        # Newest first, and only the newest 50 IDs.
        self.assertEqual([m["mission_id"] for m in page["missions"]],
                         self.expected_desc(created)[:50])

    def test_requested_page_never_exceeds_maximum(self):
        self.make_missions(MISSION_PAGE_MAX_LIMIT + 5)
        page = self.service.mission_summary_page(limit=MISSION_PAGE_MAX_LIMIT)
        self.assertEqual(len(page["missions"]), MISSION_PAGE_MAX_LIMIT)
        self.assertEqual(page["pagination"]["limit"], MISSION_PAGE_MAX_LIMIT)
        self.assertTrue(page["pagination"]["has_more"])

    def test_cursor_traversal_is_complete_deterministic_and_gapless(self):
        created = self.make_missions(250)
        ids, pages = self.drain(limit=50)
        # Every mission exactly once, in deterministic descending keyset order.
        self.assertEqual(ids, self.expected_desc(created))
        self.assertEqual(len(ids), len(set(ids)), "no mission repeated across pages")
        self.assertEqual(pages, 5)
        # A mission older than the former latest-200 boundary is now reachable.
        oldest = self.expected_desc(created)[-1]
        self.assertIn(oldest, ids)
        # Its position proves it was past the 200th row.
        self.assertGreaterEqual(ids.index(oldest), 200)

    def test_repository_filter_scopes_total_rows_and_cursor_traversal(self):
        alpha = self.make_missions(
            5, payload={
                "repository": {
                    "root": "/repos/alpha", "slug": "acme/alpha",
                    "base_branch": "main", "base_commit": "a" * 40}})
        self.make_missions(
            4, start=10, payload={
                "repository": {
                    "root": "/repos/beta", "slug": "acme/beta",
                    "base_branch": "main", "base_commit": "b" * 40}})
        seen, cursor = [], None
        while True:
            page = self.service.mission_summary_page(
                limit=2, cursor=cursor, repository_root="/repos/alpha")
            self.assertEqual(page["pagination"]["total"], 5)
            self.assertTrue(all(
                row["repository"]["root"] == "/repos/alpha"
                for row in page["missions"]))
            seen.extend(row["mission_id"] for row in page["missions"])
            if not page["pagination"]["has_more"]:
                break
            cursor = page["pagination"]["next_cursor"]
        self.assertEqual(seen, self.expected_desc(alpha))
        self.assertEqual(len(seen), len(set(seen)))

    def test_keyset_tiebreak_on_equal_updated_at(self):
        # Missions sharing a timestamp must still order by mission_id. The
        # workflow stamps every write with its own clock reading, so the
        # fixture pins one shared stamp on the rows it just created.
        nodes = [self.seed(f"tie-{i}", payload={"goal": f"tie {i}", "repository": {}})
                 for i in (2, 0, 3, 1)]
        self.admin.execute(
            "UPDATE agentos.missions SET updated_at=%s "
            "WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)",
            ("2026-07-20T00:00:00Z", self.scope.workspace, self.project, nodes))
        ids, pages = self.drain(limit=2)
        self.assertEqual(ids, sorted(nodes, reverse=True))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(pages, 2)

    def test_one_integrity_observation_and_no_show_per_request(self):
        self.make_missions(MISSION_PAGE_MAX_LIMIT + 5)
        for limit in (10, 50, MISSION_PAGE_MAX_LIMIT):
            with mock.patch.object(
                    self.graph, "integrity_observation",
                    wraps=self.graph.integrity_observation) as observe, \
                 mock.patch.object(
                    self.graph, "verify_integrity",
                    wraps=self.graph.verify_integrity) as verify, \
                 mock.patch.object(
                    self.service, "show", wraps=self.service.show) as show:
                self.service.mission_summary_page(limit=limit)
            self.assertEqual(observe.call_count, 1,
                             f"one integrity observation at limit={limit}")
            self.assertEqual(verify.call_count, 0,
                             f"no chain walk in a collection read at limit={limit}")
            self.assertEqual(show.call_count, 0,
                             f"no per-row show() at limit={limit}")

    def test_execution_projection_batches_all_recorded_run_allocations(self):
        mission_id = self.seed("mission-widget", payload={
            "goal": "housekeeping ownership",
            "repository": {
                "root": "/repos/widget", "slug": "acme/widget",
                "base_branch": "main", "base_commit": "a" * 40,
            },
        })
        expected = []
        for index in range(2):
            allocation = {
                "repository_root": "/repos/widget",
                "base_commit": str(index) * 40,
                "branch_name": f"agentos/run-{index}",
                "worktree_path": f"/state/worktrees/run-{index}",
            }
            run = self.graph.put_node(
                "Run", {"allocation": allocation}, {"creator": "test"})
            self.graph.put_edge(mission_id, run.id, "executed_as")
            expected.append((run.id, allocation))
        expected.sort(key=lambda pair: pair[0])
        self.advance(mission_id, *_PATHS["RUNNING"], run_id=expected[-1][0])
        self.seed_cancel(mission_id)

        with mock.patch.object(
                self.graph, "snapshot_integrity",
                wraps=self.graph.snapshot_integrity) as prove, \
             mock.patch.object(
                 self.service, "show", wraps=self.service.show) as show, \
             mock.patch.object(
                 self.service, "replay", wraps=self.service.replay) as replay:
            page = self.service.mission_execution_page(limit=10)

        self.assertEqual(page["projection"], "execution")
        self.assertRegex(page["snapshot_token"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(prove.call_count, 1)
        self.assertEqual(show.call_count, 0)
        self.assertEqual(replay.call_count, 0)
        row = page["missions"][0]
        self.assertEqual(row["displayed_state"], "CANCELLED")
        self.assertEqual(row["repository"], {
            "root": "/repos/widget", "slug": "acme/widget",
            "base_branch": "main",
        })
        self.assertEqual([
            (run["run_id"], run["execution_context"])
            for run in row["runs"]
        ], expected)

    def test_invalid_limits_are_stable_client_errors(self):
        self.make_missions(5)
        # An explicitly supplied blank `limit=` is malformed input, not an
        # absent one — it must error rather than silently widen to the default.
        for bad in (0, -1, MISSION_PAGE_MAX_LIMIT + 1, 1000, "abc", "1.5", ""):
            with self.assertRaises(MissionPageError) as caught:
                self.service.mission_summary_page(limit=bad)
            self.assertEqual(caught.exception.code, "mission_page.limit_invalid")

    def test_absent_limit_takes_the_default(self):
        self.make_missions(5)
        # Only a truly absent limit (`None`) falls back to the default.
        page = self.service.mission_summary_page(limit=None)
        self.assertEqual(page["pagination"]["limit"],
                         MISSION_PAGE_DEFAULT_LIMIT)

    def test_malformed_cursor_is_a_stable_client_error(self):
        self.make_missions(5)
        garbage = [
            "not-base64!!!",
            base64.urlsafe_b64encode(b"not json").decode(),
            base64.urlsafe_b64encode(b'{"u": 1, "m": 2}').decode(),  # wrong types
            base64.urlsafe_b64encode(b'{"only": "keys"}').decode(),
            # Well-formed, but no keyset bound the native page can read.
            base64.urlsafe_b64encode(b'{"u": "yesterday", "m": "x"}').decode(),
        ]
        # An explicitly supplied blank `cursor=` is malformed too — it must
        # error, never silently restart pagination from the first page.
        for cursor in garbage + [""]:
            with self.assertRaises(MissionPageError) as caught:
                self.service.mission_summary_page(cursor=cursor)
            self.assertEqual(caught.exception.code, "mission_page.cursor_invalid")

    def test_cursor_past_the_end_returns_a_truthful_empty_tail(self):
        created = self.make_missions(3)
        oldest = self.expected_desc(created)[-1]
        # A cursor at the very last row yields no further rows, not a restart.
        beyond = self.service._encode_mission_cursor(
            dict(created)[oldest], oldest)
        page = self.service.mission_summary_page(cursor=beyond)
        self.assertEqual(page["missions"], [])
        self.assertFalse(page["pagination"]["has_more"])
        self.assertIsNone(page["pagination"]["next_cursor"])
        self.assertEqual(page["pagination"]["total"], 3)

    def test_summary_rows_carry_bounded_fields_only(self):
        self.make_missions(1)
        row = self.service.mission_summary_page()["missions"][0]
        required = {"mission_id", "mission_ref", "state", "goal", "repository",
                    "engine", "execution_role", "merged", "blocked_reason",
                    "admission", "event_count", "updated_at"}
        self.assertTrue(required <= row.keys(),
                        f"missing {required - row.keys()}")
        self.assertEqual(set(row["repository"]), {"root", "slug"})
        forbidden = {"mission", "mission_node", "events", "evidence", "review",
                     "usage", "preflight", "replay", "lineage", "packs",
                     "stream", "related_missions", "engine_mix", "containment"}
        self.assertEqual(forbidden & row.keys(), set(),
                         f"leaked {forbidden & row.keys()}")

    def test_resolved_execution_engine_prefers_engine_then_mix(self):
        payloads = [
            {"goal": "explicit", "engine": "claude", "repository": {}},
            {"goal": "mix only", "engine_mix": {"execution": "grok"},
             "repository": {}},
            {"goal": "neither", "repository": {}},  # → explicit unknown
        ]
        nodes = [self.seed(f"engine-{i}", payload=body)
                 for i, body in enumerate(payloads)]
        by_engine = {m["mission_id"]: m["engine"]
                     for m in self.service.mission_summary_page()["missions"]}
        self.assertEqual(by_engine[nodes[0]], "claude")
        self.assertEqual(by_engine[nodes[1]], "grok")
        self.assertEqual(by_engine[nodes[2]], "unknown")

    def test_merged_and_event_count_reflect_run_facts(self):
        # Merged-ness is canonical MERGED state alone (see
        # MissionSettlementProjection) — a Receipt node is no longer
        # sufficient; the pre-epoch merge-receipt scan was removed.
        run = self.graph.put_node("Run", {"engine": "codex"}, {"creator": "test"})
        for kind in ("started", "verified", "delivered"):
            event = self.graph.put_node("Event", {"kind": kind}, {"creator": "test"})
            self.graph.put_edge(run.id, event.id, "produced")
        mission_id = self.seed("mission-merged", "MERGED", run_id=run.id, payload={
            "goal": "merged one", "repository": {"root": "/r", "slug": "acme/r"}})
        self.graph.put_edge(mission_id, run.id, "executed_as")
        unmerged = self.seed("mission-running", "RUNNING", run_id=run.id, payload={
            "goal": "running one", "repository": {"root": "/r", "slug": "acme/r"}})
        by_id = {row["mission_id"]: row
                 for row in self.service.mission_summary_page()["missions"]}
        self.assertTrue(by_id[mission_id]["merged"])
        self.assertEqual(by_id[mission_id]["displayed_state"], "MERGED")
        self.assertEqual(by_id[mission_id]["event_count"], 3)
        self.assertFalse(by_id[unmerged]["merged"])


class MissionPageIntegrityTest(NativeCollectionCase):
    """The summary page reports the background integrity observation with
    its coverage and age and never walks the chain itself; the execution page
    proves the chain inside the snapshot its rows and token come from."""

    def test_summary_page_reports_a_current_published_proof_as_healthy(self):
        self.make_missions(1)
        self.graph.verify_integrity()
        integrity = self.service.mission_summary_page()["integrity"]
        self.assertTrue(integrity["chain_healthy"])
        self.assertIsNone(integrity["first_break"])
        self.assertTrue(integrity["available"])
        self.assertFalse(integrity["stale"])
        self.assertTrue(integrity["observation_only"])
        self.assertEqual(integrity["verified_token"], integrity["current_token"])
        self.assertTrue(integrity["evidence_claim"]["chain_healthy"])

    def test_summary_page_without_a_proof_is_not_reported_healthy(self):
        self.make_missions(1)
        integrity = self.service.mission_summary_page()["integrity"]
        self.assertFalse(integrity["chain_healthy"])
        self.assertFalse(integrity["available"])
        self.assertEqual(integrity["reason"], "integrity_observation_pending")
        self.assertFalse(integrity["evidence_claim"]["chain_healthy"])

    def test_summary_page_after_unverified_writes_is_reported_stale(self):
        self.make_missions(1)
        self.graph.verify_integrity()
        self.make_missions(1, start=1)
        integrity = self.service.mission_summary_page()["integrity"]
        self.assertTrue(integrity["stale"])
        self.assertNotEqual(integrity["verified_token"], integrity["current_token"])
        self.assertFalse(integrity["chain_healthy"])
        self.assertFalse(integrity["evidence_claim"]["chain_healthy"])

    def test_execution_page_proves_the_chain_in_its_own_snapshot(self):
        self.make_missions(1)
        with mock.patch.object(
                self.graph, "verify_integrity",
                wraps=self.graph.verify_integrity) as verify:
            page = self.service.mission_execution_page(limit=10)
        self.assertEqual(verify.call_count, 0)
        self.assertTrue(page["integrity"]["chain_healthy"])
        self.assertIsNone(page["integrity"]["first_break"])
        self.assertGreater(page["integrity"]["checked_count"], 0)
        self.assertTrue(page["integrity"]["evidence_claim"]["chain_healthy"])


class ListMissionsCompatibilityTest(NativeCollectionCase):
    """The internal projection stays complete and cheap for its callers."""

    def test_enumerates_every_mission_past_the_former_cap(self):
        created = self.make_missions(250)
        rows = self.service.list_missions()
        self.assertEqual(len(rows), 250)
        ids = {row["mission_id"] for row in rows}
        # The oldest mission — well past the old latest-200 boundary — is here.
        oldest = sorted(created, key=lambda t: (t[1], t[0]))[0][0]
        self.assertIn(oldest, ids)
        # Newest first, deterministically.
        self.assertEqual([row["mission_id"] for row in rows],
                         self.expected_desc(created))

    def test_does_not_verify_the_chain_per_call(self):
        self.make_missions(20)
        with mock.patch.object(
                self.graph, "verify_integrity",
                wraps=self.graph.verify_integrity) as verify:
            self.service.list_missions()
        self.assertEqual(verify.call_count, 0)

    def test_optional_state_filter_only_builds_requested_rows(self):
        expected = self.make_missions(3, state="RUNNING")
        self.make_missions(4, state="SPEC_READY", start=10)
        rows = self.service.list_missions(states=("RUNNING",))
        self.assertEqual(
            {row["mission_id"] for row in rows},
            {mission_id for mission_id, _ in expected},
        )
        self.assertEqual({row["state"] for row in rows}, {"RUNNING"})
        self.assertEqual(len(self.service.list_missions()), 7)

    def test_shares_the_page_row_shape(self):
        self.make_missions(1)
        row = self.service.list_missions()[0]
        # The command center's queue/admission cards depend on this set.
        self.assertTrue({"mission_id", "state", "merged", "blocked_reason",
                         "goal", "event_count", "updated_at", "repository",
                         "engine", "admission"} <= row.keys())
        self.assertNotIn("outcome", row)

    def test_hint_free_internal_projection_never_observes_recovery(self):
        self.make_missions(1, state="FAILED")
        hint = mock.Mock(return_value={
            "recommended_action": "retry_run", "reason": "fixture",
        })
        self.service._summary_pages.recovery_hint = hint

        default_row = self.service.list_missions()[0]
        self.assertEqual(default_row["recovery_hint"]["recommended_action"],
                         "retry_run")
        hint.assert_called_once_with(default_row["mission_id"])

        hint.reset_mock()
        hint.side_effect = AssertionError(
            "hint-free projection must not inspect recovery")
        hint_free_row = self.service.list_missions(
            include_recovery_hint=False)[0]
        self.assertNotIn("recovery_hint", hint_free_row)
        hint.assert_not_called()


if __name__ == "__main__":
    unittest.main()
