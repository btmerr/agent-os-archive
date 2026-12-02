"""Socket-free readiness proof over recorded observations and fixture clocks."""

from contextlib import ExitStack, nullcontext
from dataclasses import replace
import json
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agentos import engine_health as health
from agentos.server import _canary_dependency, readiness_projection
from agentos.storage import node_reads
from agentos.storage.project_graph import ProjectGraph
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ReadinessTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.stack = self.enterContext(ExitStack())
        self.addCleanup(health.clear_canary_cache, self.graph)
        self.now = 1_000_000.0
        self.stack.enter_context(patch("agentos.engine_health.time.time", lambda: self.now))
        # The runtime pool state is a fixture value; the tests below vary it.
        self.stack.enter_context(patch("agentos.storage.runtime_health.state",
                                       return_value=("ready", 1, 1)))
        self.service = SimpleNamespace(graph=self.graph, state_root=self.root,
            engines={"codex": object()}, startup_canaries_ready=True)

    def record(self, *, engine="codex", passed=True, observed=None, **extra):
        # Fixture append bypasses the process cache, like a separate worker.
        return self.graph.put_node("Event", {
            "kind": health.CANARY_EVENT_KIND, "engine": engine, "passed": passed,
            "observed_at": self.now if observed is None else observed,
            "latency_ms": 7, **extra,
        }, {"creator": "readiness-fixture"})

    def cache(self, mode):
        health.clear_canary_cache(self.graph)
        if mode == "expired":
            health.hydrate_canary_cache(self.graph, now=self.now - 6)
        elif mode == "empty":
            key = health._cache_key(self.graph)
            health._canary_cache[key] = {}
            health._canary_hydrated.add(key)
            health._canary_hydrated_at[key] = self.now

    def readiness(self, **options):
        return readiness_projection(self.service, **{
            "build": {"exact": True}, "policy": {"status": "ready"},
            "canaries": _canary_dependency(self.service), **options,
        })

    def forbid_side_effects(self):
        for target, names in (
            (self.graph, ("events_matching", "iter_type", "iter_events", "put_node")),
            (health, ("run_engine_canary", "probe_engine", "record_canary_event",
                      "hydrate_canary_cache", "refresh_readiness_canaries")),
        ):
            for name in names:
                self.stack.enter_context(patch.object(target, name,
                    side_effect=AssertionError(f"readiness called {name}")))

    def test_fly_hosted_engines_count_from_their_host_state(self):
        # The core has no local canaries: readiness said 0 healthy engines
        # while its Fly workers ran missions (2026-10-14).
        remote = SimpleNamespace(remote_only=True)
        self.service.engines = {"claude": remote, "kimi": remote, "hermes": remote}
        states = {"claude": ("available", "fly_host_available"), "kimi": ("unhealthy", "fly_host_parked"),
                  "hermes": ("available", "fly_host_available")}
        with patch("agentos.runner.fly_exec.remote_only_states", return_value=states) as observed:
            canaries = _canary_dependency(self.service)
        observed.assert_called_once()
        self.assertEqual((canaries["status"], canaries["configured"], canaries["healthy_execution_engines"]),
                         ("degraded", 2, 1))
        self.assertEqual({row["engine"]: row["state"] for row in canaries["engines"]},
                         {"claude": "healthy", "kimi": "unhealthy"}, "hermes has no canary")
        # Host state does not wait for worker startup: a release watcher reads
        # this route and restores the image when readiness stays down.
        self.service.startup_canaries_ready = False
        with patch("agentos.runner.fly_exec.remote_only_states", return_value=states):
            self.assertEqual(_canary_dependency(self.service)["healthy_execution_engines"], 1)
            self.service.engines["codex"] = object()  # a local canary engine still waits
            self.assertEqual(_canary_dependency(self.service)["status"], "starting")

    def test_passing_durable_fallback_for_cold_empty_and_expired_cache(self):
        event = self.record()
        for mode in ("cold", "empty", "expired"):
            with self.subTest(mode=mode):
                self.cache(mode)
                key = health._cache_key(self.graph)
                before = health._canary_hydrated_at.get(key)
                result = self.readiness()
                row = result["engine_canaries"][0]
                self.assertEqual((row["state"], row["cache_state"]), ("healthy", "stale"))
                self.assertEqual(row["observed_at"], event.payload["observed_at"])
                self.assertEqual(result["healthy_execution_engines"], 1)
                self.assertEqual(result["status"], "ready")
                self.assertEqual(health._canary_hydrated_at.get(key), before)

    def test_remote_availability_does_not_refresh_an_expired_provider_canary(self):
        self.service.engines = {"codex": SimpleNamespace(remote_only=True)}
        observed = self.now - health.CANARY_MAX_AGE_SECONDS - 1
        self.record(observed=observed)
        health.hydrate_canary_cache(self.graph, now=self.now)
        self.forbid_side_effects()
        with patch("agentos.runner.fly_exec.remote_only_states", return_value={
                "codex": ("available", "fly_host_available")}):
            result = self.readiness()
        row = result["engine_canaries"][0]
        self.assertEqual((result["status"], result["healthy_execution_engines"]), ("ready", 1))
        self.assertEqual((row["state"], row["passed"]), ("healthy", True))
        self.assertEqual(row["readiness_source"], "fly_host_registry")
        self.assertEqual(row["availability_state"], "available")
        self.assertEqual(row["availability_observed_at"], self.now)
        self.assertIsNone(row["observed_at"])
        self.assertIsNone(row["latency_ms"])
        self.assertEqual(row["cache_state"], "not_applicable")
        provider = row["canary_observation"]
        self.assertEqual((provider["state"], provider["passed"]), ("unobserved", False))
        self.assertEqual(provider["observed_at"], observed)

    def test_expired_rows_reduce_a_positive_dependency_count(self):
        row = {"engine": "codex", "state": "healthy", "passed": True,
               "observed_at": self.now - health.CANARY_MAX_AGE_SECONDS, "latency_ms": 1}
        result = self.readiness(canaries={"status": "healthy", "healthy_execution_engines": 1,
                                        "engines": [row]})
        self.assertEqual(result["status"], "not_ready")
        self.assertEqual(result["healthy_execution_engines"], 0)
        self.assertEqual(result["critical_dependencies"]["engine_canaries"], "degraded")
        self.assertEqual(result["engine_canaries"][0]["state"], "unobserved")

    def test_configured_remote_engine_without_runtime_availability_is_not_ready(self):
        self.service.engines = {"codex": SimpleNamespace(remote_only=True)}
        for states in ({}, RuntimeError("registry unavailable")):
            with self.subTest(states=states), patch(
                    "agentos.runner.fly_exec.remote_only_states",
                    **({"side_effect": states} if isinstance(states, Exception)
                       else {"return_value": states})):
                result = self.readiness()
            self.assertEqual((result["status"], result["healthy_execution_engines"]),
                             ("not_ready", 0))
            self.assertFalse(result["engine_canaries"][0]["passed"])

    def test_projection_cannot_upgrade_a_smaller_dependency_count(self):
        row = {"engine": "codex", "state": "healthy", "passed": True,
               "observed_at": self.now, "latency_ms": 1}
        result = self.readiness(canaries={"status": "healthy", "healthy_execution_engines": 0,
                                        "engines": [row]})
        self.assertEqual(result["status"], "not_ready")
        self.assertEqual(result["healthy_execution_engines"], sum(
            item["state"] == "healthy" and item["passed"] is True
            for item in result["engine_canaries"]))

    def test_missing_or_expired_availability_cannot_use_a_fresh_provider_pass(self):
        provider = {"engine": "codex", "state": "healthy", "passed": True,
                    "observed_at": self.now, "latency_ms": 1}
        cases = [(value, "available") for value in (
            None, self.now - health.CANARY_CACHE_REFRESH_SECONDS, self.now + 1,
            float("nan"), "invalid")]
        cases.extend((self.now, value) for value in (None, "unavailable", "unhealthy"))
        for observed, state in cases:
            with self.subTest(observed=observed, state=state):
                row = {**provider, "readiness_source": "fly_host_registry",
                       "availability_observed_at": observed, "availability_state": state,
                       "canary_observation": provider}
                result = self.readiness(canaries={"status": "healthy", "healthy_execution_engines": 1,
                                                "engines": [row]})
                self.assertEqual((result["status"], result["healthy_execution_engines"]), ("not_ready", 0))
                self.assertIsNone(result["engine_canaries"][0]["observed_at"])
                self.assertTrue(result["engine_canaries"][0]["canary_observation"]["passed"])

    def test_newest_failure_wins_over_pass_and_stale_cached_pass(self):
        self.record()
        for mode in ("cold", "expired"):
            with self.subTest(mode=mode):
                self.cache(mode)
                failure = self.record(passed=False, failure_kind="timeout",
                    error="canary timed out token=hidden-value")
                result = self.readiness()
                row = result["engine_canaries"][0]
                self.assertEqual((row["state"], row["cache_state"]), ("unhealthy", "stale"))
                self.assertEqual(row["failure_kind"], "timeout")
                self.assertEqual(row["observed_at"], failure.payload["observed_at"])
                self.assertIn("timed out", row["error"])
                self.assertNotIn("hidden-value", json.dumps(result))
                self.assertEqual(result["status"], "not_ready")
                self.assertEqual(result["healthy_execution_engines"], 0)
                self.record()  # The next expired-cache case starts with a pass.

    def test_missing_expired_future_and_invalid_newest_are_unobserved(self):
        cases = (None, self.now - health.CANARY_MAX_AGE_SECONDS,
                 self.now + 1, float("nan"), "invalid")
        latest = node_reads.latest_canaries

        def nan_on_read(graph):
            # PostgreSQL JSON has no NaN, so the fixture stores a marker and
            # the decoder reads NaN in its place.
            return [replace(event, payload={**event.payload, "observed_at": float("nan")})
                    if event.payload.get("observed_at") == "fixture-nan" else event
                    for event in latest(graph)]

        for observed in cases:
            with self.subTest(observed=observed), patch.object(node_reads, "latest_canaries", nan_on_read):
                if observed is not None:
                    self.record()
                    nan = isinstance(observed, float) and math.isnan(observed)
                    self.record(observed="fixture-nan" if nan else observed,
                                passed=False, failure_kind="timeout")
                for mode in ("cold", "expired"):
                    self.cache(mode)
                    row = self.readiness()["engine_canaries"][0]
                    self.assertEqual(row["state"], "unobserved")
                    self.assertEqual(row["failure_kind"], "unobserved")
                    self.assertEqual(row["cache_state"], "stale")
                    self.assertIn("no fresh canary observation is available", row["error"])

    def test_failed_canary_without_error_text_is_not_reported_as_missing(self):
        for extra in ({}, {"failure_kind": "parser"}):
            with self.subTest(extra=extra):
                self.record(passed=False, **extra)
                row = self.readiness()["engine_canaries"][0]
                self.assertEqual(row["state"], "unhealthy")
                self.assertEqual(row["error"], "canary failed")
                self.assertEqual(row["failure_kind"], extra.get("failure_kind", "unknown"))

    def test_handler_returns_recorded_health_without_a_socket(self):
        from agentos.server import _get_readiness
        request = Mock()
        deps = SimpleNamespace(served_build={"exact": True})
        with patch("agentos.server._route_deps", return_value=deps), patch(
                "agentos.server.policy_identity", return_value={"status": "ready"}):
            for passed, status in ((True, 200), (False, 503)):
                self.record(passed=passed, failure_kind="timeout", error="canary timed out")
                _get_readiness(request, self.service, None, None)
                call = request._send_json.call_args
                self.assertEqual(call.kwargs["status"], status)
                self.assertEqual(call.args[0]["engine_canaries"][0]["cache_state"], "stale")

    def test_fallback_is_bounded_read_only_and_does_not_extend_freshness(self):
        self.record(observed=self.now - health.CANARY_MAX_AGE_SECONDS + 1)
        self.forbid_side_effects()
        # The native store seeks the newest canary Event of every engine in
        # one lookup, bounded to one row per engine.
        with patch.object(node_reads, "latest_canaries", wraps=node_reads.latest_canaries) as lookup:
            self.assertEqual(self.readiness()["status"], "ready")
        lookup.assert_called_once_with(self.graph)
        self.now += 1
        self.assertEqual(self.readiness()["engine_canaries"][0]["state"], "unobserved")
        self.assertNotIn(health._cache_key(self.graph), health._canary_hydrated_at)

    def test_fresh_populated_cache_keeps_fast_path(self):
        self.record()
        health.hydrate_canary_cache(self.graph, now=self.now)
        self.record(passed=False, failure_kind="parser")
        self.forbid_side_effects()
        with patch.object(node_reads, "latest_canaries", side_effect=AssertionError("durable read")):
            result = self.readiness()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["engine_canaries"][0]["cache_state"], "fresh")
        self.now += health.CANARY_CACHE_REFRESH_SECONDS
        self.assertEqual(self.readiness()["engine_canaries"][0]["failure_kind"], "parser")

    def test_partial_health_and_only_configured_canary_engines_count(self):
        self.record(engine="claude")
        self.record(passed=False, failure_kind="parser", error="canary parser failed")
        self.assertEqual(self.readiness()["status"], "not_ready")
        self.service.engines.update(claude=object(), hermes=object(), stub=object())
        result = self.readiness()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["healthy_execution_engines"], 1)
        self.assertEqual({row["engine"] for row in result["engine_canaries"]}, {"codex", "claude"})

    def test_fixture_clock_includes_fallback_in_latency_budget(self):
        self.record()
        self.forbid_side_effects()
        ticks = [50.0]
        latest = node_reads.latest_canaries

        def timed_lookup(*args, **kwargs):
            ticks[0] += 0.005 * len(health.CANARY_ENGINE_IDS)
            return latest(*args, **kwargs)

        # One native lookup reads every engine; it costs 5 ms per engine here.
        with patch.object(node_reads, "latest_canaries", side_effect=timed_lookup), patch(
                "agentos.server.time.perf_counter", side_effect=lambda: ticks[0]):
            result = self.readiness(started_at=50.0)
            self.assertLessEqual(result["elapsed_ms"], 100)
            self.assertEqual(result["elapsed_ms"], 5 * len(health.CANARY_ENGINE_IDS))
            self.assertEqual(result["latency_slo"], "met")
            self.assertEqual(result["status"], "ready")
            ticks[0] = 50.101
            self.assertEqual(self.readiness(started_at=50.0)["status"], "not_ready")

    def test_other_readiness_conditions_stay_fail_closed(self):
        self.record()
        for options in ({"build": {"exact": False}}, {"policy": {"status": "unavailable"}}):
            with self.subTest(options=options):
                self.assertEqual(self.readiness(**options)["status"], "not_ready")
        with patch("agentos.storage.runtime_health.state", return_value=("busy", None, 1)):
            self.assertEqual(self.readiness()["status"], "not_ready")
        self.service.startup_canaries_ready = False
        self.assertEqual(self.readiness()["status"], "not_ready")
        self.service.engines = {}
        self.assertEqual(self.readiness()["status"], "ready")

    def test_native_scoped_indexed_lookup_across_cache_identities_and_revocation(self):
        from psycopg.rows import dict_row

        event = self.record()
        with self.admin.cursor(row_factory=dict_row) as cursor:
            stored = dict(cursor.execute(
                "SELECT * FROM agentos.graph_nodes WHERE workspace_id=%s AND id=%s",
                (self.scope.workspace, event.id)).fetchone())
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = None
        conn.execute.return_value.fetchall.return_value = [stored]
        scope = SimpleNamespace(workspace="fixture-workspace", principal="fixture-reader")

        def graph(identity):
            database = SimpleNamespace(cache_identity=identity,
                transaction=lambda *_: nullcontext(conn),
                read_snapshot=lambda *_: nullcontext(conn))
            return ProjectGraph(database, scope, "fixture-project")

        writer, reader = graph("writer"), graph("reader")
        self.addCleanup(health.clear_canary_cache, writer)
        self.addCleanup(health.clear_canary_cache, reader)
        health.set_cached_canary(writer, "codex", dict(event.payload))
        self.assertNotEqual(health._cache_key(writer), health._cache_key(reader))
        conn.reset_mock()
        self.service.graph = reader
        self.assertEqual(self.readiness()["engine_canaries"][0]["cache_state"], "stale")
        queries = [(call.args[0], call.args[1]) for call in conn.execute.call_args_list]
        latest = [(sql, args) for sql, args in queries if "CROSS JOIN LATERAL" in sql]
        self.assertEqual(len(latest), 1)
        sql, args = latest[0]
        for fragment in ("workspace_id=%s", "project_id=%s", "query_kind=md5(%s)",
                         "query_engine=md5(group_key)", "ORDER BY id DESC LIMIT 1"):
            self.assertIn(fragment, sql)
        self.assertEqual(args, (sorted(health.CANARY_ENGINE_IDS), scope.workspace,
            reader.project, health.CANARY_EVENT_KIND, health.CANARY_EVENT_KIND))
        self.assertTrue(any("require_access" in sql for sql, _ in queries))
        for target in (writer, reader):
            with self.subTest(identity=target.database.cache_identity):
                conn.execute.side_effect = PermissionError("membership revoked")
                with self.assertRaises(PermissionError):
                    health.readiness_canary_table(target)
                conn.execute.side_effect = None
