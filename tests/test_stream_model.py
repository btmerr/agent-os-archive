import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos.oracle.transport import OracleTurn
from agentos.runner.adapter import StreamSummary
from agentos.service import MissionService
from agentos.usage import oracle_turn_usage, stream_model
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


CLAUDE_STREAM = "\n".join([
    json.dumps({"type": "system", "subtype": "init",
                "model": "claude-fixture-1", "session_id": "sess-1"}),
    json.dumps({"type": "assistant",
                "message": {"model": "claude-fixture-2",
                            "content": [{"type": "text", "text": "hi"}]}}),
    json.dumps({"type": "result", "total_cost_usd": 0.25, "result": "ok",
                "usage": {"input_tokens": 10, "output_tokens": 5,
                          "cache_read_input_tokens": 2,
                          "cache_creation_input_tokens": 1}}),
])

CODEX_STREAM = "\n".join([
    json.dumps({"type": "session.created",
                "msg": {"type": "session.created", "session_id": "codex-1",
                        "model": "gpt-fixture-codex"}}),
    json.dumps({"type": "turn.completed",
                "msg": {"type": "turn.completed",
                        "info": {"total_token_usage": {
                            "input_tokens": 100, "cached_input_tokens": 20,
                            "output_tokens": 30,
                            "reasoning_output_tokens": 4}}}}),
])


class StreamModelTests(unittest.TestCase):
    def test_remote_poll_caches_progress_without_changing_run_outcome(self):
        from types import SimpleNamespace
        from agentos import remote_poll
        with tempfile.TemporaryDirectory() as temporary:
            run = SimpleNamespace(id='run', payload={'execution_host': 'fly', 'engine': 'claude',
                'run_dir': temporary, 'remote_location': {'run_dir': '/worker/run'}})
            host = SimpleNamespace(name='fly', kind='fly')
            outcome = {'status': 'running', 'stream_preview': {'observed_at': 100,
                'last_output_at': 90, 'bytes': 0, 'stdout_tail': ''}}
            service = SimpleNamespace(_remote_host_for_run=lambda _: host,
                remote_transport=SimpleNamespace(poll=lambda *args: outcome))
            with mock.patch('agentos.remote_recovery.due', return_value=True), \
                    mock.patch('agentos.remote_recovery.recovered'):
                remote_poll.poll(service, {'mission_id': 'mission'}, run, None)
            self.assertEqual(json.loads((Path(temporary) / 'stream-preview.json').read_text()),
                             {'observed_at': 100, 'last_output_at': 90, 'bytes': 0, 'events': []})
            self.assertFalse((Path(temporary) / 'outcome').exists())

    def test_remote_preview_is_private_redacted_bounded_and_observational(self):
        from agentos.streamview import preserve_remote_preview, remote_preview_events, TAIL_BYTES
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            raw = json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'text', 'text': 'Finished a check. token=secret-sentinel'}]}})
            preview = {'observed_at': 100, 'last_output_at': 90, 'bytes': 200000,
                       'stdout_tail': 'x' * TAIL_BYTES + '\n' + raw}
            preserve_remote_preview(root, preview, engine='claude')
            cache = root / 'stream-preview.json'
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('secret-sentinel', cache.read_text())
            self.assertLessEqual(len(json.loads(cache.read_text())['events']), 40)
            service = SimpleNamespace(_mission_row=lambda _: {'run_id': 'r', 'state': 'RUNNING'},
                graph=SimpleNamespace(require=lambda _: SimpleNamespace(payload={
                    'run_dir': str(root), 'remote_run_dir': '/remote/run', 'engine': 'claude'})))
            with mock.patch('agentos.streamview.time.time', return_value=120):
                lines = MissionService.run_stream(service, 'mission')
                self.assertIn('observed 20s ago', lines[0])
                self.assertIn('change 30s ago', lines[0])
                self.assertIn('Finished a check.', '\n'.join(lines))
                self.assertEqual(len(MissionService.run_stream(service, 'mission', limit=1)), 1)
            self.assertEqual(json.loads(cache.read_text())['observed_at'], 100)
            preserve_remote_preview(root, {**preview, 'stdout_tail': None}, engine='claude')
            self.assertIn('unavailable', ' '.join(remote_preview_events(root, engine='claude', limit=40)))
            engine = root / 'engine'; engine.mkdir()
            (engine / 'stdout').write_text(raw)
            service._mission_row = lambda _: {'run_id': 'r', 'state': 'VERIFYING'}
            self.assertIn('Finished a check.', '\n'.join(MissionService.run_stream(service, 'mission')))

    def test_claude_system_line_reports_model(self):
        raw = json.dumps({"type": "system", "subtype": "init",
                          "model": "claude-fixture-1"})
        self.assertEqual(stream_model("claude", raw), "claude-fixture-1")

    def test_claude_assistant_line_reports_message_model(self):
        raw = json.dumps({"type": "assistant",
                          "message": {"model": "claude-fixture-2"}})
        self.assertEqual(stream_model("claude", raw), "claude-fixture-2")

    def test_last_non_empty_model_wins(self):
        self.assertEqual(stream_model("claude", CLAUDE_STREAM),
                         "claude-fixture-2")

    def test_codex_session_lines_report_model(self):
        created = json.dumps({"type": "session.created",
                              "msg": {"model": "gpt-fixture-codex"}})
        configured = json.dumps({"type": "session_configured",
                                 "msg": {"model": "gpt-fixture-codex-2"}})
        self.assertEqual(stream_model("codex", created), "gpt-fixture-codex")
        self.assertEqual(stream_model("codex", configured),
                         "gpt-fixture-codex-2")

    def test_other_engines_report_no_model(self):
        self.assertIsNone(stream_model("kimi", CLAUDE_STREAM))
        self.assertIsNone(stream_model("grok", CODEX_STREAM))
        self.assertIsNone(stream_model("", CLAUDE_STREAM))

    def test_malformed_lines_and_empty_input_report_no_model(self):
        self.assertIsNone(stream_model("claude", ""))
        self.assertIsNone(stream_model("claude", "not json\n[1, 2]\n{}"))
        self.assertIsNone(stream_model("codex", json.dumps(
            {"type": "session.created", "msg": {"model": "  "}})))

    def test_model_is_truncated_to_200_characters(self):
        raw = json.dumps({"type": "system", "model": "m" * 300})
        self.assertEqual(stream_model("claude", raw), "m" * 200)


class OracleTurnUsageUnchangedTests(unittest.TestCase):
    def test_claude_stream_payload_is_unchanged(self):
        turn = OracleTurn("claude", None, "ok", 12, CLAUDE_STREAM)
        payload = oracle_turn_usage(turn, duration_ms=7)
        # Context accounting rides on the same payload (2026-10-13); the
        # provider-reported fields stay exactly as before.
        self.assertEqual(payload.pop("context_observations")["schema"], "agentos.context-observations.v1")
        self.assertEqual(payload, {
            "engine": "claude",
            "tokens": 12,
            "cost_usd": 0.25,
            "effective_model": "claude-fixture-2",
            "duration_ms": 7,
            "cost_basis": "provider_reported",
            "input_tokens": 10,
            "cached_input_tokens": 2,
            "output_tokens": 5,
        })

    def test_codex_stream_payload_is_unchanged(self):
        turn = OracleTurn("codex", None, "ok", 55, CODEX_STREAM)
        payload = oracle_turn_usage(turn)
        self.assertEqual(payload.pop("context_observations")["schema"], "agentos.context-observations.v1")
        self.assertEqual(payload, {
            "engine": "codex",
            "tokens": 55,
            "cost_usd": None,
            "effective_model": "gpt-fixture-codex",
            "duration_ms": None,
            "cost_basis": "provider_reported",
            "input_tokens": 100,
            "cached_input_tokens": 20,
            "output_tokens": 30,
            "cost_missing_reason": "provider did not report cost",
        })


class _ClaudeStubAdapter:
    engine_id = "claude"

    def parse_stream(self, stdout_text):
        return StreamSummary()


class RunUsageModelBasisTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service(engines={"claude": _ClaudeStubAdapter()})

    def _run(self, payload_model=None, stdout=""):
        run_dir = self.root / "runs" / str(len(self.graph.nodes_of_type("Run", limit=100)))
        run_dir.mkdir(parents=True)
        (run_dir / "stdout").write_text(stdout, encoding="utf-8")
        payload = {"engine": "claude", "run_dir": str(run_dir)}
        if payload_model is not None:
            payload["effective_model"] = payload_model
        run = self.graph.put_node("Run", payload, {"creator": "agentos"})
        event = self.service._record_run_usage(run)
        self.assertIsNotNone(event)
        return event.payload

    def test_configured_model_wins_with_configured_basis(self):
        payload = self._run(payload_model="claude-configured",
                            stdout=CLAUDE_STREAM)
        self.assertEqual(payload["effective_model"], "claude-configured")
        self.assertEqual(payload["effective_model_basis"], "configured")

    def test_stream_model_fills_in_with_provider_stream_basis(self):
        payload = self._run(stdout=CLAUDE_STREAM)
        self.assertEqual(payload["effective_model"], "claude-fixture-2")
        self.assertEqual(payload["effective_model_basis"], "provider_stream")

    def test_no_model_anywhere_leaves_basis_none(self):
        payload = self._run(stdout="")
        self.assertIsNone(payload["effective_model"])
        self.assertIsNone(payload["effective_model_basis"])


if __name__ == "__main__":
    unittest.main()
