import json
from pathlib import Path
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from agentos.backup import resolve_mirror
from agentos.doctor import diagnose
from agentos.graph import GraphError
from agentos.ids import ulid
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleTurn
from agentos.runner.adapter import StreamSummary
from agentos.runner.grok import GROK_USAGE_ABSENT, GrokAdapter
from agentos.runner.kimi import KIMI_USAGE_ABSENT, KimiAdapter
from agentos.runner.muse import MUSE_USAGE_ABSENT, MuseAdapter
from agentos.storage.graph import GraphStore
from agentos.usage import (
    REGISTERED_EXECUTION_ENGINES,
    RUN_USAGE_SCHEMA,
    UsageEnvelopeError,
    burn_report,
    lifetime_usage,
    mission_usage,
    normalize_run_usage_v2,
    validate_run_usage_v2,
)

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

try:
    from support import copy_repository_fixture
except ImportError:  # imported as tests.test_usage
    from tests.support import copy_repository_fixture


class OracleUsageTest(unittest.TestCase):
    def test_provider_price_and_model_are_observed_not_estimated(self):
        from agentos.usage import oracle_turn_usage
        turn = OracleTurn("claude", None, "ok", 12, '\n'.join([
            json.dumps({"type": "system", "subtype": "init", "model": "fixture-model"}),
            json.dumps({"type": "result", "total_cost_usd": 0.25, "result": "ok"})]))
        usage = oracle_turn_usage(turn)
        self.assertEqual(usage["cost_usd"], 0.25)
        self.assertEqual(usage["tokens"], 12)
        self.assertEqual(usage["effective_model"], "fixture-model")

    def test_unknown_and_invalid_prices_never_become_zero(self):
        from agentos.usage import oracle_turn_usage
        for cost in (None, True, -2, float("nan")):
            turn = OracleTurn("codex", None, "ok", None,
                json.dumps({"type": "turn.completed", "cost_usd": cost}))
            self.assertIsNone(oracle_turn_usage(turn)["cost_usd"])
        self.assertIsNone(oracle_turn_usage(None, engine="stub")["tokens"])


class UsageAdapter:
    engine_id = "test"

    def parse_stream(self, stdout_text):
        data = json.loads(stdout_text) if stdout_text else {}
        return StreamSummary(tokens=data.get("tokens"), cost_usd=data.get("cost"))


class UsageEnvelopeV2Tests(unittest.TestCase):
    def test_every_registered_engine_normalizes_through_one_contract(self):
        fixtures = {
            "codex": {"tokens": 30, "input_tokens": 20, "output_tokens": 10,
                      "reasoning_output_tokens": 4, "cost_usd": 0.03},
            "claude": {"tokens": 12, "cost_usd": 0.02},
            "kimi": {"input_tokens": 8, "output_tokens": 3,
                     "effective_model": "kimi-code/k3"},
            "muse": {"tokens": 9, "effective_model": "muse-spark-1.2"},
            "grok": {"tokens": 7, "cost_usd": 0.01,
                     "effective_model": "grok-4.6"},
            "hermes": {},
            "opencode": {"tokens": 5, "cost_usd": 0.004},
        }
        self.assertEqual(set(fixtures), set(REGISTERED_EXECUTION_ENGINES))
        for engine, provider_facts in fixtures.items():
            with self.subTest(engine=engine):
                raw = {"kind": "run.usage", "engine": engine,
                       **provider_facts}
                envelope = normalize_run_usage_v2(
                    raw, run_payload={"engine": engine, "model": f"{engine}-model"})
                self.assertEqual(envelope["schema"], RUN_USAGE_SCHEMA)
                self.assertEqual(validate_run_usage_v2(envelope), envelope)
                self.assertEqual(
                    envelope["raw_provider_facts"],
                    {key: value for key, value in raw.items()
                     if key not in {"kind", "engine"}},
                )
                for fact in envelope["tokens"].values():
                    if fact["status"] == "unknown":
                        self.assertIn("type", fact["reason"])

    def test_derived_total_keeps_raw_facts_and_states_basis(self):
        envelope = normalize_run_usage_v2({
            "engine": "kimi", "input_tokens": 10, "output_tokens": 4,
        }, run_payload={"engine": "kimi"})
        self.assertEqual(envelope["tokens"]["total"], {
            "status": "estimated", "value": 14,
            "basis": "sum:tokens.input+tokens.output",
        })
        self.assertNotIn("tokens", envelope["raw_provider_facts"])
        self.assertEqual(envelope["raw_provider_facts"]["input_tokens"], 10)

    def test_unparsed_unsupported_binary_and_zero_diff_are_distinct(self):
        unparsed = normalize_run_usage_v2({
            "engine": "grok", "usage_unparsed": "grok_usage_absent",
        })
        unsupported = normalize_run_usage_v2({"engine": "hermes"})
        binary = normalize_run_usage_v2(
            {"engine": "codex"}, reviewed_candidate={
                "status": "binary", "manifest_digest": "sha256:m",
                "head_commit": "head",
            })
        zero = normalize_run_usage_v2(
            {"engine": "codex"}, reviewed_candidate={
                "status": "zero_diff", "line_delta": 0,
                "manifest_digest": "sha256:z", "head_commit": "zero-head",
            })
        self.assertEqual(unparsed["tokens"]["total"]["reason"]["type"],
                         "unparsed")
        self.assertEqual(unsupported["tokens"]["total"]["reason"]["type"],
                         "unsupported")
        self.assertEqual(binary["reviewed_candidate"]["line_delta"]
                         ["reason"]["type"], "binary_candidate")
        self.assertEqual(zero["reviewed_candidate"]["line_delta"]
                         ["reason"]["type"], "zero_diff_candidate")

    def test_validation_rejects_unknown_without_typed_reason(self):
        envelope = normalize_run_usage_v2({"engine": "hermes"})
        envelope["tokens"]["total"] = {"status": "unknown", "value": None}
        with self.assertRaisesRegex(UsageEnvelopeError, "typed reason"):
            validate_run_usage_v2(envelope)


class PlanningTransport:
    engine_id = "test"

    def __init__(self):
        self.calls = 0

    def run_turn(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            message = json.dumps({
                "kind": "message", "text": "1. Which usage scope?",
                "mission": None})
            tokens = 11
        else:
            root = Path(kwargs["workdir"])
            message = json.dumps({
                "kind": "proposal", "text": "ready", "mission": {
                    "goal": "usage", "outcome": "done", "why": "needed",
                    "included_scope": ["ledger"], "excluded_scope": [],
                    "writable_paths": ["agentos"],
                    "verification_commands": [["python3", "-V"]],
                    "network": False,
                    "limits": {"timeout_seconds": 10, "max_files": 2,
                               "max_diff_lines": 20},
                    "delivery": {"title": "usage"},
                    "success_criteria": ["recorded"], "risks": [],
                }})
            tokens = 22
        return OracleTurn("test", "thread", message, tokens, "")


class UsageTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        self.adapter = UsageAdapter()
        self.service = self.make_service(engines={"test": self.adapter})
        # No backup mirror: the default resolves to this host's real mirror,
        # and the health report then hashes every file of its newest backup.
        self.no_mirror = resolve_mirror(env={}, home=self.root / "no-home")

    def _mission(self, conversation_id=None):
        """A Mission node plus a FAILED mission row, as the SQLite fixture
        inserted it. The native workflow reaches FAILED only through its
        transitions, so the row is recorded and then set directly."""
        from agentos.storage.workflow import creation_body, record_creation

        provenance = {"creator": "oracle"}
        if conversation_id:
            provenance["conversation"] = conversation_id
        mission = self.graph.put_node("Mission", {
            "goal": "g", "engine": "test", "repository": {},
        }, provenance, node_id=ulid())
        with self.database.transaction(self.scope) as conn:
            record_creation(conn, self.scope, self.project, creation_body(
                self.project, mission.id, "g",
                {"conversation_id": conversation_id, "decision_id": None}))
        self.set_row(mission.id, state="FAILED")
        return mission

    def set_row(self, mission_id, **columns):
        assignments = ",".join(f"{column}=%s" for column in columns)
        self.admin.execute(
            f"UPDATE agentos.missions SET {assignments} WHERE workspace_id=%s AND id=%s",
            (*columns.values(), self.scope.workspace, mission_id))

    def _run(self, mission, *, tokens=4321, cost=0.42):
        run_dir = self.root / "runs" / str(len(self.graph.nodes_of_type("Run")))
        run_dir.mkdir(parents=True)
        (run_dir / "stdout").write_text(
            json.dumps({"tokens": tokens, "cost": cost}), encoding="utf-8")
        run = self.graph.put_node(
            "Run", {"engine": "test", "run_dir": str(run_dir)},
            {"creator": "agentos"},
        )
        self.graph.put_edge(mission.id, run.id, "executed_as")
        return run

    def test_completed_run_records_usage_once(self):
        mission = self._mission()
        run = self._run(mission)
        threads = [threading.Thread(target=self.service._record_run_usage,
                                    args=(run,)) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        usage = [node for _, node in self.graph.neighbors(run.id, direction="out")
                 if node.payload.get("kind") == "run.usage"]
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0].payload["tokens"], 4321)
        self.assertEqual(usage[0].payload["cost_usd"], 0.42)

    def test_failure_or_cancellation_capture_is_best_effort(self):
        mission = self._mission()
        run = self._run(mission, tokens=None, cost=None)
        class Handle:
            def cancel(self):
                return {"status": "cancelled"}
            def kill_supervisor(self):  # pragma: no cover - fallback only
                pass
        self.service.registry.get = lambda run_id: Handle()
        self.service.registry.mark = lambda run_id, status: None
        self.set_row(mission.id, state="RUNNING", run_id=run.id)
        view = self.service.cancel(mission.id)
        self.assertEqual(view["state"], "CANCELLED")
        projected = mission_usage(self.graph, mission)
        self.assertIsNone(projected["runs"][0]["tokens"])
        self.assertEqual(projected["unknown_token_records"], 1)
        # A broken parser cannot obstruct the caller's terminal transition.
        self.adapter.parse_stream = lambda text: (_ for _ in ()).throw(ValueError())
        other = self._run(mission, tokens=1, cost=1)
        self.assertIsNotNone(self.service._record_run_usage(other))

    def test_usage_recording_failure_writes_degraded_marker_and_does_not_raise(self):
        """A first-attempt _record_run_usage failure is fire-once — no other
        path retries it — so a swallowed failure would permanently and
        silently undercount the scoreboard. It must leave a
        run.usage.degraded marker instead (2026-08-03 silent-except
        inventory, class c)."""
        mission = self._mission()
        run = self._run(mission)
        # The native service writes run.usage through the transaction's
        # GraphStore, so the failure is injected there.
        real_put_node = GraphStore.put_node

        def flaky_put_node(store, node_type, payload, provenance=None, **kwargs):
            if node_type == "Event" and payload.get("kind") == "run.usage":
                raise RuntimeError("simulated usage storage failure")
            return real_put_node(store, node_type, payload, provenance, **kwargs)

        with patch.object(GraphStore, "put_node", autospec=True, side_effect=flaky_put_node):
            result = self.service._record_run_usage(run)

        self.assertIsNone(result)
        usage = [node for _, node in self.graph.neighbors(run.id, direction="out")
                 if node.payload.get("kind") == "run.usage"]
        self.assertEqual(usage, [])
        markers = [node for _, node in self.graph.neighbors(run.id, direction="out")
                   if node.payload.get("kind") == "run.usage.degraded"]
        self.assertEqual(len(markers), 1)
        self.assertIn("simulated usage storage failure",
                      markers[0].payload["reason"])
        self.assertEqual(markers[0].payload["error_type"], "RuntimeError")

    def test_retry_aggregation_preserves_zero_and_unknown(self):
        mission = self._mission()
        first = self._run(mission, tokens=4321, cost=0.42)
        second = self._run(mission, tokens=0, cost=0)
        third = self._run(mission, tokens=None, cost=None)
        for run in (first, second, third):
            self.service._record_run_usage(run)
        usage = mission_usage(self.graph, mission)
        self.assertEqual(len(usage["runs"]), 3)
        self.assertEqual(usage["observed_tokens"], 4321)
        self.assertAlmostEqual(usage["observed_cost_usd"], 0.42)
        self.assertEqual(usage["unknown_token_records"], 1)
        self.assertFalse(usage["complete"])

    def test_superseding_correction_replaces_initial_observation(self):
        mission = self._mission()
        run = self._run(mission, tokens=1, cost=1)
        original = self.service._record_run_usage(run)
        correction = self.graph.put_node("Event", {
            "kind": "run.usage", "engine": "test", "tokens": 9,
            "cost_usd": 2.5,
        }, {"creator": "operator"})
        self.graph.put_edge(correction.id, original.id, "supersedes")
        projected = mission_usage(self.graph, mission)
        self.assertEqual(projected["observed_tokens"], 9)
        self.assertEqual(projected["observed_cost_usd"], 2.5)
        self.assertEqual(lifetime_usage(self.graph)["observed_tokens"], 9)

    def test_oracle_tokens_survive_revision_without_double_counting(self):
        transport = PlanningTransport()
        planner = Planner(self.graph, {"test": transport})
        repository = self.root / "usage-repository"
        copy_repository_fixture(repository)
        first = planner.start(idea_text="idea", repo_root=str(repository),
                              engine="test")
        second = planner.reply(conversation_id=first["conversation_id"],
                               user_message="answer")
        head = self.graph.require(second["conversation_id"])
        oracle_turns = [turn for turn in head.payload["turns"]
                        if turn["role"] == "oracle"]
        self.assertEqual([turn["tokens"] for turn in oracle_turns], [11, 22])
        self.assertEqual([turn["usage"]["tokens"] for turn in oracle_turns], [11, 22])
        self.assertTrue(all(turn["usage"]["cost_usd"] is None for turn in oracle_turns))
        usage = mission_usage(self.graph, self.graph.require(second["mission_id"]))
        self.assertEqual(usage["observed_tokens"], 33)
        self.assertEqual(lifetime_usage(self.graph)["observed_tokens"], 33)

    def test_service_show_and_doctor_use_graph_projection(self):
        conversation = self.graph.put_node("Conversation", {
            "engine": "test", "turns": [
                {"role": "oracle", "tokens": None},
            ],
        }, {"creator": "oracle"})
        mission = self._mission(conversation.id)
        run = self._run(mission, tokens=7, cost=0.0)
        self.service._record_run_usage(run)
        self.set_row(mission.id, run_id=run.id)
        view = self.service.show(mission.id)
        self.assertEqual(view["usage"]["observed_tokens"], 7)
        self.assertEqual(view["usage"]["unknown_token_records"], 1)
        doctor = diagnose(self.graph, mirror=self.no_mirror)
        report = doctor["lifetime_usage"]
        self.assertEqual(report["observed_tokens"], 7)
        self.assertEqual(report["observed_cost_usd"], 0.0)
        self.assertEqual(report["unknown_token_records"], 1)
        self.assertEqual(
            doctor["usage"]["engines"]["test"]["all_time"]["observed_tokens"], 7)

    def test_burn_report_tolerates_bad_fields_and_uses_created_at(self):
        fixed_now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        # The native store refuses a NaN cost outright (see the next test),
        # so a negative cost stands in for the unusable one.
        with patch("agentos.storage.graph.utc_now", return_value="2026-07-18T10:00:00+00:00"):
            self.graph.put_node("Event", {
                "kind": "run.usage", "engine": None, "at": "not-a-time",
                "tokens": "12", "cost_usd": -1,
            }, {"creator": "test"})
        self.graph.put_node("Event", {
            "kind": "run.usage", "engine": [], "tokens": True,
            "cost_usd": 0,
        }, {"creator": "test"})
        with patch("agentos.usage.datetime", FixedDateTime):
            unknown = burn_report(self.graph)["engines"]["unknown"]
        self.assertEqual(unknown["all_time"]["record_count"], 2)
        self.assertEqual(unknown["all_time"]["observed_tokens"], 0)
        self.assertEqual(unknown["all_time"]["observed_cost_usd"], 0.0)
        self.assertEqual(unknown["all_time"]["unknown_cost_records"], 1)
        self.assertGreaterEqual(unknown["last_5_hours"]["record_count"], 1)

    def test_non_finite_numbers_are_refused_when_written(self):
        # PostgreSQL JSON cannot read NaN or Infinity back, so a stored one
        # would break every Event scan. The write is refused instead.
        before = len(self.graph.nodes_of_type("Event"))
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(GraphError) as caught:
                    self.graph.put_node("Event", {
                        "kind": "run.usage", "engine": "test",
                        "tokens": 1, "cost_usd": value,
                    }, {"creator": "test"})
                self.assertEqual(caught.exception.code, "graph.payload_not_finite")
                with self.assertRaises(GraphError):
                    self.graph.put_node("Event", {"kind": "run.usage", "nested": [{"v": value}]},
                                        {"creator": "test"})
                with self.assertRaises(GraphError):
                    self.graph.put_node("Event", {"kind": "run.usage"},
                                        {"creator": "test", "weight": value})
        self.assertEqual(len(self.graph.nodes_of_type("Event")), before)
        json.dumps(burn_report(self.graph), allow_nan=False)

    def test_a_nul_character_is_replaced_when_written(self):
        # PostgreSQL JSON cannot hold U+0000. A test printed a NUL byte, the
        # output was stored, and every database read of that run's records
        # failed (2026-11-29).
        from agentos.storage.journal import append
        run = self._run(self._mission(), tokens=None, cost=None)
        event = self.graph.put_node("Event", {
            "kind": "verification.command.result",
            "terminal": {"stdout_tail": "ok\x00", "ke\x00y": ["a\x00b"]},
        }, {"creator": "te\x00st"})
        self.graph.put_edge(run.id, event.id, "produced")
        found = self.graph.produced_events(run.id, kind="verification.command.result")
        self.assertEqual([node.id for node in found], [event.id])
        self.assertEqual(found[0].payload["terminal"],
                         {"stdout_tail": "ok\ufffd", "ke\ufffdy": ["a\ufffdb"]})
        self.assertEqual(found[0].provenance["creator"], "te\ufffdst")
        # The six characters backslash-u-0-0-0-0 are text, not a NUL.
        literal = self.graph.put_node("Event", {"kind": "note", "text": "\\u0000"},
                                      {"creator": "test"})
        self.assertEqual(self.graph.get(literal.id).payload["text"], "\\u0000")
        with self.graph.database.transaction(self.graph.scope) as conn:
            position = append(conn, self.graph.scope, self.graph.project, stream="test:nul",
                              version=0, kind="test.nul", payload={"tail": "ok\x00"})
            row = conn.execute(
                "SELECT convert_from(body,'UTF8')::jsonb #>> '{payload,tail}' AS tail FROM journal "
                "WHERE workspace_id=%s AND position=%s",
                (self.graph.scope.workspace, position)).fetchone()
        self.assertEqual(row["tail"], "ok\ufffd")

    def test_a_record_stored_with_a_nul_character_stays_readable(self):
        # Records stored before the replacement keep their bytes. One such
        # Event made every Event read in its project fail, so the project
        # could not be opened (2026-11-29). Its query document now holds
        # U+FFFD, and the indexed read serves it.
        from unittest import mock
        from agentos.storage.query_documents import available
        with mock.patch("agentos.storage.graph.without_nul", lambda value: value):
            event = self.graph.put_node("Event", {
                "kind": "verification.command.result",
                "terminal": {"stdout_tail": "ok\x00\x00", "text": "\\u0000", "path": "a\\\\\x00"},
            }, {"creator": "te\x00st"})
        stored = self.graph.get(event.id)
        self.assertEqual(stored.payload["terminal"]["stdout_tail"], "ok\x00\x00")
        self.assertEqual(stored.provenance["creator"], "te\x00st")
        self.assertTrue(self.graph.verify_integrity()["healthy"])
        with self.graph.database.transaction(self.graph.scope) as conn:
            self.assertTrue(available(conn, self.graph.scope, self.graph.project, "Event"))
            row = conn.execute(
                "SELECT query_payload->'terminal' AS terminal,query_provenance->>'creator' AS creator "
                "FROM graph_nodes WHERE workspace_id=%s AND id=%s",
                (self.graph.scope.workspace, event.id)).fetchone()
        # The text backslash-u-0-0-0-0 is not a NUL and stays as written.
        self.assertEqual(row["terminal"], {"stdout_tail": "ok\ufffd\ufffd", "text": "\\u0000",
                                           "path": "a\\\\\ufffd"})
        self.assertEqual(row["creator"], "te\ufffdst")
        found = list(self.graph.iter_events(kind="verification.command.result"))
        self.assertEqual([node.id for node in found], [event.id])

    def test_all_usage_summaries_share_strict_observation_validity(self):
        cases = (
            ("none", None, False),
            ("zero", 0, True),
            ("boolean", True, False),
            ("string", "1", False),
            ("negative", -1, False),
        )
        mission = self._mission()
        expected_by_run = {}
        for label, value, valid in cases:
            with self.subTest(label=label):
                run = self._run(mission, tokens=None, cost=None)
                event = self.graph.put_node("Event", {
                    "kind": "run.usage", "engine": "test",
                    "tokens": value, "cost_usd": value,
                }, {"creator": "test"})
                self.graph.put_edge(run.id, event.id, "produced")
                expected_by_run[run.id] = (0, 0.0) if valid else (None, None)
        # NaN and infinity never reach the store on native.
        for value in (float("nan"), float("inf")):
            with self.assertRaises(GraphError):
                self.graph.put_node("Event", {
                    "kind": "run.usage", "engine": "test",
                    "tokens": value, "cost_usd": value,
                }, {"creator": "test"})

        mission_report = mission_usage(self.graph, mission)
        lifetime_report = lifetime_usage(self.graph)
        burn = burn_report(self.graph)["engines"]["test"]["all_time"]
        for report in (mission_report, lifetime_report):
            by_run = {source["run_id"]: source for source in report["runs"]}
            for run_id, (tokens, cost) in expected_by_run.items():
                self.assertEqual(by_run[run_id]["tokens"], tokens)
                self.assertEqual(by_run[run_id]["cost_usd"], cost)
            self.assertEqual(report["observed_tokens"], 0)
            self.assertEqual(report["observed_cost_usd"], 0.0)
            self.assertEqual(report["unknown_token_records"], 4)
            self.assertEqual(report["unknown_cost_records"], 4)
            self.assertFalse(report["complete"])
            json.dumps(report, allow_nan=False)
        self.assertEqual(burn["record_count"], len(cases))
        self.assertEqual(burn["observed_tokens"], 0)
        self.assertEqual(burn["observed_cost_usd"], 0.0)
        self.assertEqual(burn["unknown_token_records"], 4)
        self.assertEqual(burn["unknown_cost_records"], 4)
        json.dumps(burn_report(self.graph), allow_nan=False)

    def test_doctor_contains_burn_report_failure(self):
        # The native doctor reads burn_report from agentos.usage.
        with patch("agentos.usage.burn_report", side_effect=RuntimeError("broken")):
            report = diagnose(self.graph, mirror=self.no_mirror)
        self.assertEqual(report["usage"], {})
        self.assertIn("chain", report)
        self.assertIn("graph_db", report)

    def test_empty_lifetime_ledger_is_unknown(self):
        usage = lifetime_usage(self.graph)
        self.assertIsNone(usage["observed_tokens"])
        self.assertIsNone(usage["observed_cost_usd"])
        self.assertFalse(usage["complete"])

    def test_burn_report_groups_all_events_and_inclusive_windows(self):
        fixed_now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        def event(engine, at, tokens, cost):
            return self.graph.put_node("Event", {
                "kind": "run.usage", "engine": engine, "at": at,
                "tokens": tokens, "cost_usd": cost,
            }, {"creator": "test"})

        event("codex", "2026-07-18T07:00:00+00:00", 10, 0.25)
        event("codex", "2026-07-18T06:59:59+00:00", 20, 0.5)
        event("codex", "2026-07-11T12:00:00Z", 30, 0.75)
        event("codex", "2026-07-11T11:59:59Z", 40, 1.0)
        event("claude", "2026-07-18T11:00:00Z", 5, None)
        self.graph.put_node("Event", {"kind": "other", "engine": "codex"},
                            {"creator": "test"})

        with patch("agentos.usage.datetime", FixedDateTime):
            report = burn_report(self.graph)["engines"]
        self.assertEqual(report["codex"]["all_time"]["record_count"], 4)
        self.assertEqual(report["codex"]["all_time"]["observed_tokens"], 100)
        self.assertEqual(report["codex"]["last_5_hours"]["record_count"], 1)
        self.assertEqual(report["codex"]["last_7_days"]["record_count"], 3)
        self.assertEqual(report["claude"]["last_5_hours"]["unknown_cost_records"], 1)

    def test_system_static_surface_has_table_and_collapsed_raw_report(self):
        web = Path(__file__).parents[1] / "agentos" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        css = (web / "style.css").read_text(encoding="utf-8")
        self.assertIn('id="burn-report"', html)
        self.assertIn("<details class=\"doctor-details\">", html)
        self.assertNotIn("<details class=\"doctor-details\" open", html)
        self.assertIn("renderBurnReport(report.usage)", js)
        self.assertIn('class="burn-table"', js)
        self.assertIn("overflow-x:auto", css)


class EngineUsageEvidenceTests(NativeGraphCase):
    """Service-level run.usage regression for the routing-ledger evidence
    (effective model + usage_unparsed reason) added to Kimi, Muse, and Grok.
    Claude/Codex/OpenCode leave both fields unset — the same UsageAdapter
    test double used by the rest of this module proves that."""

    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        self.service = self.make_service(
            engines={
                "kimi": KimiAdapter(executable=Path("/tmp/fake/kimi")),
                "muse": MuseAdapter(executable=Path("/tmp/fake/muse")),
                "grok": GrokAdapter(executable=Path("/tmp/fake/grok")),
                "codex": UsageAdapter(),
            },
        )

    def _run(self, *, engine, stdout_text, effective_model=None):
        run_dir = self.root / "runs" / str(len(self.graph.nodes_of_type("Run")))
        run_dir.mkdir(parents=True)
        (run_dir / "stdout").write_text(stdout_text, encoding="utf-8")
        payload = {"engine": engine, "run_dir": str(run_dir)}
        if effective_model is not None:
            payload["effective_model"] = effective_model
        return self.graph.put_node("Run", payload, {"creator": "test"})

    def test_kimi_usage_event_names_effective_model_and_split_tokens(self):
        stream = json.dumps({
            "type": "result", "session_id": "sess-k",
            "usage": {"input_tokens": 120, "output_tokens": 34, "total_tokens": 154},
        })
        run = self._run(engine="kimi", stdout_text=stream,
                        effective_model="kimi-code/kimi-for-coding")
        event = self.service._record_run_usage(run)
        self.assertEqual(event.payload["effective_model"], "kimi-code/kimi-for-coding")
        self.assertEqual(event.payload["tokens"], 154)
        self.assertEqual(event.payload["input_tokens"], 120)
        self.assertEqual(event.payload["output_tokens"], 34)
        self.assertIsNone(event.payload["usage_unparsed"])

    def test_kimi_usage_event_records_unparsed_reason_not_null_silence(self):
        run = self._run(engine="kimi", stdout_text=json.dumps({"type": "result"}),
                        effective_model="kimi-code/k3")
        event = self.service._record_run_usage(run)
        self.assertIsNone(event.payload["tokens"])
        self.assertEqual(event.payload["usage_unparsed"], KIMI_USAGE_ABSENT)
        self.assertEqual(event.payload["effective_model"], "kimi-code/k3")

    def test_kimi_usage_event_zero_tokens_stay_a_valid_observation(self):
        stream = json.dumps({"type": "result", "usage": {"total_tokens": 0}})
        run = self._run(engine="kimi", stdout_text=stream,
                        effective_model="kimi-code/k3")
        event = self.service._record_run_usage(run)
        self.assertEqual(event.payload["tokens"], 0)
        self.assertIsNone(event.payload["usage_unparsed"])

    def test_muse_usage_event_names_effective_model_and_split_tokens(self):
        stream = json.dumps({
            "payload_type": "run.terminal.completed",
            "stream": {"kind": "session", "id": "sess-m"},
            "payload": {
                "kind": "run_terminal", "terminal": "completed", "text": "ok",
                "usage": {"input_tokens": 40, "output_tokens": 12, "total_tokens": 52},
            },
        })
        run = self._run(engine="muse", stdout_text=stream,
                        effective_model="muse-spark-1.2")
        event = self.service._record_run_usage(run)
        self.assertEqual(event.payload["effective_model"], "muse-spark-1.2")
        self.assertEqual(event.payload["tokens"], 52)
        self.assertEqual(event.payload["input_tokens"], 40)
        self.assertEqual(event.payload["output_tokens"], 12)
        self.assertIsNone(event.payload["usage_unparsed"])

    def test_muse_usage_event_records_unparsed_reason_not_null_silence(self):
        stream = json.dumps({
            "payload_type": "run.terminal.completed",
            "stream": {"kind": "session", "id": "sess-m2"},
            "payload": {"kind": "run_terminal", "terminal": "completed", "text": "ok"},
        })
        run = self._run(engine="muse", stdout_text=stream,
                        effective_model="muse-spark-1.2")
        event = self.service._record_run_usage(run)
        self.assertIsNone(event.payload["tokens"])
        self.assertEqual(event.payload["usage_unparsed"], MUSE_USAGE_ABSENT)

    def test_grok_usage_event_names_effective_model_tokens_and_cost(self):
        stream = json.dumps({
            "type": "end", "sessionId": "sess-g",
            "usage": {"input_tokens": 6876, "output_tokens": 29, "total_tokens": 16761},
            "total_cost_usd": 0.042,
        })
        run = self._run(engine="grok", stdout_text=stream, effective_model="grok-4.6")
        event = self.service._record_run_usage(run)
        self.assertEqual(event.payload["effective_model"], "grok-4.6")
        self.assertEqual(event.payload["tokens"], 16761)
        self.assertEqual(event.payload["input_tokens"], 6876)
        self.assertEqual(event.payload["output_tokens"], 29)
        self.assertEqual(event.payload["cost_usd"], 0.042)
        self.assertIsNone(event.payload["usage_unparsed"])

    def test_grok_usage_event_records_unparsed_reason_without_inventing_zero(self):
        run = self._run(engine="grok", stdout_text=json.dumps({"type": "end"}),
                        effective_model="grok-4.6")
        event = self.service._record_run_usage(run)
        self.assertIsNone(event.payload["tokens"])
        self.assertIsNone(event.payload["cost_usd"])
        self.assertEqual(event.payload["usage_unparsed"], GROK_USAGE_ABSENT)

    def test_non_target_engine_usage_event_leaves_new_fields_unset(self):
        # Claude/Codex/OpenCode: no effective_model is stamped onto the Run
        # at launch, and their adapters never set usage_unparsed, so both
        # new fields stay None even though tokens/cost still parse fine.
        run = self._run(engine="codex", stdout_text=json.dumps(
            {"tokens": 9, "cost": None}))
        event = self.service._record_run_usage(run)
        self.assertEqual(event.payload["tokens"], 9)
        self.assertIsNone(event.payload["effective_model"])
        self.assertIsNone(event.payload["usage_unparsed"])


if __name__ == "__main__":
    unittest.main()
