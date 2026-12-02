"""Before/after R5 review-metric comparison over dated, disposable history.

Fixtures are SQLite graphs in temporary directories with created_at stamped
through agentos.graph.utc_now. The native snapshot seam is stubbed; nothing
here needs PostgreSQL or psycopg.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
import review_capacity_report as report  # noqa: E402

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(ROOT / "tests"))
from factories import NativeGraphCase  # noqa: E402
from native_case import refuse_sqlite_graph  # noqa: E402

from agentos.storage import write_budget  # noqa: E402
from agentos.storage.database import StorageError  # noqa: E402
from agentos.storage.report_snapshot import export_snapshot  # noqa: E402

T0 = 1_800_000_000
DAY = 86400
CREATOR = {"creator": "fixture"}
METRIC_FIELDS = ("population", "population_definition", "numerator", "denominator",
                 "excluded_count", "unknown_count", "coverage", "unit", "rate", "window")


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


BEFORE = (iso(T0), iso(T0 + 10 * DAY))
AFTER = (iso(T0 + 20 * DAY), iso(T0 + 30 * DAY))
WINDOW_ARGS = ["--before-start", BEFORE[0], "--before-end", BEFORE[1],
               "--after-start", AFTER[0], "--after-end", AFTER[1]]


def assessed(**values):
    return {name: {"value": value, "evidence": f"fixture/{name}"} for name, value in values.items()}


def digest_tree(directory):
    """Each file's digest; SQLite's empty read-side WAL sidecars hold no data."""
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(directory).iterdir())
            if path.is_file() and not (path.name.endswith(("-wal", "-shm")) and is_sidecar(path))}


def is_sidecar(path):
    wal = path.with_name(path.name[:-4] + "-wal")
    return not wal.exists() or wal.stat().st_size == 0


# Report snapshot exports ask the process write budget first. A shard's
# other tests can leave this process over that budget, so fixtures run the
# real admission decision on their own finite budget, meter and clock.
FIXTURE_WRITE_BUDGET = 64 * 1024 * 1024
REAL_ADMIT = write_budget.admit


@contextmanager
def ambient_write_pressure(budget=FIXTURE_WRITE_BUDGET):
    """Process write samples already over budget; yields the real refusal."""
    with mock.patch.object(write_budget, "_samples", deque()):
        now = time.monotonic()
        REAL_ADMIT(now=now - 2.0, read=lambda: 0, budget=budget)
        yield REAL_ADMIT(now=now - 1.0, read=lambda: 4 * budget, budget=budget)


@contextmanager
def isolated_snapshot_admission(budget=FIXTURE_WRITE_BUDGET):
    """The real snapshot admission over a fixture meter, clock and history."""
    meter = SimpleNamespace(written=0, now=0.0, decisions=[])

    def admit():
        meter.now += 1.0
        decision = REAL_ADMIT(now=meter.now, read=lambda: meter.written, budget=budget)
        meter.decisions.append(decision)
        return decision

    with mock.patch.object(write_budget, "_samples", deque()), \
            mock.patch.object(write_budget, "admit", admit):
        yield meter


class HistoryCase(NativeGraphCase):
    """A dated native history; seal() exports its read-only report snapshot
    to graph.sqlite3 under a disposable state root."""

    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        self.ambient_refusal = self.enterContext(ambient_write_pressure())
        self.admission = self.enterContext(isolated_snapshot_admission())
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self.path = self.state_root / "graph.sqlite3"
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)

    @contextmanager
    def at(self, epoch):
        stamp = epoch if isinstance(epoch, str) else iso(epoch)
        with mock.patch("agentos.storage.graph.utc_now", return_value=stamp):
            yield

    def mission(self, goal="fixture"):
        with self.at(T0 - 200 * DAY):
            return self.graph.put_node("Mission", {"goal": goal}, CREATOR)

    def card(self, created, *, kind="review_question", options=("yes", "no"), mission=None,
             assessment=None, answered=None):
        with self.at(created):
            decision = self.graph.put_node("Decision", {
                "kind": kind, "title": kind, "options": list(options),
                "review_assessment": assessment}, CREATOR)
            if mission is not None:
                self.graph.put_edge(decision.id, mission.id, "decides")
        if answered is not None:
            self.answer(decision, answered, {"choice": options[0]})
        return decision

    def answer(self, decision, when, payload):
        with self.at(when):
            answer = self.graph.put_node("Answer", payload, CREATOR)
            self.graph.put_edge(answer.id, decision.id, "answers")
        return answer

    def effort(self, mission, minutes, when, category="review"):
        with self.at(when):
            event = self.graph.put_node("Event", {
                "kind": "owner.effort", "mission_id": mission.id, "category": category,
                "minutes": minutes, "at": iso(when)}, CREATOR)
            self.graph.put_edge(event.id, mission.id, "derived_from")
        return event

    def bounds(self):
        return report.windows(*BEFORE, *AFTER)

    def compare(self, **options):
        return json.loads(json.dumps(report.compare(self.graph, self.bounds(), **options)))

    def seal(self):
        """Export the history as a stable, WAL-free report snapshot file."""
        export_snapshot(None, self.path, graph=self.graph)
        self.assertIsNone(self.admission.decisions[-1])
        self.assertFalse(Path(str(self.path) + "-wal").exists())

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = report.main(argv)
        return code, out.getvalue(), err.getvalue()

    def comparison_history(self):
        """Every R5 metric known in both windows."""
        first, second = self.mission("first"), self.mission("second")
        self.card(T0 + DAY, mission=first, answered=T0 + 2 * DAY,
                  assessment=assessed(correct=True, critical=True, missed=True))
        self.card(T0 + 3 * DAY, kind="mission_approval", options=("approve", "reject"), mission=first,
                  answered=T0 + 4 * DAY,
                  assessment=assessed(correct=True, critical=True, missed=False, stale=False))
        self.card(T0 + 5 * DAY, kind="queue_groom_retirement", mission=first,
                  assessment=assessed(correct=True, critical=False))
        self.effort(first, 8, T0 + 2 * DAY)
        self.effort(first, 4, T0 + 4 * DAY, "approval")
        self.effort(first, 90, T0 + 4 * DAY, "planning")
        self.card(T0 + 21 * DAY, mission=second, answered=T0 + 22 * DAY,
                  assessment=assessed(correct=True, critical=True, missed=False))
        self.card(T0 + 23 * DAY, kind="mission_approval", options=("approve", "reject"), mission=second,
                  answered=T0 + 24 * DAY, assessment=assessed(correct=True, critical=False, stale=True))
        self.card(T0 + 25 * DAY, kind="deploy_gate_red", mission=second,
                  assessment=assessed(correct=True, critical=False))
        self.effort(second, 3, T0 + 21 * DAY)


class ReviewCapacityComparisonTests(HistoryCase):
    def test_both_windows_report_all_four_metrics_and_known_differences(self):
        self.comparison_history()
        result = self.compare()

        self.assertEqual(result["schema"], "agentos.review-capacity-comparison.v1")
        self.assertTrue(result["read_only"])
        self.assertEqual(result["windows"]["before"], {"start": "2027-01-15T08:00:00Z",
                                                       "end": "2027-01-25T08:00:00Z",
                                                       "bounds": "inclusive"})
        for label in ("before", "after"):
            self.assertEqual(set(result[label]), set(report.METRICS))
            for name, metric in result[label].items():
                for field in METRIC_FIELDS:
                    self.assertIn(field, metric, f"{label}.{name}.{field}")

        def summary(metric):
            return (metric["population"], metric["numerator"], metric["denominator"],
                    metric["excluded_count"], metric["unknown_count"], metric["coverage"], metric["rate"])

        before, after = result["before"], result["after"]
        self.assertEqual(summary(before["correct_decision_active_minutes"]), (1, 12, 1, 0, 0, 1, 12))
        self.assertEqual(summary(after["correct_decision_active_minutes"]), (1, 3, 1, 0, 0, 1, 3))
        self.assertEqual(before["correct_decision_active_minutes"]["unit"],
                         "recorded_active_minutes_per_correct_mission")
        self.assertEqual(summary(before["missed_critical_items"]), (3, 1, 2, 1, 0, 1, .5))
        self.assertEqual(summary(after["missed_critical_items"]), (3, 0, 1, 2, 0, 1, 0))
        self.assertEqual(summary(before["stale_approvals"]), (1, 0, 1, 0, 0, 1, 0))
        self.assertEqual(summary(after["stale_approvals"]), (1, 1, 1, 0, 0, 1, 1))
        # Historical backlog: the FYI card stays open; the BLOCKED card opens later.
        self.assertEqual(summary(before["review_backlog"]), (1, 0, 1, 0, 0, 1, 0))
        self.assertEqual(summary(after["review_backlog"]), (2, 1, 2, 0, 0, 1, .5))
        self.assertEqual(before["review_backlog"]["window"]["kind"], "reconstructed_snapshot")
        self.assertEqual(after["missed_critical_items"]["window"]["start"], "2027-02-04T08:00:00Z")

        differences = result["differences"]
        self.assertEqual(differences["correct_decision_active_minutes"],
                         {"unit": "recorded_active_minutes_per_correct_mission", "status": "known",
                          "reasons": [], "rate": -9})
        self.assertEqual(differences["missed_critical_items"]["rate"], -.5)
        self.assertEqual(differences["stale_approvals"]["rate"], 1)
        self.assertEqual(differences["review_backlog"],
                         {"unit": "fraction", "status": "known", "reasons": [], "rate": .5, "numerator": 1})
        self.assertTrue(any("not evidence of cause" in item for item in result["limitations"]))

    def test_window_boundaries_and_later_events(self):
        mission = self.mission()
        start = self.card(T0, mission=mission, answered=T0 + 15 * DAY,
                          assessment=assessed(correct=True, critical=True, missed=True))
        end = self.card(T0 + 10 * DAY, mission=mission, answered=T0 + 10 * DAY,
                        assessment=assessed(correct=True, critical=True, missed=False))
        early = self.card(T0 - 1, mission=mission,
                          assessment=assessed(correct=True, critical=True, missed=True))
        between = self.card(T0 + 10 * DAY + 1, mission=mission,
                            assessment=assessed(correct=True, critical=True, missed=True))
        self.card(T0 + 30 * DAY + 1, mission=mission,
                  assessment=assessed(correct=True, critical=True, missed=True))
        withdrawn = self.card(T0 + 2 * DAY, kind="mission_approval", options=("approve",), mission=mission,
                              assessment=assessed(correct=True, critical=False))
        self.answer(withdrawn, T0 + 11 * DAY, {"choice": "withdrawn", "approver": "agentos",
                                               "reason": "authority_replaced"})
        self.effort(mission, 6, T0 + DAY)
        self.effort(mission, 50, T0 + 10 * DAY + 1)
        result = self.compare()
        before, after = result["before"], result["after"]

        missed = before["missed_critical_items"]
        self.assertEqual((missed["population"], missed["numerator"], missed["denominator"],
                          missed["excluded_count"]), (3, 1, 2, 1))
        self.assertEqual(after["missed_critical_items"]["population"], 0)
        self.assertIsNone(after["missed_critical_items"]["rate"])
        self.assertEqual(result["differences"]["missed_critical_items"]["reasons"], ["after_unknown"])
        effort = before["correct_decision_active_minutes"]
        self.assertEqual((effort["numerator"], effort["denominator"], effort["rate"]), (6, 1, 6))
        # The withdrawal is dated after the before window, so it proves nothing there.
        stale = before["stale_approvals"]
        self.assertEqual((stale["population"], stale["unknown_count"], stale["rate"]), (1, 1, None))
        later = report.measure(self.graph, [withdrawn], T0, T0 + 12 * DAY)
        self.assertEqual((later["stale_approvals"]["numerator"], later["stale_approvals"]["rate"]), (1, 1))

        cards = [start, end, early, between, withdrawn]
        self.assertEqual({row["decision_id"] for row in report.backlog_rows(self.graph, cards, T0 + 10 * DAY)},
                         {start.id, early.id, withdrawn.id})
        self.assertEqual({row["decision_id"] for row in report.backlog_rows(self.graph, cards, T0 + 30 * DAY)},
                         {early.id, between.id})
        self.assertEqual(before["review_backlog"]["population"], 3)
        self.assertEqual(after["review_backlog"]["population"], 2)

    def test_missing_assessments_minutes_and_dates_remain_unknown(self):
        unassessed, unrecorded = self.mission("unassessed"), self.mission("unrecorded")
        self.card(T0 + DAY, mission=unassessed, answered=T0 + 2 * DAY)
        self.effort(unassessed, 5, T0 + DAY)
        self.card(T0 + 21 * DAY, mission=unrecorded, answered=T0 + 22 * DAY,
                  assessment=assessed(correct=True, critical=True, missed=False))
        self.card("unrecorded", mission=unrecorded,
                  assessment=assessed(correct=True, critical=False))
        result = self.compare()
        before, after = result["before"], result["after"]

        for label, metric in (("before", before), ("after", after)):
            effort = metric["correct_decision_active_minutes"]
            self.assertIsNone(effort["rate"], label)
            self.assertEqual(effort["denominator"], 0, label)
            self.assertGreater(effort["unknown_count"], 0, label)
            backlog = metric["review_backlog"]
            self.assertEqual((backlog["population"], backlog["unknown_count"], backlog["rate"]), (1, 1, None))
            self.assertEqual(backlog["coverage"], 0)
        missed = before["missed_critical_items"]
        self.assertEqual((missed["population"], missed["unknown_count"], missed["coverage"], missed["rate"]),
                         (2, 2, 0, None))
        after_missed = after["missed_critical_items"]
        self.assertEqual((after_missed["numerator"], after_missed["denominator"],
                          after_missed["unknown_count"], after_missed["rate"]), (0, 1, 1, None))
        differences = result["differences"]
        self.assertEqual(differences["correct_decision_active_minutes"],
                         {"unit": "recorded_active_minutes_per_correct_mission", "status": "unknown",
                          "reasons": ["before_unknown", "after_unknown"], "rate": None})
        self.assertEqual(differences["review_backlog"]["numerator"], None)
        self.assertEqual(differences["missed_critical_items"]["status"], "unknown")

    def test_an_undated_answer_leaves_the_historical_card_unknown(self):
        card = self.card(T0 + DAY)
        self.answer(card, "unrecorded", {"choice": "yes"})
        self.assertEqual(report.backlog_rows(self.graph, [card], T0 + 10 * DAY),
                         [{"decision_id": card.id, "consequence": None}])
        self.answer(card, T0 + 5 * DAY, {"choice": "yes"})
        self.assertEqual(report.backlog_rows(self.graph, [card], T0 + 10 * DAY), [])

    def test_incomparable_measurements_have_no_difference(self):
        metric = {"unit": "fraction", "population_definition": "cards", "rate": .5, "numerator": 1}
        other = {**metric, "unit": "minutes"}
        self.assertEqual(report.difference("missed_critical_items", metric, other),
                         {"unit": "minutes", "status": "unknown", "reasons": ["unit_differs"], "rate": None})
        redefined = {**metric, "population_definition": "other cards"}
        self.assertEqual(report.difference("review_backlog", metric, redefined)["reasons"],
                         ["population_definition_differs"])

    def test_complete_bounded_pagination_and_deduplication(self):
        old = [self.card(T0 - (100 - index) * DAY) for index in range(5)]
        self.card(T0 - 50 * DAY, options=())
        calls = []
        real = report.select

        def repeating(graph, node_type, **options):
            calls.append(options)
            page = real(graph, node_type, **options)
            return page[:1] + page

        neighbors = self.graph.neighbors
        with mock.patch.object(report, "select", side_effect=repeating), \
                mock.patch.object(self.graph, "neighbors",
                                  side_effect=lambda *a, **k: neighbors(*a, **k) * 2):
            result = self.compare(page_size=2)

        scan = result["scan"]
        self.assertEqual((scan["decisions"], scan["card_raising_decisions"], scan["complete"]), (6, 5, True))
        self.assertGreater(scan["duplicates_skipped"], 0)
        self.assertEqual(scan["pages"], len(calls))
        self.assertTrue(all(call["limit"] == 2 for call in calls))
        cursors = [call["before"] for call in calls[1:]]
        self.assertEqual(cursors, sorted(cursors, reverse=True))
        self.assertEqual(len(set(cursors)), len(cursors))
        # Cards older than both windows still count in each historical backlog, once.
        for label in ("before", "after"):
            backlog = result[label]["review_backlog"]
            self.assertEqual((backlog["population"], backlog["numerator"]), (len(old), len(old)))

        with self.assertRaisesRegex(report.ScanError, "refusing a truncated report"):
            report.decision_history(self.graph, page_size=2, max_pages=2)
        decisions, scan = report.decision_history(self.graph, page_size=2, max_pages=4)
        self.assertEqual((len(decisions), scan["pages"]), (6, 4))
        for size in (0, 1001, "2"):
            with self.assertRaises(report.ScanError):
                report.decision_history(self.graph, page_size=size)

    def test_invalid_or_overlapping_windows_are_refused(self):
        for bounds in ((BEFORE[1], BEFORE[0], *AFTER),
                       (*BEFORE, AFTER[0], AFTER[0]),
                       (BEFORE[0], AFTER[0], AFTER[0], AFTER[1]),
                       (BEFORE[0], AFTER[1], *AFTER),
                       (*AFTER, *BEFORE),
                       ("2027-01-15T08:00:00", *BEFORE[1:], *AFTER),
                       ("yesterday", *BEFORE[1:], *AFTER)):
            with self.subTest(bounds=bounds), self.assertRaises(report.WindowError):
                report.windows(*bounds)
        self.assertEqual(report.windows(*BEFORE, *AFTER)["after"], (T0 + 20 * DAY, T0 + 30 * DAY))


class ReviewCapacityInputTests(HistoryCase):
    """Core history and explicit copies through the shared read-only reader."""

    def setUp(self):
        super().setUp()
        self.comparison_history()
        self.expected = self.compare()
        self.seal()
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        patcher = mock.patch("tempfile.tempdir", str(self.tmp))
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_report(self, argv, kind, path):
        before = digest_tree(path.parent)
        code, out, err = self.run_main(argv + WINDOW_ARGS)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result.pop("source"), {"kind": kind, "path": str(path)})
        self.assertEqual(result, self.expected)
        self.assertEqual(digest_tree(path.parent), before)
        self.assertEqual(list(self.tmp.iterdir()), [], "report snapshots are removed")

    def test_explicit_copy_is_read_in_place_unchanged(self):
        copy = self.root / "copy" / "graph.sqlite3"
        copy.parent.mkdir()
        copy.write_bytes(self.path.read_bytes())
        self.assert_report(["--graph", str(copy)], "explicit_copy", copy)

    def test_core_history_without_a_native_graph_is_refused_unchanged(self):
        before = digest_tree(self.path.parent)
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            for argv, env in ((["--state-root", str(self.state_root)], {}),
                              ([], {"AGENTOS_STATE_ROOT": str(self.state_root)})):
                with self.subTest(argv=argv), mock.patch.dict(os.environ, env):
                    code, out, err = self.run_main(argv + WINDOW_ARGS)
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("report_graph.native_graph_required", err)
        self.assertEqual(digest_tree(self.path.parent), before)
        self.assertEqual(list(self.tmp.iterdir()), [], "no report snapshot is made")

    def test_native_core_history_uses_the_stubbed_snapshot_seam(self):
        native = self.root / "native"
        native.mkdir()
        (native / "postgres.json").write_text("{}")
        exported = []

        def export(root, target):
            exported.append(Path(root))
            source = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
            destination = sqlite3.connect(str(target))
            source.backup(destination)
            destination.close()
            source.close()

        with mock.patch("agentos.storage.report_snapshot.export_snapshot", side_effect=export):
            code, out, err = self.run_main(["--state-root", str(native)] + WINDOW_ARGS)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result.pop("source"), {"kind": "core_history", "path": str(native / "graph.sqlite3")})
        self.assertEqual(result, self.expected)
        self.assertEqual(exported, [native])
        self.assertEqual(sorted(path.name for path in native.iterdir()), ["postgres.json"])
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_snapshot_admission_ignores_ambient_write_pressure(self):
        """Over-budget history elsewhere in the process admits the fixture's
        export; the fixture's own writes still meet the real decision."""
        self.assertIn(f"{write_budget.EXCEEDED}: 256 MB in the last minute, budget 64 MB",
                      self.ambient_refusal)
        self.assertEqual(self.admission.decisions, [None], "setUp sealed under the fixture admission")
        outer_admit, outer_samples = write_budget.admit, write_budget._samples
        history = list(outer_samples)
        admitted, refused = self.root / "admitted.sqlite3", self.root / "refused.sqlite3"
        with isolated_snapshot_admission() as admission:
            export_snapshot(None, admitted, graph=self.graph)
            admission.written = 2 * FIXTURE_WRITE_BUDGET
            with self.assertRaisesRegex(StorageError, write_budget.EXCEEDED):
                export_snapshot(None, refused, graph=self.graph)
        self.assertIsNone(admission.decisions[0])
        self.assertIn("128 MB in the last minute, budget 64 MB", admission.decisions[1])
        self.assertTrue(admitted.exists())
        self.assertFalse(refused.exists())
        self.assertIs(write_budget.admit, outer_admit)
        self.assertIs(write_budget._samples, outer_samples)
        self.assertEqual(list(outer_samples), history)

    def test_missing_and_corrupt_inputs_are_refused(self):
        empty = self.root / "empty"
        empty.mkdir()
        corrupt = self.root / "corrupt"
        corrupt.mkdir()
        (corrupt / "graph.sqlite3").write_bytes(b"not a sqlite database" * 64)
        foreign = self.root / "foreign" / "graph.sqlite3"
        foreign.parent.mkdir()
        connection = sqlite3.connect(foreign)
        connection.execute("CREATE TABLE unrelated (value TEXT)")
        connection.commit()
        connection.close()
        for argv in (["--graph", str(empty / "graph.sqlite3")], ["--state-root", str(empty)],
                     ["--graph", str(corrupt / "graph.sqlite3")], ["--state-root", str(corrupt)],
                     ["--graph", str(foreign)]):
            with self.subTest(argv=argv):
                before = {directory: digest_tree(directory) for directory in (empty, corrupt, foreign.parent)}
                code, out, err = self.run_main(argv + WINDOW_ARGS)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith("error: "), err)
                self.assertEqual({directory: digest_tree(directory) for directory in before}, before)
        self.assertEqual(sorted(path.name for path in empty.iterdir()), [])


class ReviewCapacityReportCLITests(HistoryCase):
    def run_cli(self, *argv):
        environment = {key: value for key, value in os.environ.items() if key != "AGENTOS_POSTGRES_CONFIG"}
        return subprocess.run([sys.executable, str(ROOT / "tools/review_capacity_report.py"), *argv],
                              capture_output=True, text=True, timeout=120, env=environment)

    def test_cli_on_synthetic_history(self):
        self.comparison_history()
        expected = self.compare()
        self.seal()
        before = digest_tree(self.state_root)

        completed = self.run_cli("--graph", str(self.path), "--page-size", "2", *WINDOW_ARGS)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result.pop("source"), {"kind": "explicit_copy", "path": str(self.path)})
        self.assertEqual(result.pop("scan")["pages"], 4)
        expected.pop("scan")
        self.assertEqual(result, expected)
        self.assertEqual(result["differences"]["correct_decision_active_minutes"]["rate"], -9)
        self.assertEqual(digest_tree(self.state_root), before)

    def test_cli_refuses_invalid_and_overlapping_windows(self):
        self.seal()
        overlapping = ["--before-start", BEFORE[0], "--before-end", AFTER[0],
                       "--after-start", AFTER[0], "--after-end", AFTER[1]]
        reversed_window = ["--before-start", BEFORE[1], "--before-end", BEFORE[0],
                           "--after-start", AFTER[0], "--after-end", AFTER[1]]
        for argv in (overlapping, reversed_window, WINDOW_ARGS[:6]):
            with self.subTest(argv=argv):
                completed = self.run_cli("--graph", str(self.path), *argv)
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, "")
                self.assertIn("error", completed.stderr)
        completed = self.run_cli("--graph", str(self.path), "--page-size", "0", *WINDOW_ARGS)
        self.assertNotEqual(completed.returncode, 0)


if __name__ == "__main__":
    unittest.main()
