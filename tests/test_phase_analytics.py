"""Phase-dwell analytics: decoding, baselines, and the advisory signal."""

import json
import tempfile
import unittest
from pathlib import Path

from tests.factories import NativeGraphCase

from agentos.phase_analytics import (
    MIN_BASELINE_SAMPLES,
    MIN_EARLY_SAMPLES,
    baselines_path,
    dwell_segments,
    dwell_signal,
    early_risk_signal,
    graph_run_labels,
    load_baselines,
    phase_dwell_section,
    rebuild_baselines,
    stream_format,
    _shell_regime,
    _tool_regime,
)


def _claude_line(tool, command=None):
    block = {"type": "tool_use", "name": tool}
    if command is not None:
        block["input"] = {"command": command}
    return json.dumps(
        {"type": "assistant", "message": {"content": [block]}})


def _claude_stream(tools):
    lines = [json.dumps({"type": "system", "subtype": "init"})]
    lines += [_claude_line(t, c) for t, c in tools]
    return "\n".join(lines) + "\n"


def _codex_stream(commands):
    lines = [json.dumps({"type": "thread.started", "thread_id": "t"})]
    lines += [json.dumps({"type": "item.completed", "item": {
        "type": "command_execution", "command": c}}) for c in commands]
    return "\n".join(lines) + "\n"


class RegimeClassificationTest(unittest.TestCase):
    def test_shell_commands_map_to_probe_validated_regimes(self):
        self.assertEqual(_shell_regime("rg -n foo agentos/"), "explore")
        self.assertEqual(_shell_regime("/bin/zsh -c 'cat agentos/cli.py'"),
                         "explore")
        self.assertEqual(
            _shell_regime("python3 -m unittest tests.test_graph"), "test")
        self.assertEqual(_shell_regime("git diff --check"), "git")
        self.assertEqual(_shell_regime("python3 tools/fastlane.py"), "run")

    def test_structured_tools_map_and_unknown_stays_none(self):
        self.assertEqual(_tool_regime("Read"), "explore")
        self.assertEqual(_tool_regime("Edit"), "edit")
        self.assertEqual(_tool_regime("Bash", "git status"), "git")
        self.assertIsNone(_tool_regime("SomeMcpTool"))

    def test_dwell_segments_merge_consecutive_regimes(self):
        self.assertEqual(
            dwell_segments(["explore", "explore", "edit", "explore"]),
            [("explore", 2), ("edit", 1), ("explore", 1)])


class StreamFormatTest(unittest.TestCase):
    def test_oversized_claude_init_line_is_still_recognized(self):
        # A claude system-init line grows with the engine's tool roster and
        # already passes 1900 chars live; the sniff must read a whole line.
        import tempfile as tf
        from agentos.phase_analytics import dwell_signal as signal_fn
        init = json.dumps({"type": "system", "subtype": "init",
                           "tools": [f"tool-{i}" for i in range(300)]})
        self.assertGreater(len(init), 2000)
        stream = init + "\n" + "\n".join(
            _claude_line("Read") for _ in range(12)) + "\n"
        with tf.TemporaryDirectory() as raw:
            path = Path(raw) / "stdout"
            path.write_text(stream, encoding="utf-8")
            result = signal_fn(path, {"formats": {}})
        self.assertIsNotNone(result)
        self.assertEqual(result["format"], "claude")
        self.assertEqual(result["regime"], "explore")

    def test_recognizes_all_four_formats_and_rejects_noise(self):
        self.assertEqual(stream_format(_codex_stream(["ls"])), "codex")
        self.assertEqual(stream_format(_claude_stream([("Read", None)])),
                         "claude")
        self.assertEqual(stream_format(
            '{"role":"assistant","content":"hi","tool_calls":[]}'), "chat")
        self.assertEqual(stream_format(
            '{"type":"step_start","part":{"id":"p"}}'), "opencode")
        self.assertIsNone(stream_format("plain text log"))


class BaselinesTest(unittest.TestCase):
    def _write_run(self, runs, name, text, *, finished=True):
        run = runs / name
        run.mkdir(parents=True)
        (run / "stdout").write_text(text, encoding="utf-8")
        if finished:
            (run / "outcome").write_text('{"status": "succeeded"}',
                                         encoding="utf-8")
        return run

    def test_rebuild_mines_finished_runs_only_and_persists(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            runs = root / "runs"
            commands = ["rg pat"] * 6 + ["python3 -m pytest x"] * 6
            for index in range(3):
                self._write_run(runs, f"done-{index}",
                                _codex_stream(commands * 2))
            self._write_run(runs, "live-run", _codex_stream(commands),
                            finished=False)
            report = rebuild_baselines(root)
            self.assertEqual(report["runs_scanned"], 3)
            self.assertIn("codex", report["formats"])
            self.assertIn("explore", report["formats"]["codex"])
            self.assertTrue(baselines_path(root).is_file())
            self.assertEqual(load_baselines(root)["runs_scanned"], 3)

    def test_signal_flags_dwell_beyond_baseline_quantiles(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            baselines = {"formats": {"claude": {"explore": {
                "n": MIN_BASELINE_SAMPLES, "p50": 3, "p95": 5, "p99": 8}}}}
            stream = root / "stdout"
            stream.write_text(
                _claude_stream([("Read", None)] * 12), encoding="utf-8")
            signal = dwell_signal(stream, baselines)
            self.assertEqual(signal["regime"], "explore")
            self.assertEqual(signal["dwell_actions"], 12)
            self.assertTrue(signal["exceeded_p95"])
            self.assertTrue(signal["exceeded_p99"])

    def test_thin_baseline_cell_never_flags(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            baselines = {"formats": {"claude": {"explore": {
                "n": MIN_BASELINE_SAMPLES - 1, "p95": 1, "p99": 1}}}}
            stream = root / "stdout"
            stream.write_text(
                _claude_stream([("Read", None)] * 12), encoding="utf-8")
            signal = dwell_signal(stream, baselines)
            self.assertFalse(signal["exceeded_p95"])
            self.assertFalse(signal["exceeded_p99"])

    def test_unrecognized_stream_yields_no_signal(self):
        with tempfile.TemporaryDirectory() as raw:
            stream = Path(raw) / "stdout"
            stream.write_text("not json\n", encoding="utf-8")
            self.assertIsNone(dwell_signal(stream, {"formats": {}}))


class EarlyRiskTest(unittest.TestCase):
    def _corpus(self, root):
        runs = root / "runs"
        explore_heavy = [("Read", None)] * 30
        edit_heavy = [("Read", None)] * 6 + [("Edit", None)] * 24
        labels = {}
        for index in range(MIN_EARLY_SAMPLES):
            for shape, tools, label in (("bad", explore_heavy, "bad"),
                                        ("good", edit_heavy, "good")):
                name = f"{shape}-{index}"
                run = runs / name
                run.mkdir(parents=True)
                (run / "stdout").write_text(
                    _claude_stream(tools), encoding="utf-8")
                (run / "outcome").write_text("{}", encoding="utf-8")
                labels[name] = label
        return labels

    def test_cohort_rates_come_from_labeled_early_windows(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            labels = self._corpus(root)
            report = rebuild_baselines(root, labels=labels)
            cohorts = report["early_risk"]["cohorts"]["claude"]
            self.assertEqual(cohorts["explore_high"]["bad_rate"], 1.0)
            self.assertEqual(cohorts["explore_low"]["bad_rate"], 0.0)
            self.assertEqual(
                report["early_risk"]["labeled_runs"],
                2 * MIN_EARLY_SAMPLES)

            stream = root / "runs" / "bad-0" / "stdout"
            signal = early_risk_signal(stream, report)
            self.assertEqual(signal["band"], "explore_high")
            self.assertEqual(signal["cohort_bad_rate"], 1.0)

    def test_thin_cohort_shows_counts_but_no_rate(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            runs = root / "runs"
            run = runs / "only-one"
            run.mkdir(parents=True)
            (run / "stdout").write_text(
                _claude_stream([("Read", None)] * 30), encoding="utf-8")
            (run / "outcome").write_text("{}", encoding="utf-8")
            report = rebuild_baselines(root, labels={"only-one": "bad"})
            cell = report["early_risk"]["cohorts"]["claude"]["explore_high"]
        self.assertEqual(cell["n"], 1)
        self.assertIsNone(cell["bad_rate"])


class GraphRunLabelsTest(NativeGraphCase):
    def test_labels_follow_the_mission_timeline(self):
        state = self.configure_native_state()
        nodes = [
            ("RUN1", "Run", {"run_dir": "/state/runs/run-one"}),
            ("RUN2", "Run", {"run_dir": "/state/runs/run-two"}),
            ("E1", "Event", {"kind": "workflow.transition", "mission": "M1",
                             "state": "RUNNING", "run_id": "RUN1"}),
            ("E2", "Event", {"kind": "workflow.transition", "mission": "M1",
                             "state": "FAILED", "run_id": None}),
            ("E3", "Event", {"kind": "workflow.transition", "mission": "M1",
                             "state": "RUNNING", "run_id": "RUN2"}),
            ("E4", "Event", {"kind": "workflow.transition", "mission": "M1",
                             "state": "DRAFT_READY", "run_id": None}),
        ]
        for node_id, node_type, payload in nodes:
            self.graph.put_node(node_type, payload, {"creator": "test"},
                                node_id=node_id)
        labels = graph_run_labels(state / "graph.sqlite3")
        self.assertEqual(labels, {"run-one": "bad", "run-two": "good"})
        self.assertFalse((state / "graph.sqlite3").exists())


class DoctorSectionTest(unittest.TestCase):
    def test_missing_baselines_reports_hint_not_error(self):
        with tempfile.TemporaryDirectory() as raw:
            section = phase_dwell_section(Path(raw))
        self.assertEqual(section["status"], "no_baselines")
        self.assertIn("phase-dwell rebuild", section["hint"])

    def test_live_run_gets_a_signal_and_finished_runs_are_skipped(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            runs = root / "runs"
            live = runs / "live-run"
            live.mkdir(parents=True)
            (live / "stdout").write_text(
                _claude_stream([("Read", None)] * 4), encoding="utf-8")
            done = runs / "done-run"
            done.mkdir()
            (done / "stdout").write_text(
                _claude_stream([("Read", None)]), encoding="utf-8")
            (done / "outcome").write_text("{}", encoding="utf-8")
            baselines_path(root).parent.mkdir(parents=True)
            baselines_path(root).write_text(json.dumps({
                "schema": "agentos-phase-dwell-baselines.v1",
                "generated_at": "2026-08-28T00:00:00Z",
                "runs_scanned": 100,
                "formats": {"claude": {"explore": {
                    "n": 100, "p50": 2, "p95": 3, "p99": 5}}},
            }), encoding="utf-8")
            section = phase_dwell_section(root)
        self.assertEqual(section["status"], "ok")
        self.assertEqual([row["run"] for row in section["live_runs"]],
                         ["live-run"])
        row = section["live_runs"][0]
        self.assertEqual(row["regime"], "explore")
        self.assertTrue(row["exceeded_p95"])


if __name__ == "__main__":
    unittest.main()
