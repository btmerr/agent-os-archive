"""Contained-verification seam-trace capture, bounds, and Evidence attachment."""

from __future__ import annotations

import json
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos.evidence import (
    SEAM_TRACE_SCHEMA,
    attach_observation_seam_trace,
    verification_seam_trace,
)
from agentos.flight_recorder import QUEUE_LIMIT
from agentos.runner import verify
from agentos.runner.verify import VerificationRunner
from agentos.seam_trace import (
    AGENT_API,
    ENGINE_INVOCATION,
    GRAPH_WRITE,
    MAX_EVENTS,
    SINK_ENV,
    collect_sink,
    emit,
    sanitize_event,
    trace_context_active,
)
from tests.support import git


ROOT = Path(__file__).resolve().parents[1]
DARWIN_CONTAINMENT = (
    sys.platform == "darwin" and Path(verify.SANDBOX_EXEC).is_file()
)
SEEDED_GITHUB = "ghp_" + "a" * 30
SEEDED_BEARER = "Bearer abcdef0123456789abcdef"
BASE_OBSERVATION_KEYS = frozenset({
    "argv", "exit_code", "outcome", "child_exit_status", "duration_ms", "timed_out",
    "stdout_path", "stderr_path", "stdout_tail", "stderr_tail",
    "base_commit", "head_commit", "manifest_digest", "manifest",
    "containment", "receipt",
})


def _isolate_sink(path: Path | None):
    value = "" if path is None else path.as_posix()
    return mock.patch.dict(os.environ, {SINK_ENV: value}, clear=False)


def _python_child_env(sink: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    if sink is None:
        env[SINK_ENV] = ""
    else:
        env[SINK_ENV] = sink.as_posix()
    return env


def _install_helper(worktree: Path) -> None:
    dest = worktree / "agentos"
    dest.mkdir()
    (dest / "__init__.py").write_text("", encoding="utf-8")
    for name in ("seam_trace.py", "flight_recorder.py", "ids.py"):
        shutil.copy2(ROOT / "agentos" / name, dest / name)


def _commit_candidate(worktree: Path, *relative: str) -> str:
    git(worktree, "add", *relative)
    git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
        "commit", "-qm", "candidate")
    return git(worktree, "rev-parse", "HEAD")


def _run_lane(root: Path, argv: list[str]) -> "verify.VerificationObservation":
    worktree = root / "worktree"
    head = git(worktree, "rev-parse", "HEAD")
    observation = VerificationRunner(output_root=root / "evidence").run(
        argv=argv, cwd=worktree, base_commit=head, head_commit=head,
        manifest_digest="seam-trace-test", manifest={},
        timeout_seconds=60,
    )
    if (observation.exit_code == 71
            and "sandbox_apply: Operation not permitted"
            in observation.stderr_tail):
        raise unittest.SkipTest("outer sandbox forbids nested Seatbelt")
    return observation


class SeamTraceHelperTests(unittest.TestCase):
    def test_oversized_sink_read_is_bounded_before_allocation(self):
        sizes = []
        class BoundedReader(io.BytesIO):
            def read(self, size=-1):
                sizes.append(size)
                if not 0 <= size <= 129:
                    raise AssertionError("sink requested an unbounded read")
                return super().read(size)
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            sink.write_bytes(b"x" * 512)
            with mock.patch("agentos.seam_trace.MAX_SINK_READ_BYTES", 128), \
                    mock.patch.object(Path, "open", return_value=BoundedReader(b"x" * 512)):
                observed = collect_sink(sink)
        self.assertEqual(sizes, [129])
        self.assertTrue(observed.truncated)
        self.assertIsNone(observed.omitted_count)

    def test_emit_is_silent_outside_a_verification_sink(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            stray = Path(temporary) / "should-not-exist.jsonl"
            with _isolate_sink(None):
                self.assertFalse(trace_context_active())
                emit(AGENT_API, target="/api/agent/v1/missions", method="GET")
            self.assertFalse(stray.exists())

    def test_capture_preserves_category_order_and_drops_sensitive_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            with _isolate_sink(sink):
                emit(
                    AGENT_API, target="/api/agent/v1/missions", method="POST",
                    body='{"token":"%s"}' % SEEDED_GITHUB,
                    authorization=SEEDED_BEARER,
                    prompt="never store this prompt",
                )
                emit(
                    GRAPH_WRITE, operation="put_node", target="Mission",
                    argv=["graph", "write"], env={"SECRET": SEEDED_GITHUB},
                )
                emit(
                    ENGINE_INVOCATION, engine="codex",
                    target="codex " + SEEDED_GITHUB,
                    prompt="raw engine prompt",
                )
            collected = collect_sink(sink)
        categories = [event["category"] for event in collected.events]
        self.assertEqual(
            categories, [AGENT_API, GRAPH_WRITE, ENGINE_INVOCATION],
        )
        blob = json.dumps(collected.events)
        self.assertNotIn(SEEDED_GITHUB, blob)
        self.assertNotIn("abcdef0123456789abcdef", blob)
        self.assertNotIn("never store this prompt", blob)
        self.assertNotIn("raw engine prompt", blob)
        self.assertNotIn("ghp_", blob)
        for event in collected.events:
            self.assertNotIn("body", event)
            self.assertNotIn("prompt", event)
            self.assertNotIn("argv", event)
            self.assertNotIn("env", event)
            self.assertNotIn("authorization", event)
        self.assertEqual(collected.events[0]["method"], "POST")
        self.assertEqual(collected.events[1]["operation"], "put_node")
        self.assertEqual(collected.events[2]["engine"], "codex")
        self.assertIn("[REDACTED]", collected.events[2]["target"])

    def test_unknown_category_is_not_a_trusted_event(self) -> None:
        self.assertIsNone(sanitize_event("filesystem", {"target": "/tmp"}))

    def test_truncation_reports_omitted_count_within_flight_recorder_cap(self) -> None:
        self.assertEqual(MAX_EVENTS, QUEUE_LIMIT)
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            with _isolate_sink(sink):
                for index in range(MAX_EVENTS + 7):
                    emit(AGENT_API, target=f"/api/n/{index}", method="GET")
            collected = collect_sink(sink)
        self.assertTrue(collected.truncated)
        self.assertEqual(len(collected.events), MAX_EVENTS)
        self.assertEqual(collected.omitted_count, 7)
        self.assertEqual(collected.events[0]["target"], "/api/n/0")
        self.assertEqual(
            collected.events[-1]["target"], f"/api/n/{MAX_EVENTS - 1}",
        )
        payload = verification_seam_trace(
            lane="lane-trunc", events=collected.events,
            truncated=collected.truncated,
            omitted_count=collected.omitted_count,
            malformed_count=collected.malformed_count,
        )
        encoded = json.dumps(payload, separators=(",", ":")).encode()
        self.assertLessEqual(len(encoded), QUEUE_LIMIT * 256 + 512)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["omitted_count"], 7)

    def test_aggregate_byte_cap_sets_truncation_when_events_are_wide(self) -> None:
        from agentos import seam_trace as seam_trace_mod
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            with _isolate_sink(sink), mock.patch.object(
                seam_trace_mod, "MAX_TRACE_BYTES", 400,
            ):
                for index in range(12):
                    emit(AGENT_API, target=("t" * 80) + str(index), method="GET")
                collected = collect_sink(sink)
        self.assertTrue(collected.truncated)
        self.assertGreater(collected.omitted_count or 0, 0)
        self.assertLess(len(collected.events), 12)
        payload = verification_seam_trace(
            lane="lane-bytes", events=collected.events,
            truncated=collected.truncated,
            omitted_count=collected.omitted_count,
        )
        self.assertLessEqual(
            len(json.dumps(payload["events"], separators=(",", ":")).encode()),
            400,
        )

    def test_malformed_and_partial_records_are_classified_not_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            sink.write_bytes(
                b"{not-json\n"
                b'"string-only"\n'
                b'{"category":"not-a-category","target":"/x"}\n'
                b'{"category":"agent_api"\n'
                b'{"category":"agent_api","target":"/api/ok","method":"GET"}\n'
            )
            collected = collect_sink(sink)
        self.assertEqual(len(collected.events), 1)
        self.assertEqual(collected.events[0]["target"], "/api/ok")
        self.assertGreaterEqual(collected.malformed_count, 3)
        payload = verification_seam_trace(
            lane="lane-bad", events=collected.events,
            truncated=collected.truncated,
            omitted_count=collected.omitted_count,
            malformed_count=collected.malformed_count,
        )
        self.assertEqual(payload["malformed_count"], collected.malformed_count)
        self.assertEqual(payload["events"][0]["category"], AGENT_API)

    def test_descendant_process_emits_into_the_same_sink(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            env = _python_child_env(sink)
            parent = (
                "from agentos.seam_trace import AGENT_API, emit\n"
                "import subprocess, sys\n"
                "emit(AGENT_API, target='/api/parent', method='GET')\n"
                "subprocess.check_call([sys.executable, '-c', "
                "'from agentos.seam_trace import GRAPH_WRITE, emit; "
                "emit(GRAPH_WRITE, operation=\"put_node\", target=\"Idea\")'])\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", parent], env=env,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            collected = collect_sink(sink)
        self.assertEqual(
            [event["category"] for event in collected.events],
            [AGENT_API, GRAPH_WRITE],
        )
        self.assertEqual(collected.events[0]["target"], "/api/parent")
        self.assertEqual(collected.events[1]["target"], "Idea")

    def test_empty_sink_keeps_evidence_shape_without_synthetic_events(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            sink = Path(temporary) / "trace.jsonl"
            sink.write_bytes(b"")
            collected = collect_sink(sink)
        self.assertEqual(collected.events, ())
        self.assertFalse(collected.truncated)
        self.assertIsNone(verification_seam_trace(
            lane="lane-empty", events=collected.events,
            truncated=collected.truncated,
            omitted_count=collected.omitted_count,
            malformed_count=collected.malformed_count,
        ))
        observation = {"argv": ["true"], "exit_code": 0}
        self.assertEqual(
            attach_observation_seam_trace(observation, None),
            observation,
        )
        self.assertNotIn("seam_trace", observation)


@unittest.skipUnless(DARWIN_CONTAINMENT, "requires macOS Seatbelt")
class ContainedVerificationSeamTraceTests(unittest.TestCase):
    def test_lane_evidence_keeps_emission_order_redaction_and_descendants(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            _install_helper(worktree)
            (worktree / "emit_child.py").write_text(
                "from agentos.seam_trace import ENGINE_INVOCATION, emit\n"
                f"emit(ENGINE_INVOCATION, engine='codex', target={SEEDED_GITHUB!r},\n"
                "     prompt='engine prompt')\n",
                encoding="utf-8",
            )
            (worktree / "emit_seams.py").write_text(
                "import subprocess, sys\n"
                "from agentos.seam_trace import AGENT_API, GRAPH_WRITE, emit\n"
                f"TOKEN = {SEEDED_GITHUB!r}\n"
                "emit(AGENT_API, target='/api/agent/v1/missions', method='POST',\n"
                "     body='secret-body', authorization='Bearer abcdef0123456789abcdef',\n"
                "     prompt='hidden prompt')\n"
                "emit(GRAPH_WRITE, operation='put_node', target='Mission',\n"
                "     argv=['raw', 'args'], env={'SECRET': TOKEN})\n"
                "subprocess.check_call([sys.executable, 'emit_child.py'])\n",
                encoding="utf-8",
            )
            _commit_candidate(worktree, "agentos", "emit_seams.py", "emit_child.py")
            observation = _run_lane(
                root, [sys.executable, "emit_seams.py"],
            )
        self.assertTrue(observation.ok, observation.stderr_tail)
        payload = observation.to_dict()
        self.assertEqual(
            set(payload) - {"seam_trace"}, BASE_OBSERVATION_KEYS,
        )
        trace = payload["seam_trace"]
        self.assertEqual(trace["schema"], SEAM_TRACE_SCHEMA)
        self.assertTrue(trace["lane"])
        categories = [event["category"] for event in trace["events"]]
        self.assertEqual(
            categories, [AGENT_API, GRAPH_WRITE, ENGINE_INVOCATION],
        )
        blob = json.dumps(payload)
        self.assertNotIn(SEEDED_GITHUB, blob)
        self.assertNotIn("secret-body", blob)
        self.assertNotIn("hidden prompt", blob)
        self.assertNotIn("engine prompt", blob)
        self.assertNotIn("abcdef0123456789abcdef", blob)
        self.assertNotIn("raw", json.dumps(trace["events"]))
        self.assertEqual(trace["events"][2]["engine"], "codex")
        self.assertTrue(observation.ok)

    def test_failed_lane_retains_trace_and_command_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            _install_helper(worktree)
            (worktree / "fail_seams.py").write_text(
                "from agentos.seam_trace import AGENT_API, emit\n"
                "emit(AGENT_API, target='/api/fail', method='GET')\n"
                "raise SystemExit(3)\n",
                encoding="utf-8",
            )
            _commit_candidate(worktree, "agentos", "fail_seams.py")
            observation = _run_lane(
                root, [sys.executable, "fail_seams.py"],
            )
        self.assertFalse(observation.ok)
        self.assertEqual(observation.exit_code, 3)
        trace = observation.to_dict()["seam_trace"]
        self.assertEqual(trace["events"][0]["target"], "/api/fail")
        self.assertFalse(trace.get("truncated"))
        self.assertFalse(observation.receipt["result"]["passed"])

    def test_malformed_sink_lines_do_not_change_a_passing_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            _install_helper(worktree)
            (worktree / "junk_seams.py").write_text(
                "import os\n"
                "from agentos.seam_trace import AGENT_API, SINK_ENV, emit\n"
                "sink = os.environ[SINK_ENV]\n"
                "with open(sink, 'ab') as fh:\n"
                "    fh.write(b'{partial\\n[1,2,3]\\n')\n"
                "emit(AGENT_API, target='/api/after-junk', method='GET')\n",
                encoding="utf-8",
            )
            _commit_candidate(worktree, "agentos", "junk_seams.py")
            observation = _run_lane(
                root, [sys.executable, "junk_seams.py"],
            )
        self.assertTrue(observation.ok, observation.stderr_tail)
        trace = observation.to_dict()["seam_trace"]
        self.assertEqual(
            [event["target"] for event in trace["events"]],
            ["/api/after-junk"],
        )
        self.assertGreaterEqual(trace["malformed_count"], 1)

    def test_oversized_lane_discloses_truncation_without_changing_pass(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            _install_helper(worktree)
            (worktree / "flood_seams.py").write_text(
                "from agentos.seam_trace import AGENT_API, MAX_EVENTS, emit\n"
                "for index in range(MAX_EVENTS + 4):\n"
                "    emit(AGENT_API, target=f'/api/n/{index}', method='GET')\n",
                encoding="utf-8",
            )
            _commit_candidate(worktree, "agentos", "flood_seams.py")
            observation = _run_lane(
                root, [sys.executable, "flood_seams.py"],
            )
        self.assertTrue(observation.ok, observation.stderr_tail)
        trace = observation.to_dict()["seam_trace"]
        self.assertTrue(trace["truncated"])
        self.assertEqual(len(trace["events"]), MAX_EVENTS)
        self.assertEqual(trace["omitted_count"], 4)
        self.assertTrue(observation.receipt["result"]["passed"])

    def test_lane_without_events_omits_the_optional_trace_field(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worktree = root / "worktree"
            worktree.mkdir()
            git(worktree, "init", "-b", "main")
            (worktree / "quiet.py").write_text("print('ok')\n", encoding="utf-8")
            _commit_candidate(worktree, "quiet.py")
            observation = _run_lane(root, [sys.executable, "quiet.py"])
        self.assertTrue(observation.ok, observation.stderr_tail)
        payload = observation.to_dict()
        self.assertEqual(set(payload), BASE_OBSERVATION_KEYS)
        self.assertIsNone(observation.seam_trace)
