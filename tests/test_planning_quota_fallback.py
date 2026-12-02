"""A planning turn refused for provider quota falls back once, typed."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import ScriptedOracleTransport

from agentos.engine_health import clear_quota_cache, record_canary_event
from agentos.oracle.transport import OracleError
from agentos.storage.planning_failures import REFUSAL_CODES
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import git

QUESTIONS = "1. Should the command be public or admin-only?\n2. May it use the network?"


def message_turn():
    return {"kind": "message", "text": QUESTIONS, "sense": None,
            "mission": None}


def usage_limit(reset_local: datetime) -> OracleError:
    """The 2026-09-26 codex refusal shape, with a future reset time."""
    day = reset_local.day
    wording = reset_local.strftime(f"%b {day}th, %Y %-I:%M %p")
    return OracleError("oracle.turn_failed", {
        "exit": 1, "stderr": "",
        "stream": ("You've hit your usage limit. Visit "
                   "https://chatgpt.com/codex/settings/usage to purchase "
                   f"more credits or try again at {wording}."),
    })


def claude_credit_refusal() -> OracleError:
    """The 2026-10-30 Claude refusal: credits gone, reported in stream-json."""
    return OracleError("oracle.turn_failed", {
        "exit": 1, "stderr": "",
        "stream": json.dumps({
            "type": "result", "subtype": "error", "is_error": True,
            "result": 'API Error: 429 {"type":"error","error":{"type":'
                      '"model_requires_usage_credits","message":"You are out '
                      'of usage credits."}}'}),
    })


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ClaudeCreditRefusalTest(unittest.TestCase):
    def test_a_claude_credit_refusal_is_a_usage_limit(self):
        from agentos.brain_transport_health import turn_failure_quota
        observation = turn_failure_quota(claude_credit_refusal(), "claude")
        self.assertIsNotNone(observation)
        self.assertEqual(observation["family"], "usage_exhausted")

    def test_the_claude_transport_keeps_the_stream_error(self):
        from unittest import mock
        from agentos.oracle.transport import ClaudeOracleTransport
        line = json.dumps({"type": "result", "subtype": "error", "is_error": True,
                           "result": "You are out of usage credits."})
        with tempfile.TemporaryDirectory() as raw, \
                mock.patch("agentos.oracle.transport._run_streaming",
                           lambda argv, **kwargs: (line, 1, "")):
            transport = ClaudeOracleTransport(executable=Path("/tmp/fake/claude"),
                                              state_root_path=Path(raw))
            with self.assertRaises(OracleError) as caught:
                transport.run_turn(prompt="plan", workdir=Path(raw))
        self.assertEqual(caught.exception.code, "oracle.turn_failed")
        self.assertIn("out of usage credits", caught.exception.detail["stream"])


class PlanningQuotaFallbackTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        clear_quota_cache(self.graph)
        self.addCleanup(clear_quota_cache, self.graph)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("fixture\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "seed")
        # Minute precision: the provider wording carries no seconds.
        self.reset_local = (datetime.now() + timedelta(hours=3)).replace(
            second=0, microsecond=0)
        self.reset_iso = self.reset_local.astimezone(timezone.utc).isoformat(
            timespec="minutes")

    def service(self, codex_turns, claude_turns=None, *, claude_healthy=True):
        transports = {"codex": ScriptedOracleTransport(codex_turns)}
        if claude_turns is not None:
            transports["claude"] = ScriptedOracleTransport(claude_turns)
        if claude_healthy and claude_turns is not None:
            record_canary_event(self.graph, {
                "engine": "claude", "passed": True, "latency_ms": 1,
                "observed_at": time.time()})
        service = self.make_service(
            oracle_transports=transports, engines={"stub": SimpleNamespace()})
        return service, transports

    def new_idea(self, service):
        return service.new_idea(
            idea_text="Add an admin command", repo_root=self.repo.as_posix(),
            engine="codex")

    def quota_events(self):
        return [event.payload for event in
                self.graph.iter_events(kind="engine.quota")
                if event.payload.get("engine") == "codex"]

    def test_quota_refusal_falls_back_once_and_records_the_reason(self):
        service, transports = self.service(
            [usage_limit(self.reset_local)], [message_turn()])

        view = self.new_idea(service)

        fallback = view["planning_fallback"]
        self.assertEqual(fallback["engine"], "claude")
        self.assertEqual(fallback["requested_engine"], "codex")
        self.assertEqual(fallback["reset_at"], self.reset_iso)
        self.assertEqual(
            fallback["reason"],
            f"codex usage limit until {self.reset_iso}; planned with claude")
        conversation = self.graph.require(view["conversation_id"])
        self.assertEqual(conversation.payload["engine"], "claude")
        self.assertEqual(conversation.payload["planning_fallback"], fallback)
        self.assertEqual(conversation.payload["engine_mix"]["planning"], "claude")
        self.assertEqual(len(transports["claude"].prompts), 1)
        # The quota observation lands in the execution lineage routing reads.
        [event] = self.quota_events()
        self.assertEqual(event["state"], "exhausted")
        self.assertEqual(event["family"], "usage_exhausted")
        self.assertEqual(event["source"], "execution.stderr")
        capability = service.engine_capabilities()["codex"]
        self.assertEqual(capability["reason_code"], "quota_exhausted")
        self.assertFalse(capability["eligibility"]["automatic_routing"])

    def test_non_quota_failure_does_not_fall_back(self):
        failure = OracleError("oracle.turn_failed", {
            "exit": 1, "stderr": "connection reset by peer", "stream": ""})
        service, transports = self.service([failure], [message_turn()])

        with self.assertRaises(OracleError) as caught:
            self.new_idea(service)

        self.assertIs(caught.exception, failure)
        self.assertEqual(transports["claude"].prompts, [])
        self.assertEqual(self.quota_events(), [])

    def test_no_eligible_engine_is_a_typed_quota_error_with_reset(self):
        service, transports = self.service(
            [usage_limit(self.reset_local)], [message_turn()],
            claude_healthy=False)

        with self.assertRaises(OracleError) as caught:
            self.new_idea(service)

        error = caught.exception
        self.assertEqual(error.code, "oracle.quota_exhausted")
        self.assertIn(error.code, REFUSAL_CODES)
        self.assertEqual(error.detail["limited_engine"], "codex")
        self.assertEqual(error.detail["reset_at"], self.reset_iso)
        self.assertEqual(
            error.detail["reason"],
            f"codex usage limit until {self.reset_iso}; "
            "no eligible planning engine remains")
        self.assertIn(self.reset_iso, str(error))
        self.assertEqual(transports["claude"].prompts, [])
        self.assertEqual(len(self.quota_events()), 1)

    def test_fallback_is_attempted_only_once(self):
        service, transports = self.service(
            [usage_limit(self.reset_local)],
            [usage_limit(self.reset_local), message_turn()])

        with self.assertRaises(OracleError) as caught:
            self.new_idea(service)

        error = caught.exception
        self.assertEqual(error.code, "oracle.quota_exhausted")
        self.assertEqual(error.detail["limited_engine"], "claude")
        self.assertEqual(error.detail["attempted"], ["codex", "claude"])
        self.assertEqual(len(transports["claude"].prompts), 1)
        engines = {event.payload["engine"] for event in
                   self.graph.iter_events(kind="engine.quota")
                   if event.payload["state"] == "exhausted"}
        self.assertEqual(engines, {"codex", "claude"})


if __name__ == "__main__":
    unittest.main()
