"""Co-occurrence derived edges (inverted-index, bounded, incremental) +
related_missions projection."""

from __future__ import annotations

from pathlib import Path
import threading
import unittest
from unittest import mock

from agentos.cooccurrence import (
    METHOD,
    MIN_SHARED_TOKENS,
    SettleResult,
    TOP_K,
    _INDEX_FANOUT_CAP,
    explain,
    matchable_tokens,
    mission_tokens,
    path_module_tokens_from_text,
    rebuild_cooccurrence,
    schedule_rebuild as cooccurrence_schedule_rebuild,
    settle_mission,
    shutdown_rebuild,
    tokens_from_path,
)
from agentos.storage.derived_cache import reset as derived_cache_reset
from tests.factories import NativeGraphCase


PROV = {"creator": "test"}


def derived_edges(graph):
    """The visible cooccurrence edges touching any Mission, by edge id."""
    edges = {}
    for mission in graph.nodes_of_type(
            "Mission", limit=1000, newest_first=False):
        for edge, _ in graph.neighbors(
                mission.id, edge_type="derived_from", direction="both",
                kind="derived"):
            if edge.method == METHOD:
                edges[edge.id] = edge
    return edges


def derived_pairs(graph):
    return {
        (min(edge.src, edge.dst), max(edge.src, edge.dst), edge.weight)
        for edge in derived_edges(graph).values()
    }


class TokenExtractionTest(unittest.TestCase):
    def test_path_segments_stems_and_modules(self):
        tokens = tokens_from_path("agentos/web/app.js")
        self.assertIn("agentos", tokens)
        self.assertIn("web", tokens)
        self.assertIn("app.js", tokens)
        self.assertIn("app", tokens)

    def test_free_text_keeps_path_module_not_every_word(self):
        tokens = path_module_tokens_from_text(
            "please fix agentos/cooccurrence.py and agentos.service carefully"
        )
        self.assertIn("agentos", tokens)
        self.assertIn("cooccurrence", tokens)
        self.assertIn("agentos.service", tokens)
        self.assertIn("service", tokens)
        self.assertNotIn("please", tokens)
        self.assertNotIn("carefully", tokens)


class RootTokenExclusionTest(NativeGraphCase):
    """mission_tokens keeps the root for skillscan; matchable_tokens (the
    only set the cooccurrence pipeline uses) never does."""

    def setUp(self):
        super().setUp()
        self.g = self.graph

    def test_matchable_tokens_drops_root_and_basename(self):
        mission = self.g.put_node(
            "Mission",
            {
                "goal": "quiet goal",
                "repository": {"root": "/Repos/Shared-App"},
                "writable_paths": [],
            },
            PROV,
        )
        full = mission_tokens(self.g, mission)
        self.assertIn("/repos/shared-app", full)
        self.assertIn("shared-app", full)
        matchable = matchable_tokens(self.g, mission)
        self.assertNotIn("/repos/shared-app", matchable)
        self.assertNotIn("shared-app", matchable)
        self.assertEqual(full - matchable, {"/repos/shared-app", "shared-app"})


class CooccurrenceRebuildTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.g = self.graph

    def _mission(self, goal, *, root, writable=(), node_id=None, extra=None):
        payload = {
            "goal": goal,
            "engine": "stub",
            "repository": {"root": root, "base_branch": "main"},
            "writable_paths": list(writable),
        }
        if extra:
            payload.update(extra)
        return self.g.put_node("Mission", payload, PROV, node_id=node_id)

    def _derived_pairs(self):
        return derived_pairs(self.g)

    def test_shared_repo_root_alone_yields_no_edge(self):
        # Same repo root, zero other overlap: under the old algorithm the
        # shared root alone produced an edge (the deep audit's named 99%
        # -density cause). Root tokens are no longer sufficient evidence.
        a = self._mission(
            "fix login bug", root="/repos/app", writable=["auth/login.py"],
        )
        b = self._mission(
            "improve database performance", root="/repos/app",
            writable=["db/query.sql"],
        )
        count = rebuild_cooccurrence(self.g)
        self.assertEqual(count, 0)
        self.assertEqual(self._derived_pairs(), set())
        ta, tb = matchable_tokens(self.g, a), matchable_tokens(self.g, b)
        self.assertFalse(ta & tb)

    def test_single_shared_token_below_threshold_yields_no_edge(self):
        a = self._mission(
            "auth work", root="/repos/one", writable=["src/auth.py"],
        )
        b = self._mission(
            "session work", root="/repos/two", writable=["src/session.sql"],
        )
        ta, tb = matchable_tokens(self.g, a), matchable_tokens(self.g, b)
        self.assertEqual(len(ta & tb), 1)
        self.assertLess(len(ta & tb), MIN_SHARED_TOKENS)
        count = rebuild_cooccurrence(self.g)
        self.assertEqual(count, 0)
        self.assertEqual(self._derived_pairs(), set())

    def test_overlapping_path_tokens_meet_threshold_creates_edge(self):
        a = self._mission(
            "touch agentos/service.py",
            root="/repos/one",
            writable=["agentos/service.py"],
        )
        b = self._mission(
            "extend agentos/service.py helpers",
            root="/repos/two",
            writable=["agentos/cli.py"],
        )
        ta, tb = matchable_tokens(self.g, a), matchable_tokens(self.g, b)
        shared = ta & tb
        self.assertGreaterEqual(len(shared), MIN_SHARED_TOKENS)
        count = rebuild_cooccurrence(self.g)
        self.assertEqual(count, 1)
        pairs = self._derived_pairs()
        self.assertEqual(len(pairs), 1)
        src, dst, weight = next(iter(pairs))
        self.assertEqual({src, dst}, {a.id, b.id})
        expected = len(shared) / len(ta | tb)
        self.assertAlmostEqual(weight, expected)
        self.assertEqual(set(explain(self.g, a.id, b.id)), shared)

    def test_disjoint_missions_get_no_edge(self):
        a = self._mission(
            "paint pixels", root="/repos/art", writable=["canvas/draw.py"],
        )
        b = self._mission(
            "tune database", root="/repos/db", writable=["sql/schema.sql"],
        )
        count = rebuild_cooccurrence(self.g)
        self.assertEqual(count, 0)
        self.assertEqual(self._derived_pairs(), set())
        self.assertFalse(mission_tokens(self.g, a) & mission_tokens(self.g, b))

    def test_linked_idea_and_conversation_tokens(self):
        idea = self.g.put_node(
            "Idea", {"text": "add agentos/cooccurrence.py derived pass"}, PROV,
        )
        older = self.g.put_node(
            "Conversation",
            {"turns": [{"role": "brian", "text": "start with agentos.graph"}]},
            PROV,
        )
        convo = self.g.put_node(
            "Conversation",
            {"turns": [
                {"role": "brian", "text": "also wire agentos/service.py"},
                {"role": "oracle", "text": "ok"},
            ]},
            PROV,
        )
        mission = self._mission(
            "memory edges", root="/repos/other", writable=["docs/notes.md"],
        )
        # asserted provenance only
        self.g.put_edge(convo.id, idea.id, "derived_from")
        self.g.put_edge(convo.id, older.id, "supersedes")
        self.g.put_edge(convo.id, mission.id, "proposes")

        other = self._mission(
            "ship agentos/cooccurrence.py",
            root="/repos/elsewhere",
            writable=["agentos/cooccurrence.py"],
        )
        count = rebuild_cooccurrence(self.g)
        self.assertEqual(count, 1)
        pairs = self._derived_pairs()
        self.assertEqual(len(pairs), 1)
        src, dst, _ = next(iter(pairs))
        self.assertEqual({src, dst}, {mission.id, other.id})
        linked = mission_tokens(self.g, mission)
        self.assertIn("cooccurrence", linked)
        self.assertIn("agentos", linked)
        self.assertIn("graph", linked)  # from supersedes chain turn
        self.assertIn("service", linked)
        matched = set(explain(self.g, mission.id, other.id))
        self.assertIn("cooccurrence", matched)
        self.assertIn("agentos", matched)

    def test_rebuild_is_idempotent(self):
        a = self._mission("a", root="/repos/x", writable=["pkg/mod/a.py"])
        b = self._mission("b", root="/repos/x", writable=["pkg/mod/b.py"])
        c = self._mission("c", root="/repos/x", writable=["pkg/mod/c.py"])
        first = rebuild_cooccurrence(self.g)
        pairs_first = self._derived_pairs()
        second = rebuild_cooccurrence(self.g)
        pairs_second = self._derived_pairs()
        self.assertEqual(first, second)
        self.assertEqual(pairs_first, pairs_second)
        self.assertEqual(first, 3)  # three unordered pairs among a,b,c
        self.assertEqual(len(derived_edges(self.g)), 3)

    def test_asserted_edges_preserved_across_clear(self):
        a = self._mission("a", root="/repos/x", writable=["src/mod/a.py"])
        b = self._mission("b", root="/repos/x", writable=["src/mod/b.py"])
        idea = self.g.put_node("Idea", {"text": "t"}, PROV)
        convo = self.g.put_node("Conversation", {"turns": []}, PROV)
        self.g.put_edge(convo.id, idea.id, "derived_from")  # asserted
        self.g.put_edge(convo.id, a.id, "proposes")
        rebuild_cooccurrence(self.g)
        self.assertGreaterEqual(len(self._derived_pairs()), 1)
        # asserted still present after another rebuild (derived cache reset)
        rebuild_cooccurrence(self.g)
        asserted = self.g.neighbors(convo.id, direction="out", kind="asserted")
        types = {(edge.type, node.id) for edge, node in asserted}
        self.assertIn(("derived_from", idea.id), types)
        self.assertIn(("proposes", a.id), types)
        # and asserted-only default still ignores derived
        out_asserted = self.g.neighbors(a.id, direction="out")
        self.assertEqual(out_asserted, [])
        derived = self.g.neighbors(a.id, direction="both", kind="derived")
        self.assertTrue(any(n.id == b.id for _, n in derived))

    def test_no_self_edges(self):
        self._mission("solo", root="/repos/solo", writable=["only.py"])
        self.assertEqual(rebuild_cooccurrence(self.g), 0)


class TopKBoundTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.g = self.graph

    def _clustered_mission(self, i, node_id):
        # Every mission in the cluster shares two non-root tokens
        # ("cluster" and "shared.py"/"shared") with every other one.
        return self.g.put_node(
            "Mission",
            {
                "goal": "cluster work",
                "repository": {"root": "/repos/cluster"},
                "writable_paths": ["cluster/shared.py", f"cluster/item{i}.py"],
            },
            PROV,
            node_id=node_id,
        )

    def test_per_mission_edge_count_never_exceeds_top_k(self):
        n = TOP_K + 4  # more mutually-qualifying candidates than the cap
        missions = [
            self._clustered_mission(i, f"m{i:03d}") for i in range(n)
        ]
        edge_count = rebuild_cooccurrence(self.g)
        self.assertLessEqual(edge_count, n * TOP_K)
        for mission in missions:
            neighbors = self.g.neighbors(
                mission.id, edge_type="derived_from", direction="both",
                kind="derived",
            )
            cooccurrence_neighbors = [
                node for edge, node in neighbors if edge.method == METHOD
            ]
            self.assertLessEqual(len(cooccurrence_neighbors), TOP_K)

    def test_tie_break_prefers_smaller_ids_when_cap_binds(self):
        # 13 base missions that do NOT qualify with each other (so none of
        # them ever consumes their own cap) but all tie on an identical
        # score against one "new" mission that shares every base's unique
        # tokens (and settles last, alphabetically). This isolates the
        # tie-break itself from the candidate-side cap check.
        n = TOP_K + 5
        base_ids = [f"b{i:02d}" for i in range(n)]
        for i, node_id in enumerate(base_ids):
            self.g.put_node(
                "Mission",
                {
                    "goal": "base",
                    "repository": {"root": "/repos/tie"},
                    "writable_paths": [
                        f"proj/base{i}_a.ext{i}", f"proj/base{i}_b.ext{i}",
                    ],
                },
                PROV,
                node_id=node_id,
            )
        new_writable = [
            path
            for i in range(n)
            for path in (f"proj/base{i}_a.ext{i}", f"proj/base{i}_b.ext{i}")
        ]
        self.g.put_node(
            "Mission",
            {
                "goal": "new",
                "repository": {"root": "/repos/tie"},
                "writable_paths": new_writable,
            },
            PROV,
            node_id="zzz_new",
        )
        # Base-vs-base share only "proj" (below MIN_SHARED_TOKENS): confirm
        # the fixture is actually a true tie, not an accident of overlap.
        ta, tb = (
            matchable_tokens(self.g, self.g.require(base_ids[0])),
            matchable_tokens(self.g, self.g.require(base_ids[1])),
        )
        self.assertLess(len(ta & tb), MIN_SHARED_TOKENS)

        rebuild_cooccurrence(self.g)
        neighbors = {
            node.id
            for edge, node in self.g.neighbors(
                "zzz_new", edge_type="derived_from", direction="both",
                kind="derived",
            )
            if edge.method == METHOD
        }
        expected = set(base_ids[:TOP_K])
        self.assertEqual(neighbors, expected)


class IncrementalVsRebuildEquivalenceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.g = self.graph

    def _missions(self, *, settle=False):
        specs = [
            ("m000", "one", ["svcA/mod.py", "svcA/item0.py"]),
            ("m001", "one", ["svcA/mod.py", "svcA/item1.py"]),
            ("m002", "two", ["svcB/mod.py", "svcB/item2.py"]),
            ("m003", "two", ["svcB/mod.py", "svcB/item3.py"]),
            ("m004", "three", ["svcA/mod.py", "svcA/item4.py"]),
        ]
        for node_id, root, writable in specs:
            self.g.put_node(
                "Mission",
                {
                    "goal": f"work {node_id}",
                    "repository": {"root": f"/repos/{root}"},
                    "writable_paths": writable,
                },
                PROV,
                node_id=node_id,
            )
            if settle:
                self.settled_added += settle_mission(
                    self.g, node_id).edges_added
        return [node_id for node_id, _, _ in specs]

    def test_incremental_settlement_matches_full_rebuild(self):
        # Each mission settles as it is created, the way settlement runs in
        # production: a settle only ever sees the missions created before it.
        self.settled_added = 0
        self._missions(settle=True)
        settled_pairs = derived_pairs(self.g)
        self.assertGreater(self.settled_added, 0)

        # The full rebuild replaces that cache with its own replay of every
        # Mission in creation order.
        rebuilt_count = rebuild_cooccurrence(self.g)
        rebuilt_pairs = derived_pairs(self.g)
        self.assertEqual(len(derived_edges(self.g)), rebuilt_count)
        self.assertEqual(self.settled_added, rebuilt_count)
        self.assertEqual(settled_pairs, rebuilt_pairs)

    def test_resettling_the_same_mission_is_a_no_op(self):
        ids = self._missions()
        for mission_id in ids:
            settle_mission(self.g, mission_id)
        before = derived_pairs(self.g)
        result = settle_mission(self.g, ids[0])
        self.assertEqual(result.edges_added, 0)
        self.assertEqual(derived_pairs(self.g), before)


class NoFullClearOnSettleTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.g = self.graph

    def test_settle_mission_never_calls_clear_derived(self):
        a = self.g.put_node(
            "Mission",
            {"goal": "g", "repository": {"root": "/r"},
             "writable_paths": ["src/mod/a.py"]},
            PROV, node_id="m000",
        )
        b = self.g.put_node(
            "Mission",
            {"goal": "g", "repository": {"root": "/r"},
             "writable_paths": ["src/mod/b.py"]},
            PROV, node_id="m001",
        )
        with mock.patch(
            "agentos.storage.cooccurrence.reset", wraps=derived_cache_reset,
        ) as clear:
            settle_mission(self.g, a.id)
            settle_mission(self.g, b.id)
            earlier = derived_pairs(self.g)
            self.assertEqual(
                {(src, dst) for src, dst, _ in earlier}, {(a.id, b.id)})
            c = self.g.put_node(
                "Mission",
                {"goal": "g", "repository": {"root": "/r"},
                 "writable_paths": ["src/mod/c.py"]},
                PROV, node_id="m002",
            )
            settle_mission(self.g, c.id)
            clear.assert_not_called()
        self.assertLessEqual(earlier, derived_pairs(self.g))


class PerformanceCharacterizationTest(NativeGraphCase):
    """500 synthetic-but-realistic missions, grouped like real subsystems
    would be: every mission shares tokens with its own group only. Proves
    subquadratic candidate work by OPERATION COUNTS — never wall-clock."""

    MISSION_COUNT = 500
    GROUPS = 20
    PER_GROUP = MISSION_COUNT // GROUPS

    def setUp(self):
        super().setUp()
        self.g = self.graph

    def _mission_id(self, i):
        return f"m{i:04d}"

    def _seed(self, i):
        group = i % self.GROUPS
        return self.g.put_node(
            "Mission",
            {
                "goal": f"work on svc{group} item {i}",
                "repository": {"root": f"/repos/svc{group}"},
                "writable_paths": [
                    f"svc{group}/mod{group}.py", f"svc{group}/item{i}.py",
                ],
            },
            PROV,
            node_id=self._mission_id(i),
        )

    def test_incremental_settlement_is_subquadratic_and_bounded(self):
        total_candidates_scored = 0
        total_edges_added = 0
        for i in range(self.MISSION_COUNT):
            self._seed(i)
            result = settle_mission(self.g, self._mission_id(i))
            total_candidates_scored += result.candidates_scored
            total_edges_added += result.edges_added

        # Explicit, index-derived ceiling: every mission also shares the
        # (repo-wide-common) ".py" extension token, whose posting list is
        # capped at _INDEX_FANOUT_CAP — so each settle scores at most its
        # own group's other members (bounded by PER_GROUP - 1) PLUS at
        # most _INDEX_FANOUT_CAP more via the saturated common token,
        # never the whole population.
        candidate_ceiling = self.MISSION_COUNT * (
            (self.PER_GROUP - 1) + _INDEX_FANOUT_CAP)
        full_scan_pairs = self.MISSION_COUNT * (self.MISSION_COUNT - 1) // 2
        self.assertLessEqual(total_candidates_scored, candidate_ceiling)
        self.assertLess(total_candidates_scored, full_scan_pairs)

        total_edges = len(derived_edges(self.g))
        self.assertLessEqual(total_edges, self.MISSION_COUNT * TOP_K)
        self.assertEqual(total_edges, total_edges_added)

        # One more settlement touches only its own candidate set: no full
        # clear/reinsert, and its scored-candidate count stays within the
        # same per-settle ceiling as every earlier settle — nowhere near
        # the 500 missions already indexed.
        self._seed(self.MISSION_COUNT)
        with mock.patch(
            "agentos.storage.cooccurrence.reset", wraps=derived_cache_reset,
        ) as clear:
            one_more = settle_mission(self.g, self._mission_id(self.MISSION_COUNT))
            clear.assert_not_called()
        self.assertLessEqual(
            one_more.candidates_scored, (self.PER_GROUP - 1) + _INDEX_FANOUT_CAP)
        self.assertLess(one_more.candidates_scored, self.MISSION_COUNT)


class RelatedMissionsShowTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.g = self.graph
        self.service = self.make_service()

    def _mission(self, mission_id, goal, *, root, writable, state="SPEC_READY"):
        node = self.mission(mission_id, goal=goal, payload={
            "engine": "stub",
            "repository": {"root": root},
            "writable_paths": list(writable),
        })
        if state == "APPROVED":
            self.transition_event_row(mission_id, "APPROVED", "approve")
        return node

    def test_show_related_missions_fields_order_cap_and_explanation(self):
        # Anchor + six related missions sharing "core" + "py" tokens (not
        # just the repo root) so all six pair with it.
        anchor = self._mission(
            "anchor", "anchor work", root="/repos/shared",
            writable=["core/a.py"], state="APPROVED",
        )
        others = []
        for i in range(6):
            others.append(self._mission(
                f"related-{i}",
                f"related goal {i}",
                root="/repos/shared",
                writable=[f"core/m{i}.py", "core/shared.py"] if i % 2 else [f"core/m{i}.py"],
                state="SPEC_READY" if i % 2 == 0 else "APPROVED",
            ))
        rebuild_cooccurrence(self.g)
        view = self.service.show(anchor.id)
        related = view["related_missions"]
        self.assertLessEqual(len(related), 5)
        self.assertEqual(len(related), 5)
        weights = [item["weight"] for item in related]
        self.assertEqual(weights, sorted(weights, reverse=True))
        for i in range(len(related) - 1):
            if related[i]["weight"] == related[i + 1]["weight"]:
                self.assertLessEqual(related[i]["id"], related[i + 1]["id"])
        for item in related:
            self.assertEqual(
                set(item), {"id", "goal", "weight", "state", "matched_tokens"})
            self.assertNotEqual(item["id"], anchor.id)
            self.assertIsInstance(item["goal"], str)
            self.assertIsInstance(item["weight"], float)
            self.assertIn(item["state"], ("SPEC_READY", "APPROVED"))
            self.assertIsInstance(item["matched_tokens"], list)
            self.assertTrue(item["matched_tokens"])
            self.assertIn("core", item["matched_tokens"])
            # never asserts a repo-root token caused the match
            self.assertNotIn("/repos/shared", item["matched_tokens"])
        other_ids = {m.id for m in others}
        self.assertTrue(all(item["id"] in other_ids for item in related))

    def test_show_state_null_when_not_in_operational_table(self):
        a = self._mission("a", "a", root="/r", writable=["dir/x.py"])
        # b deliberately has no workflow mission row
        b = self.g.put_node(
            "Mission",
            {
                "goal": "b",
                "repository": {"root": "/r"},
                "writable_paths": ["dir/y.py"],
            },
            PROV,
            node_id="b",
        )
        rebuild_cooccurrence(self.g)
        view = self.service.show(a.id)
        self.assertEqual(len(view["related_missions"]), 1)
        self.assertEqual(view["related_missions"][0]["id"], b.id)
        self.assertIsNone(view["related_missions"][0]["state"])


class CooccurrenceSchedulingTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.g = self.graph
        self.service = self.make_service()
        self.missions = 0

    def _drive(self, mission_id, *steps, blocked=None):
        """Walk a mission through legal (state, trigger) steps."""
        from agentos.workflow import COMMAND_TRIGGERS
        for state, trigger in steps:
            apply = (self.service._command if trigger in COMMAND_TRIGGERS
                     else self.service._observe)
            apply(mission_id, state, trigger=trigger, blocked=blocked)

    def _running_mission(self):
        self.missions += 1
        mission_id = f"m{self.missions:03d}"
        self.insert_mission_row(mission_id, "APPROVED")
        self.transition_event_row(mission_id, "RUNNING", "launch")
        return mission_id

    def test_set_state_schedules_incremental_settle_on_settled_entry(self):
        calls = []

        def fake_schedule(graph, mission_id):
            self.assertIs(graph, self.g)
            calls.append(mission_id)
            return SettleResult(edges_added=0, candidates_scored=0)

        # Every settled state, reached from RUNNING by a legal causal route.
        routes = {
            "DRAFT_READY": [("VERIFYING", "verify_begin"),
                            ("REVIEWING", "review_begin"),
                            ("DRAFT_READY", "delivered")],
            "FAILED": [("FAILED", "provider_failed")],
            "CANCELLED": [("CANCELLED", "run_cancelled")],
            "RECOVERY_REQUIRED": [("RECOVERY_REQUIRED", "supervisor_lost")],
            "WAITING": [("VERIFYING", "verify_begin"),
                        ("REVIEWING", "review_begin"),
                        ("WAITING", "deliver_wait")],
        }
        with mock.patch("agentos.service.schedule_rebuild",
                        side_effect=fake_schedule), \
             mock.patch(
                 "agentos.service.policy_mod.fast_path_enabled",
                 return_value=False,
             ):
            for state, steps in routes.items():
                mission_id = self._running_mission()
                calls.clear()
                self._drive(mission_id, *steps)
                self.assertEqual(calls, [mission_id], state)

            # Re-observing the SAME settled state is not a genuine entry, so
            # it schedules nothing even though the version advances.
            mission_id = self._running_mission()
            calls.clear()
            self._drive(mission_id, ("FAILED", "provider_failed"))
            self.assertEqual(calls, [mission_id])
            calls.clear()
            self._drive(mission_id, ("FAILED", "provider_failed"))
            self.assertEqual(calls, [])

    def test_set_state_survives_settle_errors(self):
        mission_id = self._running_mission()

        # An errored settle must not fail or roll back the transition.
        with mock.patch(
            "agentos.cooccurrence.settle_mission",
            side_effect=RuntimeError("boom"),
        ):
            self._drive(mission_id, ("FAILED", "provider_failed"), blocked="x")

        row = self.service._mission_row(mission_id)
        self.assertEqual(row["state"], "FAILED")
        self.assertEqual(row["blocked_reason"], "x")


class AsyncRebuildEntryTest(NativeGraphCase):
    """agentos.cooccurrence.schedule_rebuild/shutdown_rebuild are the
    recovery/first-run entry server.py calls at startup/shutdown. The
    lifecycle contract is the debounced background worker the gate lane
    (tests/test_server.py) pins: schedule returns the worker, shutdown
    joins it and prevents relaunch. The redesigned bounded rebuild runs on
    that worker — the #471 synchronous entry regressed the shutdown/join
    contract and wedged the deploy gate (2026-08-06)."""

    def setUp(self):
        super().setUp()
        self.g = self.graph
        self.addCleanup(shutdown_rebuild, self.g)

    def test_schedule_rebuild_runs_rebuild_on_the_worker(self):
        with mock.patch(
            "agentos.cooccurrence.rebuild_cooccurrence",
        ) as rebuild:
            worker = cooccurrence_schedule_rebuild(self.g)
            self.assertIsNotNone(worker)
            worker.join(5)
        self.assertFalse(worker.is_alive())
        rebuild.assert_called_once_with(self.g)

    def test_scheduled_rebuild_writes_the_native_cache(self):
        for node_id, writable in (("m000", "src/mod/a.py"),
                                  ("m001", "src/mod/b.py")):
            self.g.put_node(
                "Mission",
                {"goal": "g", "repository": {"root": "/r"},
                 "writable_paths": [writable]},
                PROV, node_id=node_id,
            )
        worker = cooccurrence_schedule_rebuild(self.g)
        self.assertIsNotNone(worker)
        worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertEqual(
            {(src, dst) for src, dst, _ in derived_pairs(self.g)},
            {("m000", "m001")})

    def test_calls_during_a_rebuild_coalesce_into_one_follow_up(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def blocking_rebuild(graph):
            calls.append(graph)
            if len(calls) == 1:
                started.set()
                self.assertTrue(release.wait(5))
            return 0

        with mock.patch(
            "agentos.cooccurrence.rebuild_cooccurrence",
            side_effect=blocking_rebuild,
        ):
            worker = cooccurrence_schedule_rebuild(self.g)
            self.assertTrue(started.wait(5))
            for _ in range(3):
                self.assertIs(cooccurrence_schedule_rebuild(self.g), worker)
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(calls, [self.g, self.g])

    def test_schedule_rebuild_never_raises(self):
        with mock.patch(
            "agentos.cooccurrence.rebuild_cooccurrence",
            side_effect=RuntimeError("boom"),
        ):
            worker = cooccurrence_schedule_rebuild(self.g)
            self.assertIsNotNone(worker)
            worker.join(5)  # the failure is swallowed on the worker
        self.assertFalse(worker.is_alive())

    def test_shutdown_rebuild_joins_and_prevents_relaunch(self):
        with mock.patch("agentos.cooccurrence.rebuild_cooccurrence"):
            worker = cooccurrence_schedule_rebuild(self.g)
            self.assertIsNotNone(worker)
            self.assertIsNone(shutdown_rebuild(self.g))
        self.assertFalse(worker.is_alive())
        self.assertIsNone(cooccurrence_schedule_rebuild(self.g))


class ServeStartupHookTest(unittest.TestCase):
    def test_serve_schedules_cooccurrence_rebuild(self):
        # RUNTIME-1 (#409) split serve and the worker plane into separate
        # processes: reconcile now belongs to run_worker (see
        # RunWorkerStartupTest below), not serve. serve's own startup job is
        # scheduling the cooccurrence rebuild and handing the worker plane
        # off to its supervisor.
        from agentos import server as server_mod

        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("/tmp")
        service.observe_orphaned_pipelines = mock.Mock()

        with mock.patch.dict("os.environ", {"AGENTOS_BRAIN": "on"}), \
             mock.patch.object(
                 server_mod.policy_api, "get_bool",
                 side_effect=lambda key: key == "brain.enabled",
             ), \
             mock.patch.object(server_mod, "start_backup_scheduler") as backup_cls, \
             mock.patch.object(server_mod, "_WorkerSupervisor") as super_cls, \
             mock.patch.object(server_mod, "Jobs"), \
             mock.patch.object(server_mod, "make_handler"), \
             mock.patch.object(server_mod, "ThreadingHTTPServer") as http_cls, \
             mock.patch("agentos.browser_http.install_serving_runtime"), \
             mock.patch.object(server_mod, "schedule_rebuild") as sched:
            backups = backup_cls.return_value
            supervisor = super_cls.return_value
            http = http_cls.return_value
            http.serve_forever.side_effect = KeyboardInterrupt

            server_mod.serve(service, port=0)

            sched.assert_called_once_with(service.graph)
            backup_cls.assert_called_once_with(service.graph, service.state_root)
            super_cls.assert_called_once_with(service, port=0)
            supervisor.start.assert_called_once()
            service.reconcile.assert_not_called()


class RunWorkerStartupTest(unittest.TestCase):
    def test_run_worker_reconciles_once_before_driver_starts(self):
        # The reconcile-once intent that used to be asserted against serve()
        # moved with reconcile itself: run_worker is now the process that
        # owns it, ahead of queued dispatch and the Driver loop (#409).
        import threading
        from agentos import worker as worker_mod

        order = []
        service = mock.Mock()
        service.state_root = Path("/tmp")
        service.run_startup_canaries = mock.Mock(return_value={})
        service.reconcile = mock.Mock(
            side_effect=lambda: order.append("reconcile"))
        service.dispatch_queued = mock.Mock(
            side_effect=lambda: order.append("dispatch_queued"))
        service.observe_orphaned_pipelines = mock.Mock()
        service.retire_stale_recovery_decisions = mock.Mock()

        stop_event = threading.Event()
        def started():
            order.append("driver.start")
            stop_event.set()

        with mock.patch.object(worker_mod, "write_heartbeat"), \
             mock.patch("agentos.server.Driver") as driver_cls:
            driver = driver_cls.return_value
            driver.start = mock.Mock(
                side_effect=started)

            worker_mod.run_worker(
                service, stop_event=stop_event, parent_watch=False)

            service.reconcile.assert_called_once()
            driver.start.assert_called_once()
            driver.stop.assert_called_once()
            driver.join.assert_called_once()
            self.assertEqual(
                order, ["reconcile", "dispatch_queued", "driver.start"])


if __name__ == "__main__":
    unittest.main()
