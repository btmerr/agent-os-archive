"""The graph mart is private, epoch-aware, read-only, and analytically honest."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import shutil
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "graphmart_tool", ROOT / "tools/graphmart.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "factory_report_installer", ROOT / "tools/install-factory-report.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class GraphMartTest(unittest.TestCase):
    def test_install_restores_prior_registration_after_activation_failure(self):
        import io
        from unittest import mock
        installer = load_installer()
        cases = [(stage, prior, "ok") for stage in
                 ("ok", "serialize", "replace", "bootstrap_exception", "bootstrap_return")
                 for prior in (False, True)]
        cases += [(stage, True, restore) for stage in ("replace", "bootstrap_exception")
                  for restore in ("exception", "return")]
        for stage, prior, restore in cases:
            with self.subTest(stage=stage, prior=prior, restore=restore), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp); path = installer.plist_path(home)
                path.parent.mkdir(parents=True)
                if prior:
                    path.write_bytes(b"exact previous plist")
                original = OSError("original activation error")
                seen = []
                def bootstrap(target):
                    seen.append(target.read_bytes())
                    restoring = stage == "replace" or len(seen) == 2
                    if restoring and restore == "exception":
                        raise OSError("restoration error")
                    if not restoring and stage == "bootstrap_exception":
                        raise original
                    failed = (restoring and restore == "return") or (not restoring and stage == "bootstrap_return")
                    return installer.subprocess.CompletedProcess([], int(failed), stderr="bootstrap rejected")
                with mock.patch.object(installer.Path, "home", return_value=home), \
                        mock.patch.object(installer, "_bootout") as bootout, \
                        mock.patch.object(installer, "_bootstrap", side_effect=bootstrap), \
                        mock.patch.object(installer.plistlib, "dump", wraps=installer.plistlib.dump,
                                          side_effect=original if stage == "serialize" else None), \
                        mock.patch.object(installer.os, "replace", wraps=installer.os.replace,
                                          side_effect=original if stage == "replace" else None), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as errors, \
                        mock.patch("sys.stdout", new_callable=io.StringIO):
                    if stage == "ok":
                        installer.install(ROOT, Path(sys.executable), home / "state")
                    else:
                        with self.assertRaises((OSError, SystemExit)) as caught:
                            installer.install(ROOT, Path(sys.executable), home / "state")
                        if stage != "bootstrap_return":
                            self.assertIs(caught.exception, original)
                        else:
                            self.assertIn("launchctl bootstrap failed: bootstrap rejected", str(caught.exception))
                    self.assertEqual("installer rollback failed:" in errors.getvalue(), restore != "ok")
                self.assertEqual(bootout.call_count, int(stage != "serialize"))
                expected = int(stage not in ("serialize", "replace")) + int(prior and stage not in ("ok", "serialize"))
                self.assertEqual(len(seen), expected)
                if prior and stage != "ok":
                    self.assertEqual(path.read_bytes(), b"exact previous plist")
                    if stage != "serialize":
                        self.assertEqual(seen[-1], b"exact previous plist")
                else:
                    self.assertEqual(path.exists(), stage == "ok")
                self.assertFalse(path.with_suffix(".plist.tmp").exists())

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.archive = self.root / "archive" / "epoch-001"
        self.archive.mkdir(parents=True)
        archive_db = self.archive / "epoch-001-graph.sqlite3"
        self._source(archive_db, epoch=1, current=False)
        digest = "sha256:" + hashlib.sha256(archive_db.read_bytes()).hexdigest()
        (self.archive / "manifest.json").write_text(json.dumps({
            "epoch": 1, "database": archive_db.name,
            "database_sha256": digest,
        }), encoding="utf-8")
        # The state root selects PostgreSQL; its export is this fixture file.
        (self.root / "postgres.json").write_text("{}", encoding="utf-8")
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        self.live = Path(self.tmp.name) / "native-export.sqlite3"
        self._source(self.live, epoch=2, current=True)
        self.enterContext(mock.patch.object(
            self.tool, "snapshot_graph",
            lambda source, target: shutil.copyfile(self.live, target)))
        (self.root / "epoch.json").write_text(
            json.dumps({"epoch": 2}), encoding="utf-8")

    @staticmethod
    def _source(path: Path, *, epoch: int, current: bool) -> None:
        connection = sqlite3.connect(path)
        connection.executescript("""
        CREATE TABLE nodes (
          id TEXT PRIMARY KEY, type TEXT NOT NULL, payload TEXT NOT NULL,
          provenance TEXT NOT NULL, digest TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE edges (
          id INTEGER PRIMARY KEY AUTOINCREMENT, src TEXT NOT NULL,
          dst TEXT NOT NULL, type TEXT NOT NULL, kind TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE missions (mission_id TEXT PRIMARY KEY, state TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('report_source', 'postgresql-fixture');
        """)
        counter = 0

        def node(kind, name, at, payload=None, provenance=None):
            nonlocal counter
            counter += 1
            node_id = f"e{epoch}-{name}"
            connection.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?)",
                (node_id, kind, json.dumps(payload or {}, sort_keys=True),
                 json.dumps(provenance or {"creator": "test"}, sort_keys=True),
                 f"digest-{counter}", at),
            )
            return node_id

        def edge(src, dst, kind, at):
            connection.execute(
                "INSERT INTO edges(src,dst,type,kind,created_at) VALUES(?,?,?,?,?)",
                (src, dst, kind, "asserted", at),
            )

        if not current:
            mission = node("Mission", "mission", "2026-07-01T00:00:00Z", {
                "goal": "old shipped work", "engine": "codex",
                "engine_mix": {"execution": "codex"},
                "repository": {"root": "/repo", "slug": "owner/repo"},
            })
            connection.execute("INSERT INTO missions VALUES(?,?)",
                               (mission, "MERGED"))
            run = node("Run", "run", "2026-07-01T00:05:00Z", {
                "engine": "codex", "started_at": "2026-07-01T00:05:00Z",
            })
            edge(mission, run, "executed_as", "2026-07-01T00:05:00Z")
            usage = node("Event", "usage", "2026-07-01T00:15:00Z", {
                "kind": "run.usage", "engine": "codex", "tokens": 50,
                "cost_usd": 1.25, "wall_time_seconds": 600,
            })
            edge(run, usage, "produced", "2026-07-01T00:15:00Z")
            blocked_review = node(
                "Review", "blocked-review", "2026-07-01T00:16:00Z", {
                    "approve": False, "reviewer_engine": "codex",
                    "head_commit": "old-head", "blockers": ["proxy"],
                })
            approved_review = node(
                "Review", "approved-review", "2026-07-01T00:17:00Z", {
                    "approve": True, "reviewer_engine": "codex",
                    "head_commit": "old-head", "blockers": [],
                })
            edge(run, blocked_review, "reviewed_by",
                 "2026-07-01T00:16:00Z")
            edge(run, approved_review, "reviewed_by",
                 "2026-07-01T00:17:00Z")
            merge = node("Receipt", "merge", "2026-07-01T00:20:00Z", {
                "effect": "merge", "run": run, "sha": "old-sha",
            }, {"creator": "agentos", "mission": mission})
            edge(merge, run, "receipt_of", "2026-07-01T00:20:00Z")
            connection.commit()
            connection.close()
            return

        for suffix, day, base_hour, recovery in (
            ("a", "2026-08-20", 0, True),
            ("b", "2026-08-20", 2, False),
            ("prior", "2026-08-13", 0, False),
        ):
            idea = node("Idea", f"idea-{suffix}",
                        f"{day}T{base_hour:02d}:00:00Z")
            conversation = node("Conversation", f"conversation-{suffix}",
                                f"{day}T{base_hour:02d}:01:00Z")
            mission = node("Mission", f"mission-{suffix}",
                           f"{day}T{base_hour:02d}:02:00Z", {
                "goal": f"ship {suffix}", "engine": "claude",
                "engine_mix": {"execution": "claude", "planning": "codex",
                               "review": "codex"},
                "repository": {"root": "/repo", "slug": "owner/repo"},
                "mission_class": "code",
            })
            edge(conversation, idea, "derived_from",
                 f"{day}T{base_hour:02d}:02:00Z")
            edge(conversation, mission, "proposes",
                 f"{day}T{base_hour:02d}:02:00Z")
            connection.execute("INSERT INTO missions VALUES(?,?)",
                               (mission, "MERGED"))
            decision = node("Decision", f"decision-{suffix}",
                            f"{day}T{base_hour:02d}:03:00Z",
                            {"title": "Approve", "options": ["approve"]})
            answer = node("Answer", f"answer-{suffix}",
                          f"{day}T{base_hour:02d}:04:00Z",
                          {"choice": "approve", "approver": "owner"})
            edge(decision, mission, "decides",
                 f"{day}T{base_hour:02d}:03:00Z")
            edge(answer, decision, "answers",
                 f"{day}T{base_hour:02d}:04:00Z")
            run = node("Run", f"run-{suffix}",
                       f"{day}T{base_hour:02d}:05:00Z", {
                "engine": "claude", "started_at":
                    f"{day}T{base_hour:02d}:05:00Z",
                "prompt_ref": {
                    "template": {
                        "id": "executor.mission",
                        "version": {"a": 7, "b": 8, "prior": 6}[suffix],
                        "digest": f"sha256:template-{suffix}",
                    },
                    "prompt_digest": f"sha256:prompt-{suffix}",
                    "prompt_chars": 100,
                },
            })
            edge(mission, run, "executed_as",
                 f"{day}T{base_hour:02d}:05:00Z")
            usage = node("Event", f"usage-{suffix}",
                         f"{day}T{base_hour:02d}:15:00Z", {
                "kind": "run.usage", "engine": "claude", "tokens": 100,
                "cost_usd": 2.0, "wall_time_seconds": 600,
            })
            edge(run, usage, "produced",
                 f"{day}T{base_hour:02d}:15:00Z")
            manifest = node("Event", f"manifest-{suffix}",
                            f"{day}T{base_hour:02d}:16:00Z", {
                "kind": "manifest.observed",
                "head_commit": f"head-{suffix}",
                "manifest_digest": f"sha256:manifest-{suffix}",
                "manifest": {"entries": [{"binary": False}]},
                "candidate_stats": {
                    "files": 1, "lines_added": 8,
                    "lines_removed": 2, "diff_lines": 10,
                },
            })
            edge(run, manifest, "produced",
                 f"{day}T{base_hour:02d}:16:00Z")
            states = (("APPROVED", 4), ("APPROVED", 4), ("RUNNING", 5),
                      ("VERIFYING", 15), ("REVIEWING", 17),
                      ("DRAFT_READY", 18), ("MERGED", 20))
            for index, (state, minute) in enumerate(states):
                event = node("Event", f"transition-{suffix}-{index}",
                             f"{day}T{base_hour:02d}:{minute:02d}:00Z", {
                    "kind": "workflow.transition", "mission": mission,
                    "state": state, "trigger": state.lower(),
                })
                edge(mission, event, "produced",
                     f"{day}T{base_hour:02d}:{minute:02d}:00Z")
            review = node("Review", f"review-{suffix}",
                          f"{day}T{base_hour:02d}:17:30Z", {
                "approve": True, "reviewer_engine": "codex",
                "head_commit": f"head-{suffix}",
                "manifest_digest": f"sha256:manifest-{suffix}",
                "blockers": [],
            })
            edge(run, review, "reviewed_by",
                 f"{day}T{base_hour:02d}:17:30Z")
            pull_request = node("Receipt", f"pr-{suffix}",
                                f"{day}T{base_hour:02d}:18:30Z", {
                "effect": "pull_request", "run": run,
            }, {"creator": "agentos", "mission": mission})
            merge = node("Receipt", f"merge-{suffix}",
                         f"{day}T{base_hour:02d}:20:00Z", {
                "effect": "merge", "run": run, "sha": f"sha-{suffix}",
            }, {"creator": "agentos", "mission": mission})
            deploy = node("Receipt", f"deploy-{suffix}",
                          f"{day}T{base_hour:02d}:30:00Z", {
                "effect": "deploy", "run": run,
            }, {"creator": "agentos", "mission": mission})
            for receipt in (pull_request, merge, deploy):
                edge(receipt, run, "receipt_of",
                     f"{day}T{base_hour:02d}:30:00Z")
            if recovery:
                decision = node("Decision", "recovery-a",
                                f"{day}T00:10:00Z", {
                    "kind": "pipeline_recovery", "title": "Resume",
                    "options": ["resume"],
                })
                answer = node("Answer", "recovery-answer-a",
                              f"{day}T00:11:00Z",
                              {"choice": "resume", "approver": "owner"})
                edge(decision, mission, "decides", f"{day}T00:10:00Z")
                edge(answer, decision, "answers", f"{day}T00:11:00Z")
                late = node("Decision", "after-merge-a",
                            f"{day}T00:25:00Z", {
                    "kind": "follow_up", "title": "After merge",
                    "options": ["acknowledge"],
                })
                late_answer = node("Answer", "after-merge-answer-a",
                                   f"{day}T00:26:00Z", {
                    "choice": "acknowledge", "approver": "owner",
                })
                edge(late, mission, "decides", f"{day}T00:25:00Z")
                edge(late_answer, late, "answers", f"{day}T00:26:00Z")
        connection.commit()
        connection.close()

    def _append_run(
        self, name, at, *, run_payload, usage_payload=None,
        manifest_payload=None, review_payload=None,
    ):
        connection = sqlite3.connect(self.live)
        run_id = f"e2-extra-run-{name}"

        def add_node(node_id, node_type, payload):
            connection.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?)",
                (node_id, node_type, json.dumps(payload, sort_keys=True),
                 json.dumps({"creator": "test"}), f"digest-{node_id}", at),
            )

        def add_edge(src, dst, edge_type):
            connection.execute(
                "INSERT INTO edges(src,dst,type,kind,created_at) VALUES(?,?,?,?,?)",
                (src, dst, edge_type, "asserted", at),
            )

        add_node(run_id, "Run", run_payload)
        add_edge("e2-mission-a", run_id, "executed_as")
        if usage_payload is not None:
            usage_id = f"e2-extra-usage-{name}"
            add_node(usage_id, "Event", {
                "kind": "run.usage", **usage_payload,
            })
            add_edge(run_id, usage_id, "produced")
        if manifest_payload is not None:
            manifest_id = f"e2-extra-manifest-{name}"
            add_node(manifest_id, "Event", {
                "kind": "manifest.observed", **manifest_payload,
            })
            add_edge(run_id, manifest_id, "produced")
        if review_payload is not None:
            review_id = f"e2-extra-review-{name}"
            add_node(review_id, "Review", review_payload)
            add_edge(run_id, review_id, "reviewed_by")
        connection.commit()
        connection.close()
        return run_id

    def test_builds_epoch_aware_private_mart_without_mutating_live_graph(self):
        before = hashlib.sha256(self.live.read_bytes()).hexdigest()
        output = self.root / "analytics" / "graphmart.sqlite3"
        result = self.tool.build_mart(self.root, output)
        after = hashlib.sha256(self.live.read_bytes()).hexdigest()

        self.assertEqual(before, after)
        self.assertEqual(result["counts"]["epochs"], 2)
        self.assertEqual(result["counts"]["missions"], 4)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        connection = sqlite3.connect(output)
        try:
            sources = dict(connection.execute(
                "SELECT kind,source_path FROM epochs"))
        finally:
            connection.close()
        self.assertEqual(sources["postgresql"], str((self.root / "postgres.json").resolve()))
        self.assertEqual(sources["archive"], str(
            (self.archive / "epoch-001-graph.sqlite3").resolve()))

    def _loaded(self, source: Path, mart: Path, *, fresh: bool = True) -> None:
        connection = sqlite3.connect(mart)
        try:
            if fresh:
                connection.executescript(self.tool._DDL)
            self.tool._load_source(connection, self.tool.Source(
                2, "current", source, "sha256:fixture"))
            connection.commit()
        finally:
            connection.close()

    def test_an_incremental_load_equals_a_full_load_of_the_changed_graph(self):
        from agentos.graphmart_incremental import TABLE_KEYS, changed_component
        incremental, full = self.root / "incremental.sqlite3", self.root / "full.sqlite3"
        self._loaded(self.live, incremental)
        mart, source = sqlite3.connect(incremental), self.tool._connect_source(self.live)
        try:
            states = dict(source.execute("SELECT mission_id,state FROM missions"))
            self.assertEqual(changed_component(mart, 2, source, states), (set(), set()))
        finally:
            mart.close()
            source.close()
        changed = self.root / "changed.sqlite3"
        changed.write_bytes(self.live.read_bytes())
        connection = sqlite3.connect(changed)
        try:
            connection.execute("UPDATE nodes SET payload=? WHERE id='e2-mission-a'",
                               (json.dumps({"goal": "changed goal"}),))
            connection.execute("INSERT INTO edges(src,dst,type,kind,created_at) VALUES"
                               "('e2-mission-b','e2-idea-a','derived_from','asserted','2026-08-21T00:00:00Z')")
            connection.commit()
        finally:
            connection.close()
        self._loaded(changed, incremental, fresh=False)
        self._loaded(changed, full)
        left, right = sqlite3.connect(incremental), sqlite3.connect(full)
        try:
            for table in (*TABLE_KEYS, "edges", "epochs"):
                with self.subTest(table=table):
                    self.assertEqual(sorted(left.execute(f"SELECT * FROM {table}")),
                                     sorted(right.execute(f"SELECT * FROM {table}")))
            self.assertEqual(left.execute(
                "SELECT goal FROM missions WHERE mission_id='e2-mission-a'").fetchone()[0], "changed goal")
        finally:
            left.close()
            right.close()

    def test_flattens_v2_for_every_registered_execution_engine(self):
        engines = ("claude", "codex", "grok", "hermes", "kimi", "muse",
                   "opencode")
        for index, engine in enumerate(engines):
            self._append_run(
                engine, f"2026-08-21T{index:02d}:00:00Z",
                run_payload={"engine": engine, "model": f"{engine}-model"},
                usage_payload={"engine": engine, "tokens": index,
                               "cost_usd": index / 100},
            )
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        connection = sqlite3.connect(output)
        connection.row_factory = sqlite3.Row
        try:
            rows = list(connection.execute(
                "SELECT engine,usage_schema,usage_model,raw_provider_json,"
                "usage_json FROM runs WHERE run_id LIKE 'e2-extra-run-%'"))
        finally:
            connection.close()
        self.assertEqual({row["engine"] for row in rows}, set(engines))
        for row in rows:
            self.assertEqual(row["usage_schema"], "agentos.run.usage.v2")
            self.assertEqual(row["usage_model"], f"{row['engine']}-model")
            self.assertIn("tokens", json.loads(row["raw_provider_json"]))
            self.assertEqual(json.loads(row["usage_json"])["schema"],
                             "agentos.run.usage.v2")

    def test_prepared_continuations_select_one_latest_logical_run(self):
        prepared = self._append_run(
            "prepared", "2026-08-21T08:00:00Z",
            run_payload={"engine": "codex", "prepared_candidate": {"id": "p"}},
            usage_payload={"engine": "codex", "tokens": 100, "cost_usd": 1},
        )
        first = self._append_run(
            "continuation-1", "2026-08-21T09:00:00Z",
            run_payload={"engine": "codex", "continuation_of": prepared},
            usage_payload={"engine": "codex", "tokens": 200, "cost_usd": 2},
        )
        self._append_run(
            "continuation-2", "2026-08-21T10:00:00Z",
            run_payload={"engine": "codex", "continuation_of": first},
            usage_payload={"engine": "codex", "tokens": 300, "cost_usd": 3},
        )
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        connection = sqlite3.connect(output)
        try:
            rows = list(connection.execute(
                "SELECT run_id,logical_run_id,logical_run_selected,usage_json "
                "FROM runs WHERE logical_run_id=? ORDER BY created_at",
                (prepared,)))
        finally:
            connection.close()
        self.assertEqual([row[2] for row in rows], [0, 0, 1])
        self.assertTrue(all(row[1] == prepared for row in rows))
        self.assertEqual(json.loads(rows[-1][3])["continuation"]["status"]["value"],
                         "continuation")
        report = self.tool.factory_report(
            output, days=7, now=datetime(2026, 8, 24, tzinfo=timezone.utc))
        codex = next(row for row in report["engines"]
                     if row["engine"] == "codex")
        self.assertEqual(codex["runs"], 1)
        self.assertEqual(codex["observed_cost_usd"], 3.0)

    def test_reviewed_binding_distinguishes_binary_and_zero_diff(self):
        for name, binary, lines in (("binary", True, None), ("zero", False, 0)):
            head = f"head-{name}"
            digest = f"sha256:manifest-{name}"
            self._append_run(
                name, "2026-08-22T10:00:00Z",
                run_payload={"engine": "codex"},
                usage_payload={"engine": "codex", "tokens": 4, "cost_usd": 0.1},
                manifest_payload={
                    "head_commit": head, "manifest_digest": digest,
                    "manifest": {"entries": [{"binary": binary}]},
                    "candidate_stats": {"diff_lines": lines},
                },
                review_payload={
                    "approve": True, "head_commit": head,
                    "manifest_digest": digest, "reviewer_engine": "codex",
                },
            )
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        connection = sqlite3.connect(output)
        try:
            rows = list(connection.execute(
                "SELECT reviewed_candidate_status,final_diff_lines,"
                "reviewed_manifest_digest,reviewed_head_commit,usage_json "
                "FROM runs WHERE run_id IN (?,?) ORDER BY run_id",
                ("e2-extra-run-binary", "e2-extra-run-zero")))
        finally:
            connection.close()
        self.assertEqual([row[0] for row in rows], ["binary", "zero_diff"])
        self.assertEqual([row[1] for row in rows], [None, None])
        reasons = [json.loads(row[4])["reviewed_candidate"]["line_delta"]
                   ["reason"]["type"] for row in rows]
        self.assertEqual(reasons, ["binary_candidate", "zero_diff_candidate"])
        self.assertEqual(rows[0][2:4], ("sha256:manifest-binary", "head-binary"))

    def test_low_coverage_refuses_cost_and_per_diff_comparisons(self):
        for index in range(3):
            self._append_run(
                f"unpriced-{index}", f"2026-08-22T1{index}:00:00Z",
                run_payload={"engine": "hermes"}, usage_payload=None,
            )
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        report = self.tool.factory_report(
            output, days=7, now=datetime(2026, 8, 24, tzinfo=timezone.utc))
        coverage = report["run_usage"]["coverage"]["cost_usd"]
        self.assertEqual(coverage, {
            "numerator": 2, "denominator": 5, "coverage": 0.4,
        })
        comparisons = report["run_usage"]["comparisons"]
        self.assertTrue(all(value["status"] == "insufficient_coverage"
                            and value["value"] is None
                            for value in comparisons.values()))
        hermes = next(row for row in report["engines"]
                      if row["engine"] == "hermes")
        self.assertEqual(hermes["cost_comparison"]["status"],
                         "insufficient_coverage")

    def test_report_computes_flow_attention_autonomy_and_cost(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        report = self.tool.factory_report(
            output, days=7,
            now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        self.assertEqual(report["dora"]["deployments"], 2)
        self.assertEqual(report["dora"]["merged_missions"], 2)
        self.assertEqual(report["funnel"]["stages"][-1],
                         {"stage": "merged", "missions": 2})
        self.assertEqual(report["attention"]["decisions_raised"], 4)
        self.assertEqual(report["attention"]["answered_wait_seconds"], 240.0)
        self.assertEqual(
            report["attention"]["observed_response_wait_seconds"], 240.0)
        self.assertEqual(report["attention"]["over_one_hour_answers"], 0)
        self.assertIsNone(report["attention"]["owner_labor_hours"])
        self.assertIn("not_recorded",
                      report["attention"]["owner_labor_reason"])
        self.assertIsNone(report["attention"]["pipeline_stall_hours"])
        self.assertEqual(report["attention"]["wait_pareto"][0], {
            "kind": "approval", "observed_response_wait_hours": 0.033,
            "share_of_observed_wait": 0.5,
        })
        self.assertEqual(
            report["attention"]["by_kind"]["approval"][
                "merged_outcome_rate"], 1.0)
        self.assertEqual(report["autonomy"]["index"], 0.5)
        self.assertEqual(report["autonomy"]["post_approval_interventions"], 1)
        self.assertEqual(report["autonomy"]["intervention_breakdown"], {
            "owner_answers": 1,
            "recovery_commands": 0,
            "owner_answers_by_kind": {"pipeline_recovery": 1},
            "recovery_commands_by_trigger": {},
            "excluded_system_answers": 0,
            "excluded_system_answers_by_kind": {},
            "recovery_command_actor_limit": (
                "workflow transitions record actor=agentos at the service "
                "boundary, so command origin is not attributable"),
        })
        comparison = report["comparison"]
        self.assertEqual(comparison["basis"], "preceding_equal_window")
        self.assertTrue(comparison["window"]["end_exclusive"])
        self.assertEqual(comparison["metrics"]["merged_missions"], {
            "current": 2, "previous": 1, "absolute_change": 1,
            "relative_change": 1.0,
        })
        self.assertEqual(comparison["metrics"]["autonomy_index"], {
            "current": 0.5, "previous": 1.0, "absolute_change": -0.5,
            "relative_change": -0.5,
        })
        self.assertEqual(
            comparison["stage_median_seconds"]["engine_compute"], {
                "current": 600.0, "previous": 600.0,
                "absolute_change": 0.0, "relative_change": 0.0,
            })
        self.assertEqual(comparison["metrics"]["answered_wait_seconds"], {
            "current": 240.0, "previous": 60.0,
            "absolute_change": 180.0, "relative_change": 3.0,
        })
        self.assertEqual(comparison["metrics"]["over_one_hour_answers"], {
            "current": 0, "previous": 0,
            "absolute_change": 0, "relative_change": None,
        })
        self.assertEqual(report["engines"][0]["cost_basis"], "reported")
        self.assertEqual(report["engines"][0]["cost_per_merged_usd"], 2.0)
        self.assertEqual(report["survival"]["mature_30d_merged_missions"], 1)
        self.assertEqual(report["survival"]["by_engine"][0]["engine"],
                         "codex")
        self.assertEqual(
            report["survival"]["by_engine"][0]["survival_rate"], 1.0)
        self.assertEqual(
            report["survival"]["by_engine"][0][
                "cost_per_surviving_mission_usd"], 1.25)
        calibration = report["reviewer_calibration"]
        self.assertEqual(calibration["maturity_days"], 30)
        self.assertEqual(calibration["rows"][0]["reviewer"], "codex")
        self.assertEqual(
            calibration["rows"][0]["approved_durability_proxy_rate"], 1.0)
        self.assertEqual(
            calibration["rows"][0]["same_head_false_block_proxy_rate"], 1.0)
        self.assertEqual(
            report["time"]["stage_durations"]["queue_admission"]["samples"], 2)
        prompt_cohorts = report["prompt_cohorts"]
        self.assertEqual(prompt_cohorts["causal_status"],
                         "observational_not_randomized")
        self.assertEqual(prompt_cohorts["coverage"], {
            "eligible_missions": 2,
            "attributed_missions": 2,
            "unattributed_missions": 0,
            "attribution_rate": 1.0,
        })
        self.assertEqual(
            [row["version"] for row in prompt_cohorts["rows"]], [7, 8])
        self.assertTrue(all(
            row["terminal_success_rate"] == 1.0
            for row in prompt_cohorts["rows"]))
        self.assertEqual(report["operations"]["merge_count"], 2)
        self.assertEqual(
            report["operations"]["merge_source"],
            "distinct_missions_with_merge_receipts")
        self.assertIsNone(
            report["operations"]["concurrency"]["utilization_vs_capacity"])
        self.assertEqual(
            report["reasoning_efficiency"]["coverage"]["usage_record_count"],
            2)
        self.assertEqual(
            report["reasoning_efficiency"]["coverage"]
            ["final_diff_line_record_count"], 2)
        self.assertEqual(report["declared_exposure"]["mission_count"], 2)
        self.assertEqual(report["artifact_lineage"]["idea_root_count"], 3)
        self.assertEqual(
            report["gate_interventions"]["interpretation"],
            "observed interventions, not defect counts or return on investment")
        self.assertEqual(
            report["knowledge"]["selection_efficacy"]["coverage"], {
                "eligible": 2,
                "instrumented": 0,
                "unattributed": 2,
                "instrumented_rate": 0.0,
                "unsettled_excluded": 0,
            })
        self.assertEqual(report["ship_log"]["rows"], [])
        self.assertFalse(report["approval_risk"]["individual_predictions"])
        self.assertFalse(report["approval_risk"]["may_gate"])
        self.assertTrue(report["stage_eta"]["advisory_only"])
        self.assertTrue(report["engine_signal_drift"]["advisory_only"])

    def test_a_root_without_postgresql_is_refused_even_with_a_sqlite_graph(self):
        (self.root / "postgres.json").unlink()
        self._source(self.root / "graph.sqlite3", epoch=2, current=True)
        output = self.root / "analytics" / "graphmart.sqlite3"
        with self.assertRaisesRegex(self.tool.GraphMartError,
                                    "no PostgreSQL graph selected"):
            self.tool.build_mart(self.root, output)
        self.assertFalse(output.exists())

    def test_archive_digest_mismatch_fails_closed(self):
        archive_db = self.archive / "epoch-001-graph.sqlite3"
        with archive_db.open("ab") as handle:
            handle.write(b"tampered")
        with self.assertRaisesRegex(self.tool.GraphMartError,
                                    "archive digest mismatch"):
            self.tool.build_mart(
                self.root, self.root / "analytics" / "graphmart.sqlite3")

    def test_report_files_are_owner_only(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        report = self.tool.factory_report(
            output, now=datetime(2026, 8, 24, tzinfo=timezone.utc))
        json_path = self.root / "analytics" / "report.json"
        markdown_path = self.root / "analytics" / "report.md"
        self.tool.write_report(report, json_path=json_path,
                               markdown_path=markdown_path)
        self.assertEqual(stat.S_IMODE(json_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(markdown_path.stat().st_mode), 0o600)
        self.assertIn("# State of the Factory",
                      markdown_path.read_text(encoding="utf-8"))
        self.assertIn("## Compared with the preceding 7 days",
                      markdown_path.read_text(encoding="utf-8"))
        self.assertIn("## Planning memory efficacy",
                      markdown_path.read_text(encoding="utf-8"))
        self.assertIn("Observed Decision response wait:",
                      markdown_path.read_text(encoding="utf-8"))
        self.assertIn("### Survival-adjusted engine cost",
                      markdown_path.read_text(encoding="utf-8"))
        self.assertIn("## Mature reviewer calibration proxies",
                      markdown_path.read_text(encoding="utf-8"))
        self.assertIn("## Executor prompt cohorts",
                      markdown_path.read_text(encoding="utf-8"))

    def test_existing_mart_reports_supplied_context_without_a_second_store(self):
        from agentos.context_assembly import reference
        from agentos.service import EXECUTOR_PROMPT_TEMPLATE
        prompt_ref = reference(EXECUTOR_PROMPT_TEMPLATE, "required context")
        with sqlite3.connect(self.live) as conn:
            node_id, payload = conn.execute(
                "SELECT id,payload FROM nodes WHERE type='Run' AND id='e2-run-a'").fetchone()
            payload = {**json.loads(payload), "prompt_ref": prompt_ref}
            conn.execute("UPDATE nodes SET payload=? WHERE id=?", (json.dumps(payload), node_id))
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        report = self.tool.factory_report(output, now=datetime(2026, 8, 24, tzinfo=timezone.utc))
        accounting = report["context_accounting"]
        self.assertEqual(accounting["coverage"]["measured_prompts"], 1)
        self.assertGreater(accounting["coverage"]["unknown_prompts"], 0)
        self.assertEqual(sum(row["bytes"] for row in accounting["included_bytes"]), len("required context"))
        self.assertIn("## Supplied context", self.tool.render_markdown(report))
        self.assertTrue(any(row["context_mode"] == "observe" for row in report["prompt_cohorts"]["rows"]))

    def test_graph_film_is_epoch_aware_bounded_and_self_contained(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        before = hashlib.sha256(output.read_bytes()).hexdigest()

        film = self.tool.build_graph_film(
            output, days=90,
            now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        self.assertEqual(film["schema"], self.tool.FILM_SCHEMA)
        self.assertEqual(film["duration_seconds"], 60)
        self.assertEqual([row["epoch"] for row in film["chapters"]], [1, 2])
        self.assertEqual([row["label"] for row in film["chapters"]],
                         ["Epoch 1", "Epoch 2"])
        self.assertEqual(film["privacy"]["public_sharing"],
                         "blocked_until_explicit_redaction")
        ids = {node["id"] for node in film["nodes"]}
        self.assertTrue(all(node_id.startswith(("e1:", "e2:"))
                            for node_id in ids))
        self.assertTrue(all(edge["source"] in ids and edge["target"] in ids
                            for edge in film["edges"]))
        self.assertEqual(
            [node["created_at"] for node in film["nodes"]],
            sorted(node["created_at"] for node in film["nodes"]),
        )
        self.assertEqual(before, hashlib.sha256(output.read_bytes()).hexdigest())

        html = self.tool.render_graph_film_html(film)
        self.assertIn("Where work landed", html)
        self.assertIn("Agent OS · 90-day graph", html)
        self.assertIn("Exact artifact list", html)
        self.assertIn('aria-label="Epoch chapters"', html)
        self.assertIn("prefers-reduced-motion: reduce", html)
        self.assertIn("film.duration_seconds", html)
        self.assertIn("background / hour", html)
        self.assertIn('backgroundTotal.toLocaleString()+" events shown"', html)
        self.assertIn('backgroundTotal.toLocaleString()+" events collapsed"', html)
        self.assertNotIn("<script src=", html)

        merge_nodes = [node for node in film["nodes"]
                       if node.get("signal_kind") == "merge"]
        self.assertTrue(merge_nodes)
        self.assertTrue(all(node["signal_class"] == "outcome"
                            for node in merge_nodes))
        self.assertEqual(film["default_view"], "outcomes")
        self.assertTrue(all(
            set(item["merges_after"]) == {"1", "3", "6"}
            for item in film["annotations"]))

    def test_graph_film_truncation_and_html_escaping_are_honest(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        film = self.tool.build_graph_film(
            output, days=90, max_nodes=3,
            now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        self.assertEqual(film["coverage"]["shown_nodes"], 3)
        self.assertGreater(film["coverage"]["total_nodes"], 3)
        self.assertTrue(film["coverage"]["truncated"])
        self.assertGreater(film["window"]["start"],
                           film["window"]["requested_start"])
        ids = {node["id"] for node in film["nodes"]}
        self.assertTrue(all(edge["source"] in ids and edge["target"] in ids
                            for edge in film["edges"]))

        film["nodes"][0]["summary"] = "</script><script>bad()</script>"
        html = self.tool.render_graph_film_html(film)
        self.assertNotIn("</script><script>bad()", html)
        self.assertIn("&lt;/script&gt;&lt;script&gt;bad()&lt;/script&gt;", html)
        self.assertIn("Epoch 2 · continued", html)

    def test_graph_film_never_extends_past_mart_snapshot(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        connection = sqlite3.connect(output)
        try:
            connection.execute(
                "UPDATE mart_metadata SET value=? WHERE key='generated_at'",
                ("2026-08-21T12:00:00Z",))
            connection.commit()
        finally:
            connection.close()

        film = self.tool.build_graph_film(
            output, days=7,
            now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        self.assertEqual(film["window"]["end"], "2026-08-21T12:00:00Z")
        self.assertEqual(film["window"]["requested_end"],
                         "2026-08-24T00:00:00Z")
        self.assertEqual(film["mart_generated_at"],
                         "2026-08-21T12:00:00Z")
        html = self.tool.render_graph_film_html(film)
        self.assertIn("Data snapshot 2026-08-21T12:00:00Z", html)

    def test_public_graph_film_contains_only_hourly_aggregate_facts(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        self.tool.build_mart(self.root, output)
        private = self.tool.build_graph_film(
            output, days=90,
            now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        public = self.tool.build_public_graph_film(private)

        self.assertFalse(public["privacy"]["owner_only"])
        self.assertEqual(public["privacy"]["public_sharing"],
                         "public_redacted_aggregate")
        self.assertEqual(public["privacy"]["bucket_minutes"], 60)
        self.assertGreater(public["coverage"]["represented_nodes"],
                           public["coverage"]["shown_nodes"])
        self.assertTrue(all(node["id"].startswith("aggregate-")
                            for node in public["nodes"]))
        self.assertTrue(all(node["created_at"].endswith(":00:00Z")
                            for node in public["nodes"]))
        self.assertTrue(all("count" in node for node in public["nodes"]))
        self.assertTrue(all("count" in edge for edge in public["edges"]))

        serialized = json.dumps(public, sort_keys=True)
        for private_fact in (
            "ship a", "ship b", "owner/repo", "/repo", "old-head",
            "e2-mission-a", "e1: e1-mission",
        ):
            self.assertNotIn(private_fact, serialized)
        private_ids = {node["id"] for node in private["nodes"]}
        self.assertTrue(private_ids)
        self.assertTrue(all(node_id not in serialized
                            for node_id in private_ids))

        html = self.tool.render_graph_film_html(public)
        self.assertIn("public · anonymized 60-minute aggregates", html)
        self.assertIn("Aggregate evidence list", html)
        self.assertIn("Relationship bundles", html)
        self.assertIn("Outcome-aware bursts", html)
        self.assertIn("copy view", html)
        self.assertNotIn("ship a", html)
        self.assertNotIn("owner/repo", html)

    def test_refresh_is_overlap_safe_and_writes_daily_private_outputs(self):
        output = self.root / "analytics" / "graphmart.sqlite3"
        with self.tool._refresh_lock(self.root):
            with self.assertRaisesRegex(
                    self.tool.GraphMartError, "refresh already running"):
                self.tool.refresh_report(
                    self.root, output, days=7,
                    now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        result = self.tool.refresh_report(
            self.root, output, days=7,
            now=datetime(2026, 8, 24, tzinfo=timezone.utc))

        self.assertEqual(result["schema"], self.tool.REPORT_SCHEMA)
        self.assertEqual(Path(result["json"]).name, "factory-2026-08-24.json")
        self.assertEqual(Path(result["markdown"]).name,
                         "factory-2026-08-24.md")
        self.assertEqual(Path(result["film"]).name,
                         "factory-2026-08-24-graph.html")
        self.assertEqual(stat.S_IMODE(Path(result["json"]).stat().st_mode),
                         0o600)
        self.assertEqual(stat.S_IMODE(Path(result["film"]).stat().st_mode),
                         0o600)

    def test_daily_launch_agent_runs_refresh_from_deployed_checkout(self):
        installer = load_installer()
        checkout = Path(self.tmp.name) / "deployed"
        tools = checkout / "tools"
        tools.mkdir(parents=True)
        (tools / "graphmart.py").touch()
        python = Path("/usr/bin/python3")

        agent = installer.launch_agent(
            checkout, python, self.root, interval=123,
            env={"PATH": "/test/bin"})

        self.assertEqual(agent["Label"], installer.LABEL)
        self.assertEqual(agent["StartInterval"], 123)
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual(agent["Umask"], 0o077)
        self.assertEqual(agent["ProcessType"], "Background")
        self.assertEqual(agent["ProgramArguments"], [
            str(python), "-B", str(tools / "graphmart.py"), "refresh",
            "--state-root", str(self.root),
        ])
        self.assertEqual(agent["EnvironmentVariables"], {
            "PATH": "/test/bin", "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.assertEqual(Path(agent["StandardOutPath"]).name,
                         "factory-report.log")

    def test_attention_ledger_ranks_wait_without_inventing_owner_labor(self):
        mission_key = (2, "mission")
        value = self.tool._attention_summary([
            {
                "epoch": 2, "mission_id": "mission",
                "decision_kind": "pipeline_recovery", "answer_id": "answer",
                "answer_delay_seconds": 7201.0,
                "created_at": "2026-08-24T10:00:00Z",
            },
            {
                "epoch": 2, "mission_id": None,
                "decision_kind": "approval", "answer_id": None,
                "answer_delay_seconds": None,
                "created_at": "2026-08-24T11:30:00Z",
            },
            {
                "epoch": 2, "mission_id": None,
                "decision_kind": "queue_groom_retirement",
                "answer_id": "routine-answer",
                "answer_delay_seconds": 14400.0,
                "created_at": "2026-08-24T08:00:00Z",
            },
        ], reference_end=datetime(2026, 8, 24, 12, tzinfo=timezone.utc),
            mission_by_key={mission_key: {"final_state": "MERGED"}},
            merge_by_mission={mission_key: {"created_at": "ignored"}})

        self.assertEqual(value["over_one_hour_answers"], 1)
        self.assertEqual(value["observed_response_wait_seconds"], 9001.0)
        self.assertEqual(value["wait_pareto"][0]["kind"],
                         "pipeline_recovery")
        self.assertEqual(
            value["by_kind"]["pipeline_recovery"]["merged_outcome_rate"],
            1.0)
        self.assertEqual(value["by_kind"]["approval"]["unlinked_decisions"],
                         1)
        self.assertNotIn("queue_groom_retirement", value["by_kind"])
        self.assertEqual(value["routine_excluded"], {
            "decision_kinds": ["queue_groom_retirement"],
            "decisions_raised": 1,
            "decisions_answered": 1,
            "answered_wait_seconds": 14400.0,
            "over_one_hour_answers": 1,
            "reason": (
                "routine queue housekeeping is not operational attention "
                "and does not block a Mission pipeline"),
        })
        self.assertIsNone(value["owner_labor_hours"])
        self.assertIsNone(value["pipeline_stall_hours"])

    def test_comparison_keeps_unknown_and_zero_baselines_honest(self):
        self.assertEqual(self.tool._comparison(None, 4), {
            "current": None, "previous": 4, "absolute_change": None,
            "relative_change": None,
        })
        self.assertEqual(self.tool._comparison(3, 0), {
            "current": 3, "previous": 0, "absolute_change": 3,
            "relative_change": None,
        })

    def test_autonomy_excludes_system_answers_and_names_unattributed_commands(self):
        merges = [
            {"epoch": 2, "mission_id": "touched",
             "created_at": "2026-08-24T02:00:00Z"},
            {"epoch": 2, "mission_id": "untouched",
             "created_at": "2026-08-24T02:00:00Z"},
        ]
        decisions = []
        for mission_id in ("touched", "untouched"):
            decisions.append({
                "epoch": 2, "mission_id": mission_id,
                "decision_kind": "approval", "choice": "approve",
                "answer_id": f"approval-{mission_id}",
                "answered_at": "2026-08-24T00:00:00Z",
                "answer_payload_json": json.dumps({"approver": "owner"}),
            })
        decisions.extend([
            {
                "epoch": 2, "mission_id": "touched",
                "decision_kind": "ceiling_amendment", "choice": "approve",
                "answer_id": "owner-answer",
                "answered_at": "2026-08-24T00:30:00Z",
                "answer_payload_json": json.dumps({"approver": "owner"}),
            },
            {
                "epoch": 2, "mission_id": "untouched",
                "decision_kind": "auto_merge_blocked", "choice": "acknowledge",
                "answer_id": "system-answer",
                "answered_at": "2026-08-24T00:30:00Z",
                "answer_payload_json": json.dumps({"approver": "agentos-policy"}),
            },
        ])
        events = [{
            "epoch": 2, "mission_id": "touched", "trigger": "retry_pipeline",
            "created_at": "2026-08-24T01:00:00Z",
        }]

        summary = self.tool._autonomy_summary(merges, decisions, events)

        self.assertEqual(summary["index"], 0.5)
        self.assertEqual(summary["post_approval_interventions"], 2)
        self.assertEqual(summary["intervention_breakdown"]["owner_answers"], 1)
        self.assertEqual(summary["intervention_breakdown"]["recovery_commands"], 1)
        self.assertEqual(
            summary["intervention_breakdown"]["excluded_system_answers"], 1)

    def test_prompt_cohorts_use_first_run_and_score_only_terminal_missions(self):
        def run(run_id, mission_id, at, version=None):
            payload = {"engine": "codex"}
            if version is not None:
                payload["prompt_ref"] = {
                    "template": {
                        "id": "executor.mission", "version": version,
                        "digest": f"sha256:template-{version}",
                    },
                    "prompt_digest": f"sha256:prompt-{run_id}",
                    "prompt_chars": 100,
                }
            return {
                "epoch": 2, "run_id": run_id, "mission_id": mission_id,
                "created_at": at, "engine": "codex",
                "payload_json": json.dumps(payload),
            }

        missions = [
            {"epoch": 2, "mission_id": "merged", "final_state": "MERGED"},
            {"epoch": 2, "mission_id": "active", "final_state": "RUNNING"},
            {"epoch": 2, "mission_id": "stuck", "final_state": "FAILED"},
            {"epoch": 2, "mission_id": "missing", "final_state": "FAILED"},
        ]
        runs = [
            run("r1", "merged", "2026-08-20T00:00:00Z", 7),
            run("r2", "merged", "2026-08-20T01:00:00Z", 7),
            run("r3", "active", "2026-08-20T02:00:00Z", 8),
            run("r3b", "stuck", "2026-08-20T02:30:00Z", 8),
            run("r4", "missing", "2026-08-20T03:00:00Z"),
            # A later stamped Run cannot repair missing first-Run provenance.
            run("r5", "missing", "2026-08-20T04:00:00Z", 8),
        ]

        summary = self.tool._prompt_cohort_summary(
            runs, missions,
            start=datetime(2026, 8, 19, tzinfo=timezone.utc),
            end=datetime(2026, 8, 21, tzinfo=timezone.utc),
        )

        self.assertEqual(summary["coverage"], {
            "eligible_missions": 4,
            "attributed_missions": 3,
            "unattributed_missions": 1,
            "attribution_rate": 0.75,
        })
        version_7, version_8 = summary["rows"]
        self.assertEqual(version_7["terminal_missions"], 1)
        self.assertEqual(version_7["terminal_success_rate"], 1.0)
        self.assertEqual(version_7["terminal_missions_with_later_runs"], 1)
        self.assertEqual(version_7["later_runs_per_terminal_mission"], 1.0)
        self.assertEqual(version_8["unsettled_missions"], 2)
        self.assertEqual(version_8["stuck_missions"], 1)
        self.assertEqual(version_8["terminal_missions"], 0)
        self.assertIsNone(version_8["terminal_success_rate"])
        self.assertIsNone(version_8["corrective_run_proxy_rate"])


if __name__ == "__main__":
    unittest.main()
