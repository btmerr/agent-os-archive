"""Flight recorder: content-addressed capture that can never hurt a mission."""

import json
import queue
import tempfile
import time
import unittest
from pathlib import Path

from tests.support import wait_until

from agentos import flight_recorder
from agentos import overseer
from agentos.context_bill import context_bill
from agentos.flight_recorder import FlightRecorder, redact
from agentos.oracle.transport import OracleTurn
from agentos.prompt_registry import text_digest
from agentos.service import EXECUTOR_PROMPT_TEMPLATE, MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


def _wait_written(recorder: FlightRecorder, count: int) -> None:
    wait_until(
        lambda: recorder.counters()["written"] >= count or None,
        describe=lambda: f"writer never reached {count}: {recorder.counters()}",
        evidence=lambda: recorder.counters())


class FlightRecorderTest(unittest.TestCase):
    def test_record_dereference_roundtrip_and_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = FlightRecorder(Path(tmp))
            try:
                text = "REVIEW PROMPT with a diff\n" * 50
                digest = recorder.record("review.gate", text, {"head": "abc"})
                self.assertEqual(digest, text_digest(text))
                _wait_written(recorder, 1)
                self.assertEqual(recorder.load(digest), text)
                import sqlite3
                with sqlite3.connect(Path(tmp) / "artifacts.db") as index:
                    row = index.execute(
                        "SELECT kind, size, meta FROM artifacts "
                        "WHERE digest = ?", (digest,)).fetchone()
                self.assertEqual(row[0], "review.gate")
                self.assertEqual(row[1], len(text.encode()))
                self.assertEqual(json.loads(row[2]), {"head": "abc"})
            finally:
                recorder.close()

    def test_duplicate_content_stores_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = FlightRecorder(Path(tmp))
            try:
                first = recorder.record("k", "same bytes")
                second = recorder.record("k", "same bytes")
                self.assertEqual(first, second)
                _wait_written(recorder, 2)
                blobs = list((Path(tmp) / "artifacts").rglob("*"))
                self.assertEqual(len([b for b in blobs if b.is_file()]), 1)
            finally:
                recorder.close()

    def test_missing_blob_is_visible_degradation_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = FlightRecorder(Path(tmp))
            try:
                self.assertIsNone(recorder.load("sha256:" + "0" * 64))
            finally:
                recorder.close()

    def test_full_queue_drops_and_counts_instead_of_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = FlightRecorder(Path(tmp))
            try:
                # Stall the writer by replacing its queue feed with a full one.
                recorder._queue = queue.Queue(maxsize=1)
                recorder._queue.put(("k", "x" * 64, "stuck", {}))
                started = time.monotonic()
                recorder.record("k", "overflow victim")
                self.assertLess(time.monotonic() - started, 0.1)
                self.assertGreaterEqual(recorder.counters()["dropped"], 1)
            finally:
                recorder._queue = queue.Queue()
                recorder.close()

    def test_redaction_scrubs_known_secret_shapes(self):
        scrubbed = redact(
            "token ghp_" + "a" * 30 + " key AKIA" + "B" * 16
            + " Authorization: Bearer abcdef0123456789abcdef")
        self.assertNotIn("a" * 30, scrubbed)
        self.assertNotIn("AKIA" + "B" * 16, scrubbed)
        self.assertNotIn("abcdef0123456789abcdef", scrubbed)
        self.assertIn("[REDACTED]", scrubbed)


class _StubReviewTransport:
    engine_id = "stub-reviewer"

    def run_turn(self, **kwargs):
        self.prompt = kwargs["prompt"]
        return OracleTurn("stub-reviewer", None, json.dumps({
            "on_track": True, "concerns": [], "notes": "fine"}), 3, "")


class OverseerCaptureSeamTest(unittest.TestCase):
    def test_checkpoint_prompt_lands_in_cas_under_its_payload_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            stream_dir = state_root / "oracle-streams"
            transport = _StubReviewTransport()
            verdict = overseer.checkpoint_review(
                mission={"goal": "g"}, worktree_path=".",
                live_diff="+ line", live_stats={},
                review_transports=[transport], stream_dir=stream_dir,
            )
            recorder = flight_recorder.recorder_for(state_root)
            try:
                _wait_written(recorder, 1)
                stored = recorder.load(verdict.prompt_ref["prompt_digest"])
                self.assertEqual(stored, transport.prompt)
            finally:
                recorder.close()

    def test_no_stream_dir_means_no_capture_and_no_error(self):
        transport = _StubReviewTransport()
        verdict = overseer.checkpoint_review(
            mission={"goal": "g"}, worktree_path=".",
            live_diff="+ line", live_stats={},
            review_transports=[transport], stream_dir=None,
        )
        self.assertIsNotNone(verdict.prompt_ref)


class ContextBillProjectionTest(NativeGraphCase):
    """Context Bill recording seam + read-side projection (no new test module)."""

    def _mission_and_run(self, *, prompt_ref: dict, usage: dict | None):
        mission = self.graph.put_node(
            "Mission", {"goal": "g", "engine": "codex"},
            {"creator": "test"},
        )
        run = self.graph.put_node(
            "Run",
            {"engine": "codex", "prompt_ref": prompt_ref, "prompt": "x"},
            {"creator": "agentos", "mission": mission.id},
        )
        self.graph.put_edge(mission.id, run.id, "executed_as")
        if usage is not None:
            event = self.graph.put_node(
                "Event",
                {"kind": "run.usage", "engine": "codex", **usage},
                {"creator": "agentos"},
            )
            self.graph.put_edge(run.id, event.id, "produced")
        return mission, run

    def test_complete_telemetry_reports_observed_cache_read_not_zero_unknowns(self):
        prompt_ref = {
            "template": {"id": "executor.mission", "version": 2, "digest": "sha256:x"},
            "prompt_digest": "sha256:y",
            "prompt_chars": 100,
            "role_preset_chars": 40,
            "mission_block_chars": 60,
        }
        mission, run = self._mission_and_run(
            prompt_ref=prompt_ref,
            usage={
                "tokens": 1000,
                "input_tokens": 800,
                "output_tokens": 200,
                "cached_input_tokens": 500,
                "reasoning_output_tokens": 50,
                "compactions": 1,
                "cost_usd": 0.12,
            },
        )
        bill = context_bill(self.graph, run=run)
        self.assertEqual(bill["run_id"], run.id)
        self.assertEqual(
            bill["constructed_prompt"]["role_preset_chars"],
            {"status": "observed", "value": 40},
        )
        self.assertEqual(
            bill["categories"]["cache_read"],
            {"status": "observed", "value": 500},
        )
        self.assertEqual(
            bill["categories"]["tokens"],
            {"status": "observed", "value": 1000},
        )
        self.assertEqual(
            bill["categories"]["cost_usd"],
            {"status": "observed", "value": 0.12},
        )
        for key in (
            "cache_write", "cache_miss", "repo_instructions",
            "skills_corpus", "tool_schemas", "tool_results", "discarded_output",
        ):
            entry = bill["categories"][key]
            self.assertEqual(entry["status"], "unknown", key)
            self.assertIn("reason", entry, key)
            self.assertNotEqual(entry.get("value", "missing"), 0, key)

        mission_bill = context_bill(self.graph, mission=mission)
        self.assertEqual(mission_bill["run_count"], 1)
        self.assertEqual(
            mission_bill["aggregate"]["categories"]["cache_read"]["value"], 500)

    def test_partial_telemetry_marks_missing_categories_unknown_never_zero(self):
        prompt_ref = {
            "template": {"id": "executor.mission", "version": 2, "digest": "sha256:x"},
            "prompt_digest": "sha256:y",
            "prompt_chars": 80,
            "role_preset_chars": 30,
            "mission_block_chars": 50,
        }
        _, run = self._mission_and_run(
            prompt_ref=prompt_ref,
            usage={"tokens": 42, "cost_usd": 0.01},
        )
        bill = context_bill(self.graph, run=run)
        self.assertEqual(
            bill["categories"]["tokens"],
            {"status": "observed", "value": 42},
        )
        self.assertEqual(
            bill["categories"]["cost_usd"],
            {"status": "observed", "value": 0.01},
        )
        for key in (
            "input_tokens", "output_tokens", "cache_read",
            "reasoning_output_tokens", "compactions",
            "cache_write", "cache_miss", "repo_instructions",
            "skills_corpus", "tool_schemas", "tool_results", "discarded_output",
        ):
            entry = bill["categories"][key]
            self.assertEqual(entry["status"], "unknown", msg=key)
            self.assertIsInstance(entry.get("reason"), str, msg=key)
            self.assertTrue(entry["reason"], msg=key)
            # Fabricated zeros are the failure class this projection forbids.
            self.assertNotIn("value", entry, msg=key)

    def test_executor_prompt_ref_attributes_role_and_mission_chars(self):
        service = object.__new__(MissionService)
        service.engines = {}
        payload = {
            "goal": "goal", "outcome": "outcome",
            "included_scope": ["in"], "excluded_scope": ["out"],
            "writable_paths": ["docs"], "success_criteria": ["works"],
            "verification_commands": [["python3", "-V"]],
        }
        prompt, prompt_ref = service._executor_prompt_with_ref(payload, "branch")
        self.assertEqual(prompt_ref["prompt_chars"], len(prompt))
        self.assertIn("role_preset_chars", prompt_ref)
        self.assertIn("mission_block_chars", prompt_ref)
        role_chars = prompt_ref["role_preset_chars"]
        mission_chars = prompt_ref["mission_block_chars"]
        engine_chars = prompt_ref.get("engine_note_chars", 0)
        self.assertEqual(
            role_chars + mission_chars + engine_chars,
            prompt_ref["prompt_chars"],
        )
        self.assertGreater(role_chars, 0)
        self.assertGreater(mission_chars, 0)
        self.assertTrue(prompt.startswith("ROLE PRESET —"))
        # Attribution is extra kwargs on the current executor template.
        self.assertEqual(prompt_ref["template"]["id"], "executor.mission")
        # The registry pins the version (tests/test_prompt_registry.py); a
        # literal here went stale at v14 (2026-11-14).
        self.assertEqual(prompt_ref["template"]["version"], EXECUTOR_PROMPT_TEMPLATE.version)

    def test_executor_prompt_ref_records_engine_note_chars_when_present(self):
        class _NoteEngine:
            prompt_note = "do not git commit"

        service = object.__new__(MissionService)
        service.engines = {"grok": _NoteEngine()}
        payload = {
            "goal": "g", "outcome": "o", "engine": "grok",
            "included_scope": [], "excluded_scope": [],
            "writable_paths": ["a"], "success_criteria": ["s"],
            "verification_commands": [["true"]],
        }
        prompt, prompt_ref = service._executor_prompt_with_ref(payload, "b")
        self.assertIn("ENGINE NOTE", prompt)
        self.assertIn("engine_note_chars", prompt_ref)
        self.assertEqual(
            prompt_ref["role_preset_chars"]
            + prompt_ref["mission_block_chars"]
            + prompt_ref["engine_note_chars"],
            prompt_ref["prompt_chars"],
        )


if __name__ == "__main__":
    unittest.main()


class OneRecorderPerProcessTest(unittest.TestCase):
    """Checkpoint and review streams live under runs/<run>/; the recorder
    must still be the state root's, not one per run directory."""

    def setUp(self):
        flight_recorder.close_recorders()
        self.addCleanup(flight_recorder.close_recorders)
        self.addCleanup(flight_recorder.set_default_root, None)

    def _recorder_threads(self):
        import threading
        return [t for t in threading.enumerate() if t.name == "flight-recorder"]

    def test_default_root_keeps_one_recorder_across_run_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            flight_recorder.set_default_root(state_root)
            before = len(self._recorder_threads())
            for run in ("run-a", "run-b"):
                for stage in ("checkpoint", "review"):
                    flight_recorder.capture_prompt(
                        state_root / "runs" / run / stage, "review." + stage, f"prompt {run} {stage}")
            flight_recorder.capture_prompt(state_root / "oracle-streams", "planning", "prompt c")
            self.assertEqual(list(flight_recorder._RECORDERS), [str(state_root.resolve())])
            self.assertEqual(len(self._recorder_threads()), before + 1)
            recorder = flight_recorder.recorder_for(state_root)
            _wait_written(recorder, 5)
            self.assertTrue((state_root / "artifacts.db").exists())
            self.assertFalse((state_root / "runs" / "run-a" / "artifacts.db").exists())
            flight_recorder.close_recorders()

    def test_without_a_default_root_the_stream_parent_still_locates_the_recorder(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            flight_recorder.capture_prompt(state_root / "oracle-streams", "planning", "prompt")
            self.assertEqual(list(flight_recorder._RECORDERS), [str(state_root.resolve())])
            flight_recorder.close_recorders()
