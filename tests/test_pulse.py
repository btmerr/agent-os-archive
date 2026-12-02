"""The Pulse reads one bounded private report and fails visibly."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from agentos.pulse import PULSE_SCHEMA, STALE_AFTER_SECONDS, pulse_snapshot


NOW = datetime(2026, 8, 24, 20, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]
PULSE_HTML = (ROOT / "agentos/web/pulse.html").read_text()
PULSE_JS = (ROOT / "agentos/web/pulse.js").read_text()
PULSE_CSS = (ROOT / "agentos/web/pulse.css").read_text()


def report(*, generated_at: datetime = NOW) -> dict:
    return {
        "schema": "agentos-factory-report.v1",
        "generated_at": generated_at.isoformat().replace("+00:00", "Z"),
        "window": {"days": 7, "start": "2026-08-17T20:00:00Z",
                   "end": generated_at.isoformat().replace("+00:00", "Z")},
        "dora": {"merged_missions": 3},
        "funnel": {"stages": []},
        "time": {"stage_durations": {}},
        "attention": {"decisions_open": 0},
        "autonomy": {"index": 1.0},
        "engines": [],
        "survival": {"survival_rate": None},
        "operations": {"merge_count": 3, "concurrency": {
            "observed_peak": 2, "utilization_vs_capacity": None}},
        "notifications": {"lifecycle": {}},
        "reasoning_efficiency": {"coverage": {}, "cohorts": []},
        "declared_exposure": {"by_declared_exposure": []},
        "gate_interventions": {"categories": {}},
        "artifact_lineage": {"ranked_exact": []},
        "knowledge": {"selection_efficacy": {"coverage": {}}},
        "ship_log": {"rows": []},
        "approval_risk": {"cohorts": [], "individual_predictions": False},
        "stage_eta": {"estimates": []},
        "engine_signal_drift": {"comparisons": []},
        "coverage": {"epochs": [{"source_path": "/private/graph.sqlite3"}]},
    }


class PulseSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.analytics = self.root / "analytics"
        self.analytics.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name: str, value: object) -> None:
        (self.analytics / name).write_text(json.dumps(value), encoding="utf-8")

    def test_missing_report_is_explicit(self):
        value = pulse_snapshot(self.root, now=NOW)
        self.assertEqual(value, {
            "schema": PULSE_SCHEMA,
            "status": "unavailable",
            "reason": "no_report",
            "generated_at": None,
            "age_seconds": None,
            "report": None,
        })

    def test_latest_report_is_projected_without_private_coverage_paths(self):
        self.write("factory-2026-08-23.json", report(
            generated_at=NOW - timedelta(days=1)))
        self.write("factory-2026-08-24.json", report())

        value = pulse_snapshot(self.root, now=NOW)

        self.assertEqual(value["status"], "ready")
        self.assertEqual(value["age_seconds"], 0)
        self.assertEqual(value["report"]["dora"]["merged_missions"], 3)
        self.assertEqual(value["report"]["operations"]["merge_count"], 3)
        self.assertNotIn("coverage", value["report"])
        self.assertNotIn("/private", json.dumps(value))

    def test_old_report_is_labeled_stale_without_losing_evidence(self):
        old = NOW - timedelta(seconds=STALE_AFTER_SECONDS + 1)
        self.write("factory-2026-08-23.json", report(generated_at=old))

        value = pulse_snapshot(self.root, now=NOW)

        self.assertEqual(value["status"], "stale")
        self.assertEqual(value["report"]["autonomy"]["index"], 1.0)

    def test_malformed_newest_report_fails_closed_instead_of_falling_back(self):
        self.write("factory-2026-08-23.json", report(
            generated_at=NOW - timedelta(days=1)))
        (self.analytics / "factory-2026-08-24.json").write_text("not json")

        value = pulse_snapshot(self.root, now=NOW)

        self.assertEqual(value["status"], "unavailable")
        self.assertEqual(value["reason"], "report_invalid")
        self.assertIsNone(value["report"])

    def test_wrong_schema_and_missing_sections_are_invalid(self):
        wrong = report()
        wrong["schema"] = "agentos-factory-report.v0"
        self.write("factory-2026-08-24.json", wrong)
        self.assertEqual(
            pulse_snapshot(self.root, now=NOW)["reason"], "report_invalid")

        wrong = report()
        del wrong["attention"]
        self.write("factory-2026-08-24.json", wrong)
        self.assertEqual(
            pulse_snapshot(self.root, now=NOW)["reason"], "report_invalid")

    def test_phone_pulse_renders_new_analytics_without_inventing_scores(self):
        for text in (
            "New graph insights", "Planning memory", "Notifications",
            "Observed gate interventions", "Recent shipped changes",
            "Risk cohorts and ETA",
        ):
            self.assertIn(text, PULSE_HTML)
        for contract in (
            "report.operations", "report.knowledge?.selection_efficacy",
            "report.notifications?.lifecycle", "report.gate_interventions",
            "report.ship_log?.rows", "report.approval_risk?.cohorts",
            "report.stage_eta?.estimates",
        ):
            self.assertIn(contract, PULSE_JS)
        self.assertIn("No individual score or gate", PULSE_HTML)
        self.assertNotIn("individual_score", PULSE_JS)
        self.assertIn("@media (max-width: 600px)", PULSE_CSS)
        self.assertIn(".learning-grid { grid-template-columns: 1fr", PULSE_CSS)

if __name__ == "__main__":
    unittest.main()
