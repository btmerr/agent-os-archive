"""Skill-opportunity projection: clustering, ranking, read-only-ness, records."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import psycopg

from agentos.backup import MirrorResolution
from agentos.doctor import diagnose
from agentos.skillscan import TAG, record_candidate, scan
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import NativeCase


PROV = {"creator": "test"}


# The deep doctor verifies the newest mirrored backup. Never the host's real one.
NO_MIRROR = MirrorResolution(None, "unavailable", "test fixture")


def project_counts(graph):
    """(nodes, edges) stored in one native project, derived edges included."""
    with graph.database.read_snapshot(graph.scope) as conn:
        nodes, edges = (conn.execute(
            f"SELECT count(*) AS n FROM {table} WHERE workspace_id=%s AND project_id=%s",
            (graph.scope.workspace, graph.project)).fetchone()["n"]
            for table in ("graph_nodes", "graph_edges"))
    return nodes, edges


class SkillscanGraph:
    """Fixture builders over ``self.g``."""

    def setUp(self):
        super().setUp()
        self.g = self.graph

    def _mission(self, goal, *, root, writable=()):
        return self.g.put_node(
            "Mission",
            {
                "goal": goal,
                "engine": "stub",
                "repository": {"root": root, "base_branch": "main"},
                "writable_paths": list(writable),
            },
            PROV,
        )

    def _run(self, mission, prompt):
        run = self.g.put_node(
            "Run",
            {"engine": "stub", "prompt": prompt, "run_dir": "/state/runs/x"},
            PROV,
        )
        self.g.put_edge(mission.id, run.id, "executed_as")
        return run

    def _evidence(self, run, argv):
        evidence = self.g.put_node(
            "Evidence",
            {
                "head_commit": "abc123",
                "passed": True,
                "observations": [{"argv": list(argv), "exit_code": 0}],
            },
            PROV,
        )
        self.g.put_edge(run.id, evidence.id, "produced")
        return evidence

    def _repeated_graph(self):
        """Three missions touching agentos/service.py across two repo roots."""
        missions = []
        for i, root in enumerate(("/repos/one", "/repos/one", "/repos/two")):
            mission = self._mission(
                f"extend agentos/service.py handler {i}",
                root=root,
                writable=["agentos/service.py"],
            )
            run = self._run(mission, f"edit agentos/service.py carefully ({i})")
            self._evidence(run, ["python3", "-m", "unittest", "tests/test_service.py"])
            missions.append(mission)
        return missions


class SkillscanTestBase(SkillscanGraph, NativeCase):
    def _counts(self):
        return project_counts(self.g)


class ScanClusteringTest(SkillscanTestBase):
    def test_repeated_work_across_two_roots_yields_candidate(self):
        missions = self._repeated_graph()
        candidates = scan(self.g)
        self.assertTrue(candidates)

        cross = [c for c in candidates if len(c["repository_roots"]) > 1]
        self.assertTrue(cross, "expected a cross-repo candidate")
        candidate = cross[0]
        self.assertGreaterEqual(candidate["occurrences"], 2)
        self.assertEqual(
            candidate["repository_roots"], ["/repos/one", "/repos/two"],
        )
        self.assertGreaterEqual(len(candidate["members"]), 3)
        self.assertTrue(candidate["name"])
        self.assertTrue(candidate["signature"])
        self.assertTrue(candidate["sample_goals"])
        self.assertLessEqual(len(candidate["sample_goals"]), 2)
        # Members are real node ids that justify the candidate.
        mission_ids = {m.id for m in missions}
        self.assertTrue(mission_ids & set(candidate["members"]))
        for node_id in candidate["members"]:
            self.assertIsNotNone(self.g.get(node_id))

    def test_below_threshold_yields_no_candidates(self):
        # Two missions, no runs: at most 2 members from 2 missions — under the
        # 3-member floor.
        self._mission("touch agentos/service.py", root="/repos/one",
                      writable=["agentos/service.py"])
        self._mission("touch agentos/service.py again", root="/repos/two",
                      writable=["agentos/service.py"])
        self.assertEqual(scan(self.g), [])

    def test_single_mission_with_many_artifacts_yields_nothing(self):
        # 3+ members but only ONE mission: repetition needs distinct missions.
        mission = self._mission("solo agentos/service.py work",
                                root="/repos/one",
                                writable=["agentos/service.py"])
        run = self._run(mission, "edit agentos/service.py")
        self._evidence(run, ["python3", "-m", "unittest", "tests/test_service.py"])
        self.assertEqual(scan(self.g), [])

    def test_unrelated_missions_yield_nothing(self):
        for i, (root, path) in enumerate((
            ("/repos/art", "canvas/draw.py"),
            ("/repos/db", "sql/schema.sql"),
            ("/repos/net", "wire/socket.go"),
        )):
            mission = self._mission(f"work {i}", root=root, writable=[path])
            self._run(mission, f"please edit {path}")
        self.assertEqual(scan(self.g), [])


class ScanIsReadOnlyTest(SkillscanTestBase):
    def test_scan_appends_no_node_and_no_edge(self):
        self._repeated_graph()
        before = self._counts()
        candidates = scan(self.g)
        self.assertTrue(candidates)
        self.assertEqual(self._counts(), before)

    def test_scan_on_empty_graph_writes_nothing_and_returns_nothing(self):
        before = self._counts()
        self.assertEqual(scan(self.g), [])
        self.assertEqual(self._counts(), before)

    def test_repeated_scans_write_nothing(self):
        self._repeated_graph()
        before = self._counts()
        for _ in range(3):
            scan(self.g)
        self.assertEqual(self._counts(), before)


class RankingTest(SkillscanTestBase):
    def test_cross_repo_ranks_first_and_order_is_stable(self):
        self._repeated_graph()
        # A purely single-repo cluster in a third repository.
        for i in range(3):
            mission = self._mission(
                f"tune agentos/backlog.py pass {i}",
                root="/repos/three",
                writable=["agentos/backlog.py"],
            )
            self._run(mission, f"edit agentos/backlog.py ({i})")

        candidates = scan(self.g)
        self.assertTrue(candidates)
        cross_repo = [len(c["repository_roots"]) > 1 for c in candidates]
        # Every cross-repo candidate precedes every single-repo one.
        self.assertEqual(cross_repo, sorted(cross_repo, reverse=True))
        self.assertTrue(cross_repo[0])

        # Deterministic: same graph, same ordered list, every time.
        signatures = [c["signature"] for c in candidates]
        for _ in range(3):
            self.assertEqual([c["signature"] for c in scan(self.g)], signatures)

    def test_within_tier_sorted_by_member_count_then_weight(self):
        self._repeated_graph()
        candidates = [c for c in scan(self.g) if len(c["repository_roots"]) > 1]
        self.assertTrue(candidates)
        keys = [(-c["member_count"], -c["weight"], c["signature"])
                for c in candidates]
        self.assertEqual(keys, sorted(keys))

    def test_signature_is_stable_across_insertion_order(self):
        first = scan(self.g)
        self.assertEqual(first, [])
        self._repeated_graph()
        signatures = {c["signature"] for c in scan(self.g)}

        # Same logical graph built in a different order in a fresh project.
        other = ProjectGraph(self.database, self.scope, self.private)
        for root in ("/repos/two", "/repos/one", "/repos/one"):
            mission = other.put_node(
                "Mission",
                {
                    "goal": "extend agentos/service.py handler",
                    "engine": "stub",
                    "repository": {"root": root, "base_branch": "main"},
                    "writable_paths": ["agentos/service.py"],
                },
                PROV,
            )
            run = other.put_node(
                "Run",
                {"engine": "stub", "prompt": "edit agentos/service.py",
                 "run_dir": "/state/runs/x"},
                PROV,
            )
            other.put_edge(mission.id, run.id, "executed_as")
        other_signatures = {c["signature"] for c in scan(other)}
        self.assertTrue(signatures & other_signatures)


class RecordCandidateTest(SkillscanTestBase):
    def _first_cross_repo(self):
        candidates = scan(self.g)
        cross = [c for c in candidates if len(c["repository_roots"]) > 1]
        self.assertTrue(cross)
        return cross[0]

    def test_record_appends_exactly_one_memory(self):
        self._repeated_graph()
        candidate = self._first_cross_repo()
        nodes_before, edges_before = self._counts()

        result = record_candidate(
            self.g, candidate, actor="brian", choice="adopted",
        )

        nodes_after, edges_after = self._counts()
        self.assertEqual(nodes_after, nodes_before + 1)
        self.assertEqual(edges_after, edges_before + len(candidate["missions"]))

        memory = self.g.require(result["memory_id"])
        self.assertEqual(memory.type, "Memory")
        self.assertEqual(memory.payload["kind"], "constraint")
        self.assertEqual(memory.provenance["creator"], "brian")
        self.assertIn(TAG, memory.payload["tags"])
        self.assertIn("adopted", memory.payload["tags"])
        self.assertTrue(any(
            tag == f"signature:{candidate['signature']}"
            for tag in memory.payload["tags"]
        ))
        self.assertEqual(
            memory.payload["scope"]["repo_root"],
            candidate["repository_roots"][0],
        )

    def test_record_links_derived_from_member_missions_only(self):
        self._repeated_graph()
        candidate = self._first_cross_repo()
        result = record_candidate(
            self.g, candidate, actor="agentos", choice="dismissed",
        )
        linked = self.g.neighbors(
            result["memory_id"], direction="out", kind="asserted",
        )
        self.assertEqual({edge.type for edge, _ in linked}, {"derived_from"})
        self.assertEqual(
            sorted(node.id for _, node in linked),
            sorted(candidate["missions"]),
        )
        for _, node in linked:
            self.assertEqual(node.type, "Mission")

    def _type_counts(self):
        with self.g.database.read_snapshot(self.g.scope) as conn:
            rows = conn.execute(
                "SELECT type, count(*) AS n FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                "GROUP BY type", (self.g.scope.workspace, self.g.project)).fetchall()
        return {row["type"]: row["n"] for row in rows}

    def test_only_memory_node_type_is_created(self):
        self._repeated_graph()
        before = {}
        before = self._type_counts()
        record_candidate(
            self.g, self._first_cross_repo(), actor="brian", choice="adopted",
        )
        after = self._type_counts()
        self.assertEqual(after.pop("Memory"), before.pop("Memory", 0) + 1)
        self.assertEqual(after, before)

    def test_invalid_choice_writes_nothing(self):
        self._repeated_graph()
        candidate = self._first_cross_repo()
        before = self._counts()
        with self.assertRaises(ValueError):
            record_candidate(self.g, candidate, actor="brian", choice="maybe")
        self.assertEqual(self._counts(), before)


class SuppressionTest(SkillscanTestBase):
    def test_recorded_signature_never_resurfaces(self):
        self._repeated_graph()
        candidates = scan(self.g)
        target = candidates[0]

        record_candidate(self.g, target, actor="brian", choice="adopted")

        after = scan(self.g)
        self.assertNotIn(
            target["signature"], {c["signature"] for c in after},
        )
        # Only that candidate went away; the rest are untouched.
        self.assertEqual(
            [c["signature"] for c in after],
            [c["signature"] for c in candidates if
             c["signature"] != target["signature"]],
        )

    def test_dismissed_candidate_is_suppressed_too(self):
        self._repeated_graph()
        target = scan(self.g)[0]
        record_candidate(self.g, target, actor="brian", choice="dismissed")
        self.assertNotIn(
            target["signature"], {c["signature"] for c in scan(self.g)},
        )

    def test_superseded_record_stops_suppressing(self):
        self._repeated_graph()
        target = scan(self.g)[0]
        first = record_candidate(
            self.g, target, actor="brian", choice="dismissed",
        )
        self.assertNotIn(
            target["signature"], {c["signature"] for c in scan(self.g)},
        )
        # A correction is a new Memory superseding the stale one; the stale
        # record no longer holds, so the candidate legitimately returns.
        correction = self.g.put_node(
            "Memory",
            {
                "scope": {"repo_root": "/repos/one", "slug": None},
                "kind": "constraint",
                "statement": "that dismissal was wrong",
                "detail": "",
                "tags": ["correction"],
                "source": {"node_id": "", "node_type": "manual",
                           "mission_id": None},
            },
            PROV,
        )
        self.g.put_edge(correction.id, first["memory_id"], "supersedes")
        self.assertIn(
            target["signature"], {c["signature"] for c in scan(self.g)},
        )


class DoctorSectionTest(SkillscanTestBase):
    def setUp(self):
        super().setUp()
        state = self.enterContext(tempfile.TemporaryDirectory(prefix="skillscan-doctor-"))
        self.g.state_root = Path(state).resolve()

    def test_shallow_report_skips_deep_scans_and_preserves_sections(self):
        from unittest import mock

        with (
            mock.patch.object(self.g, "verify_integrity") as chain,
            mock.patch("agentos.doctor.lifetime_usage") as usage,
            mock.patch("agentos.doctor.burn_report") as burn,
            mock.patch("agentos.doctor.scan") as skillscan,
            mock.patch("agentos.doctor.completed_backups") as backups,
            mock.patch("agentos.doctor.completed_mirrored") as mirrors,
            mock.patch("agentos.doctor.resolve_mirror") as mirror_resolution,
            mock.patch("agentos.doctor.last_drill") as drill,
            mock.patch("agentos.doctor.diagnose_hosts") as hosts,
            mock.patch("agentos.doctor.configuration_health") as apns,
            mock.patch("agentos.doctor.read_push_health") as push,
        ):
            statements = []
            execute = psycopg.Cursor.execute

            def traced(cursor, query, *args, **kwargs):
                statements.append(str(query))
                return execute(cursor, query, *args, **kwargs)

            with mock.patch.object(psycopg.Cursor, "execute", traced):
                report = diagnose(
                    self.g, deep=False, engine_capabilities={},
                )
        for expensive in (
            chain, usage, burn, skillscan, backups, mirrors,
            mirror_resolution, drill, hosts, apns, push,
        ):
            expensive.assert_not_called()
        self.assertEqual(report["projection"], "shallow")
        self.assertEqual(report["skill_candidates"]["status"], "deferred")
        self.assertEqual(report["lifetime_usage"]["status"], "deferred")
        self.assertEqual(report["usage"]["status"], "deferred")
        self.assertEqual(report["backups"]["status"], "deferred")
        self.assertEqual(report["worktrees_on_disk"]["status"], "deferred")
        self.assertFalse(report["lifetime_usage"]["complete"])
        sql = "\n".join(statements).lower()
        # No graph scan: the one native node read is a typed, bounded lookup.
        graph_reads = [text.lower() for text in statements
                       if " from graph_nodes" in text.lower() or " from graph_edges" in text.lower()]
        self.assertNotIn(" from graph_edges", sql)
        for text in graph_reads:
            self.assertIn("type=%s", text)
            self.assertIn("limit", text)
        self.assertNotIn("github_deferrals", sql)

    def test_diagnose_does_not_write_to_the_graph(self):
        self._repeated_graph()
        before = self._counts()
        diagnose(self.g, mirror=NO_MIRROR)
        self.assertEqual(self._counts(), before)

    def test_shallow_diagnose_does_not_write_to_the_graph(self):
        self._repeated_graph()
        before = self._counts()
        diagnose(self.g, deep=False, engine_capabilities={})
        self.assertEqual(self._counts(), before)


class ArchitectureHalfLifeTest(unittest.TestCase):
    """Deterministic artifact/view half-life promise and drift trends."""

    FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "architecture_half_life"

    def _load_fixture(self, name: str) -> tuple[list[dict], dict]:
        manifest = json.loads((self.FIXTURE_DIR / name).read_text(encoding="utf-8"))
        snapshots: list[dict] = []
        for entry in manifest.get("snapshots", []):
            source_file = entry.get("source_file")
            source_text = ""
            if source_file:
                source_text = (self.FIXTURE_DIR / source_file).read_text(encoding="utf-8")
            # Inline source_text overrides file
            if "source_text" in entry:
                source_text = entry["source_text"]
            snap = dict(entry)
            snap["source_text"] = source_text
            snapshots.append(snap)
        return snapshots, manifest

    def test_evaluate_promise_zero_false_positives_on_real_graph(self):
        from agentos.architecture_half_life import evaluate_promise, FORBIDDEN_PREFIXES, PROMISE

        self.assertEqual(PROMISE["target_module"], "agentos/graph.py")
        self.assertIn("agentos.server", PROMISE["forbidden_prefixes"])
        self.assertIn("agentos.web", PROMISE["forbidden_prefixes"])
        # Principle sourcing
        principle = str(PROMISE.get("principle") or PROMISE.get("principle_source") or "")
        self.assertIn("Human-readable views are generated from artifacts", principle)

        real_source = (Path(__file__).resolve().parents[1] / "agentos" / "graph.py").read_text(encoding="utf-8")
        result = evaluate_promise(real_source)
        self.assertEqual(result["violation_count"], 0, f"unexpected violations: {result['violations']}")
        self.assertTrue(result["clean"])
        self.assertEqual(result["violations"], [])
        # All forbidden prefixes declared
        self.assertEqual(set(result["forbidden_prefixes"]), set(FORBIDDEN_PREFIXES))

    def test_evaluate_promise_reports_module_level_forbidden_import(self):
        from agentos.architecture_half_life import evaluate_promise

        synthetic = "import agentos.server\nx = 1\n"
        result = evaluate_promise(synthetic)
        self.assertEqual(result["violation_count"], 1)
        self.assertFalse(result["clean"])
        v = result["violations"][0]
        self.assertIn("agentos.server", v["statement"])
        self.assertEqual(v["line"], 1)
        self.assertEqual(v["module"], "agentos.server")

        # from-style at module level
        result2 = evaluate_promise("from agentos.web import app\n")
        self.assertEqual(result2["violation_count"], 1)
        self.assertEqual(result2["violations"][0]["module"], "agentos.web")
        # inner import (inside function) must NOT be flagged — zero false positives on nesting
        result3 = evaluate_promise("def f():\n    import agentos.server\n")
        self.assertEqual(result3["violation_count"], 0)
        self.assertTrue(result3["clean"])

        for forbidden in ("agentos.tui", "agentos.tui_app", "agentos.mission_pages", "agentos.streamview"):
            r = evaluate_promise(f"import {forbidden}\n")
            self.assertEqual(r["violation_count"], 1, f"expected violation for {forbidden}")

    def test_promise_trend_stable_fixture(self):
        from agentos.architecture_half_life import promise_trend

        snapshots, manifest = self._load_fixture("stable.json")
        result = promise_trend(snapshots)
        self.assertEqual(result["trend"], "stable")
        self.assertEqual(result["baseline_violation_count"], 0)
        for snap in result["snapshots"]:
            self.assertEqual(snap["violation_count"], 0)

    def test_promise_trend_degrading_fixture_names_contributing_mission(self):
        from agentos.architecture_half_life import promise_trend

        snapshots, manifest = self._load_fixture("degrading.json")
        result = promise_trend(snapshots)
        self.assertEqual(result["trend"], "degrading")
        self.assertIn("contributing_mission", result)
        expected_mid = manifest.get("expected_contributing_mission")
        if expected_mid:
            self.assertEqual(result["contributing_mission"], expected_mid)
        # Must name the violating mission, not silently guess
        self.assertTrue(result["contributing_mission"])

    def test_promise_trend_superseded_fixture_distinguishes_justified_migration(self):
        from agentos.architecture_half_life import promise_trend

        snapshots, manifest = self._load_fixture("superseded.json")
        result = promise_trend(snapshots)
        self.assertEqual(result["trend"], "superseded")
        expected_did = manifest.get("expected_superseding_decision")
        if expected_did:
            self.assertEqual(result.get("superseding_decision") or result.get("superseding_decision_id"), expected_did)

        # Same violating source WITHOUT the decision must be degrading
        degrading_source = snapshots[1]["source_text"]
        baseline_source = snapshots[0]["source_text"]
        degrading_snaps = [
            {"label": "base", "source_text": baseline_source, "mission_id": "MID-BASE"},
            {"label": "v2", "source_text": degrading_source, "mission_id": "MID-V2"},
        ]
        from agentos.architecture_half_life import promise_trend as pt2

        self.assertEqual(pt2(degrading_snaps)["trend"], "degrading")

    def test_promise_trend_marks_uncertainty_when_mission_linkage_missing(self):
        from agentos.architecture_half_life import promise_trend

        clean_text = (self.FIXTURE_DIR / "clean.py").read_text(encoding="utf-8")
        viol_text = (self.FIXTURE_DIR / "violating.py").read_text(encoding="utf-8")
        # No mission linkage at all on degrading snapshot
        snapshots = [
            {"label": "base", "source_text": clean_text},
            {"label": "v2", "source_text": viol_text},
        ]
        result = promise_trend(snapshots)
        self.assertEqual(result["trend"], "degrading")
        self.assertTrue(result["uncertainties"])
        self.assertTrue(any(u.get("uncertain") for u in result["uncertainties"]))


class ArchitectureHalfLifeReportTest(NativeCase):
    """The half-life report resolves its missions and decisions in the graph."""

    FIXTURE_DIR = ArchitectureHalfLifeTest.FIXTURE_DIR

    def test_architecture_half_life_report_resolves_graph_and_marks_uncertainty(self):
        from agentos.architecture_half_life import architecture_half_life_report

        # Graph with real mission/decision for stable/degrading/superseded
        g = self.graph
        prov = {"creator": "test"}
        m_base = g.put_node(
            "Mission",
            {"goal": "baseline", "engine": "stub", "repository": {"root": "/r", "base_branch": "main"}, "writable_paths": []},
            prov,
        )
        m_v2 = g.put_node(
            "Mission",
            {"goal": "v2", "engine": "stub", "repository": {"root": "/r", "base_branch": "main"}, "writable_paths": []},
            prov,
        )
        decision = g.put_node(
            "Decision",
            {"title": "migrate view dependency", "kind": "architecture"},
            {"creator": "brian", "mission": m_v2.id},
        )
        g.put_edge(decision.id, m_base.id, "supersedes")

        clean_text = (self.FIXTURE_DIR / "clean.py").read_text(encoding="utf-8")
        viol_text = (self.FIXTURE_DIR / "violating.py").read_text(encoding="utf-8")

        # Resolved superseded case
        snapshots = [
            {"label": "base", "source_text": clean_text, "mission_id": m_base.id},
            {"label": "v2", "source_text": viol_text, "mission_id": m_v2.id, "superseding_decision": decision.id},
        ]
        report = architecture_half_life_report(g, snapshots)
        self.assertEqual(report["trend"], "superseded")
        self.assertFalse(report["uncertain"])
        v2 = [s for s in report["snapshots"] if s["label"] == "v2"][0]
        self.assertTrue(v2["mission"]["resolved"])
        self.assertTrue(v2["decision"]["resolved"])
        self.assertEqual(v2["decision"]["id"], decision.id)
        self.assertIn(m_base.id, v2["decision"].get("supersedes", []))

        # Missing mission/decision → uncertain, not silently omitted or falsely resolved
        snapshots_uncertain = [
            {"label": "base", "source_text": clean_text, "mission_id": m_base.id},
            {"label": "v2-uncertain", "source_text": viol_text, "mission_id": "01MISSING0000000000000001"},
        ]
        report2 = architecture_half_life_report(g, snapshots_uncertain)
        self.assertTrue(report2["uncertain"])
        self.assertTrue(any(u["kind"] == "mission" for u in report2["uncertainties"]))
        v2u = [s for s in report2["snapshots"] if s["label"] == "v2-uncertain"][0]
        self.assertEqual(v2u["mission"]["resolved"], False)
        self.assertTrue(v2u["mission"]["uncertain"])

        snapshots_missing_decision = [
            {"label": "base", "source_text": clean_text, "mission_id": m_base.id},
            {"label": "v2", "source_text": viol_text, "mission_id": m_v2.id, "superseding_decision": "01MISSINGDECISION00000001"},
        ]
        report3 = architecture_half_life_report(g, snapshots_missing_decision)
        self.assertTrue(report3["uncertain"])
        self.assertTrue(any(u["kind"] == "decision" for u in report3["uncertainties"]))
        v2d = [s for s in report3["snapshots"] if s["label"] == "v2"][0]
        self.assertEqual(v2d["decision"]["resolved"], False)
        self.assertTrue(v2d["decision"]["uncertain"])


"""Orientation Map orientation_map.py tests (additive, fixture-repo proven)."""

import json as _json
import os as _os
import subprocess as _subprocess
import tempfile as _tempfile
from pathlib import Path as _Path

from agentos.orientation_map import (
    OrientationEntry,
    OrientationMap,
    SCHEMA_VERSION,
    VALID_CATEGORIES,
    apply_edits,
    build_map,
    dumps,
    estimate_entry_tokens,
    estimate_map_tokens,
    loads,
    resolve_map,
    validate_map,
)


def _git(cwd, *args):
    return _subprocess.run(
        ["/usr/bin/git", *args], cwd=str(cwd), capture_output=True, text=True,
        check=True, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                         "HOME": str(cwd)},
    ).stdout.strip()


def _make_entry(*, category="hotspot", summary="test summary",
                source_paths=("agentos/service.py",),
                source_commit="abc123def456",
                confidence=0.8,
                last_validated="abc123def456",
                invalidation_surface=("agentos/service.py",)):
    return OrientationEntry(
        category=category,
        summary=summary,
        source_paths=tuple(source_paths),
        source_commit=source_commit,
        confidence=float(confidence),
        last_validated=last_validated,
        invalidation_surface=tuple(invalidation_surface),
    )


def _ephemeral_repo(tmp_root: _Path) -> tuple[_Path, str]:
    """Create a synthetic git repo with one committed file, return (repo, head)."""
    repo = _Path(_tempfile.mkdtemp(dir=str(tmp_root)))
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "agentos").mkdir(parents=True, exist_ok=True)
    (repo / "agentos" / "service.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, head


class OrientationMapBudgetTest(unittest.TestCase):
    def test_budget_enforcement_evicts_lowest_value_entries(self):
        # Each entry ~ summary words + paths + overhead; use small budget to force eviction.
        entries = [
            _make_entry(summary=f"entry {i} with some detailed summary words for budget test",
                        category="hotspot", confidence=0.9 - i * 0.1,
                        source_paths=(f"mod/{i}.py",),
                        invalidation_surface=(f"mod/{i}.py",))
            for i in range(5)
        ]
        # compute total to exceed a tiny budget
        total = sum(estimate_entry_tokens(e) for e in entries)
        budget = total // 2  # force eviction
        self.assertGreater(total, budget)
        result = build_map(None, entries, budget)
        self.assertLessEqual(estimate_map_tokens(result), budget)
        # lowest confidence entries should be evicted (higher confidence retained)
        kept_summaries = {e.summary for e in result.entries}
        # entry 0 has highest confidence, should survive; last entry lowest, should be evicted
        self.assertIn(entries[0].summary, kept_summaries)
        self.assertNotIn(entries[-1].summary, kept_summaries)

    def test_budget_output_is_byte_identical_on_rerun_and_order_independent(self):
        entries_a = [
            _make_entry(summary="alpha summary for determinism check",
                        category="verification-command", confidence=0.8,
                        source_paths=("a.py",), invalidation_surface=("a.py",)),
            _make_entry(summary="beta summary for determinism check",
                        category="hotspot", confidence=0.8,
                        source_paths=("b.py",), invalidation_surface=("b.py",)),
            _make_entry(summary="gamma summary for determinism check",
                        category="schema-or-constant", confidence=0.7,
                        source_paths=("c.py",), invalidation_surface=("c.py",)),
        ]
        entries_b = list(reversed(entries_a))
        budget = 999
        # large budget: all kept but order of input should not affect output
        out_a = dumps(build_map(None, entries_a, budget))
        out_b = dumps(build_map(None, entries_b, budget))
        self.assertEqual(out_a, out_b)
        # rerun byte-identical
        out_a2 = dumps(build_map(None, entries_a, budget))
        self.assertEqual(out_a, out_a2)

        # small budget: deterministic eviction regardless of order
        small_budget = estimate_entry_tokens(entries_a[0]) + estimate_entry_tokens(entries_a[1])
        # Pick budget that forces one eviction
        small_a = dumps(build_map(None, entries_a, small_budget))
        small_b = dumps(build_map(None, entries_b, small_budget))
        self.assertEqual(small_a, small_b)
        # rerun identical
        self.assertEqual(small_a, dumps(build_map(None, entries_a, small_budget)))

    def test_existing_plus_proposed_merge_respects_budget(self):
        existing = OrientationMap(entries=(
            _make_entry(summary="existing entry one",
                        category="authority-location", confidence=0.9,
                        source_paths=("auth.py",), invalidation_surface=("auth.py",)),
        ))
        proposed = [
            _make_entry(summary="proposed entry two",
                        category="architectural-boundary", confidence=0.6,
                        source_paths=("arch.py",), invalidation_surface=("arch.py",)),
            _make_entry(summary="proposed entry three",
                        category="module-ownership-seam", confidence=0.5,
                        source_paths=("mod.py",), invalidation_surface=("mod.py",)),
        ]
        total = sum(estimate_entry_tokens(e) for e in list(existing.entries) + proposed)
        budget = estimate_entry_tokens(list(existing.entries)[0]) + estimate_entry_tokens(proposed[0])
        self.assertLess(budget, total)
        result = build_map(existing, proposed, budget)
        self.assertLessEqual(estimate_map_tokens(result), budget)
        # apply_edits alias behaves identically
        result2 = apply_edits(existing, proposed, budget)
        self.assertEqual(dumps(result), dumps(result2))


class OrientationMapProvenanceTest(unittest.TestCase):
    def test_every_returned_entry_carries_all_provenance_fields(self):
        entries = [
            _make_entry(summary=f"prov {i}", category=cat,
                        source_paths=(f"src/{i}.py",),
                        source_commit="deadbeef1234",
                        confidence=0.75,
                        last_validated="deadbeef1234:marker",
                        invalidation_surface=(f"src/{i}.py",))
            for i, cat in enumerate(sorted(VALID_CATEGORIES))
        ]
        result = build_map(None, entries, budget=10000)
        self.assertEqual(len(result.entries), len(entries))
        for e in result.entries:
            self.assertIn(e.category, VALID_CATEGORIES)
            self.assertTrue(e.summary.strip())
            self.assertTrue(len(e.source_paths) > 0)
            self.assertTrue(all(p.strip() for p in e.source_paths))
            self.assertTrue(e.source_commit.strip())
            self.assertIsInstance(e.confidence, float)
            self.assertGreaterEqual(e.confidence, 0.0)
            self.assertLessEqual(e.confidence, 1.0)
            self.assertTrue(e.last_validated.strip())
            self.assertTrue(len(e.invalidation_surface) > 0)
            self.assertTrue(all(p.strip() for p in e.invalidation_surface))

    def test_serialization_preserves_all_provenance_fields_and_schema_version(self):
        entry = _make_entry()
        om = build_map(None, [entry], budget=10000)
        data = _json.loads(dumps(om))
        self.assertEqual(data["schema_version"], SCHEMA_VERSION)
        self.assertEqual(len(data["entries"]), 1)
        raw = data["entries"][0]
        for field in ("category", "summary", "source_paths", "source_commit",
                      "confidence", "last_validated", "invalidation_surface"):
            self.assertIn(field, raw)
            self.assertTrue(raw[field] not in (None, "", []))
        # round-trip preserves equality
        restored = loads(dumps(om))
        self.assertEqual(dumps(restored), dumps(om))

    def test_deterministic_json_stable_field_ordering(self):
        e1 = _make_entry(summary="zeta", category="hotspot", confidence=0.9,
                         source_paths=("z.py",), invalidation_surface=("z.py",))
        e2 = _make_entry(summary="alpha", category="hotspot", confidence=0.9,
                         source_paths=("a.py",), invalidation_surface=("a.py",))
        # insert in opposite order; serialized output must be identical (stable sort)
        a = dumps(build_map(None, [e1, e2], budget=10000))
        b = dumps(build_map(None, [e2, e1], budget=10000))
        self.assertEqual(a, b)
        # raw JSON keys are sorted
        parsed = _json.loads(a)
        self.assertEqual(list(parsed.keys()), sorted(parsed.keys()))


class OrientationMapStalenessTest(unittest.TestCase):
    def test_stale_surface_after_commit_is_downgraded_or_removed(self):
        with _tempfile.TemporaryDirectory() as tmp:
            tmp_path = _Path(tmp)
            repo, head = _ephemeral_repo(tmp_path)
            # entry tracks agentos/service.py with last_validated at initial head
            entry = _make_entry(
                summary="service hotspot summary",
                category="hotspot",
                source_paths=("agentos/service.py",),
                source_commit=head,
                confidence=0.9,
                last_validated=head,
                invalidation_surface=("agentos/service.py",),
            )
            om = OrientationMap(entries=(entry,), schema_version=SCHEMA_VERSION)
            # modify the tracked file and commit
            (repo / "agentos" / "service.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", "agentos/service.py")
            _git(repo, "commit", "-qm", "change service")
            # resolve should downgrade or remove, never leave confidence unchanged
            resolved = resolve_map(om, repo)
            if len(resolved.entries) == 0:
                # removed is valid
                pass
            else:
                self.assertEqual(len(resolved.entries), 1)
                self.assertLess(resolved.entries[0].confidence, entry.confidence)
            # validate alias identical
            resolved2 = validate_map(om, repo)
            self.assertEqual(dumps(resolved), dumps(resolved2))

    def test_untouched_surface_keeps_confidence_unchanged(self):
        with _tempfile.TemporaryDirectory() as tmp:
            tmp_path = _Path(tmp)
            repo, head = _ephemeral_repo(tmp_path)
            entry = _make_entry(
                summary="unrelated hotspot",
                category="hotspot",
                source_paths=("agentos/other.py",),
                source_commit=head,
                confidence=0.85,
                last_validated=head,
                invalidation_surface=("agentos/other.py",),
            )
            om = OrientationMap(entries=(entry,), schema_version=SCHEMA_VERSION)
            # change a different file, not the tracked one
            (repo / "agentos" / "service.py").write_text("x = 999\n", encoding="utf-8")
            _git(repo, "add", "agentos/service.py")
            _git(repo, "commit", "-qm", "change unrelated")
            resolved = resolve_map(om, repo)
            self.assertEqual(len(resolved.entries), 1)
            self.assertEqual(resolved.entries[0].confidence, entry.confidence)
            self.assertEqual(resolved.entries[0].summary, entry.summary)

    def test_renamed_path_is_treated_as_stale(self):
        with _tempfile.TemporaryDirectory() as tmp:
            tmp_path = _Path(tmp)
            repo, head = _ephemeral_repo(tmp_path)
            entry = _make_entry(
                summary="service hotspot for rename test",
                category="hotspot",
                source_paths=("agentos/service.py",),
                source_commit=head,
                confidence=0.9,
                last_validated=head,
                invalidation_surface=("agentos/service.py",),
            )
            om = OrientationMap(entries=(entry,), schema_version=SCHEMA_VERSION)
            # rename the file
            _git(repo, "mv", "agentos/service.py", "agentos/service_renamed.py")
            _git(repo, "commit", "-qm", "rename service")
            resolved = resolve_map(om, repo)
            # either removed or downgraded, but not unchanged
            if resolved.entries:
                self.assertLess(resolved.entries[0].confidence, entry.confidence)
            else:
                self.assertEqual(len(resolved.entries), 0)

    def test_deleted_path_is_treated_as_stale(self):
        with _tempfile.TemporaryDirectory() as tmp:
            tmp_path = _Path(tmp)
            repo, head = _ephemeral_repo(tmp_path)
            entry = _make_entry(
                summary="service hotspot for delete test",
                category="hotspot",
                source_paths=("agentos/service.py",),
                source_commit=head,
                confidence=0.9,
                last_validated=head,
                invalidation_surface=("agentos/service.py",),
            )
            om = OrientationMap(entries=(entry,), schema_version=SCHEMA_VERSION)
            (repo / "agentos" / "service.py").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "delete service")
            resolved = resolve_map(om, repo)
            if resolved.entries:
                self.assertLess(resolved.entries[0].confidence, entry.confidence)
            else:
                self.assertEqual(len(resolved.entries), 0)


if __name__ == "__main__":
    unittest.main()
