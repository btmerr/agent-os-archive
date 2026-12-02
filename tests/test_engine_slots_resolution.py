"""Hermetic tests: engine-slot resolution never silently yields zero engines.

No runner.process — every scenario here is proven through the policy
registry, MissionService's slot-resolution and canary methods, and the
worker heartbeat helper directly.
"""

from __future__ import annotations

import sys
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from agentos.engine_health import CANARY_EVENT_KIND
from agentos.policy import (
    REGISTRY,
    get_string,
    parse_engine_slots,
    registry,
    reset_store,
    set_value,
)
from agentos.worker import read_heartbeat, run_worker


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class _StubEngine:
    """A registered adapter stand-in — no executable, no subprocess."""


class _HermeticStateTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state = self.configure_native_state(self.root / "state")
        reset_store()
        self.addCleanup(reset_store)

    def _service(self, *, engines=None, **kwargs):
        return self.make_service(
            engines=engines if engines is not None else {
                name: _StubEngine() for name in
                ("codex", "claude", "grok", "kimi", "opencode", "muse")
            },
            **kwargs,
        )


class BareRootDefaultResolutionTest(_HermeticStateTest):
    """engine.slots' registered default carries the shipped posture, and a
    bare root (no override) resolves every configured engine to it."""

    def test_bare_root_resolves_shipped_default_for_every_configured_engine(self):
        expected = parse_engine_slots(
            registry()["engine.slots"].default)
        self.assertEqual(
            expected,
            {"claude": 2, "codex": 2, "grok": 1, "kimi": 1,
             "opencode": 1, "muse": 1})
        service = self._service()
        # No override written — get_string reads the registered default.
        self.assertEqual(get_string("engine.slots"), registry()["engine.slots"].default)
        for engine_id, count in expected.items():
            self.assertEqual(service._engine_slot_cap(engine_id), count)
        # A healthy bare-root construction never writes a degraded fact.
        events = self.graph.events_matching(kind="engine_slots.degraded")
        self.assertEqual(events, [])

    def test_explicit_constructor_slots_win_over_policy(self):
        service = self._service(engine_slots={"codex": 3})
        set_value("engine.slots", "codex=1", "test")
        self.assertEqual(service._engine_slot_cap("codex"), 3)


class ZeroEngineResolutionFallbackTest(_HermeticStateTest):
    """A corrupt engine.slots registered default (never reachable through
    ordinary owner overrides — those fail closed in set_value) must not
    crash admission: it degrades loudly and falls back to 1 per engine."""

    def test_read_only_cap_does_not_record_or_suppress_later_degradation(self):
        service = self._service(engines={"stub": _StubEngine()})
        broken = replace(registry()["engine.slots"], default="")
        with mock.patch.dict(REGISTRY, {"engine.slots": broken}):
            cap = service._admission_controller()._engine_slot_cap("stub", record_degradation=False)
            self.assertEqual(cap, 1)
            self.assertEqual(self.graph.events_matching(kind="engine_slots.degraded"), [])
            self.assertEqual(service._engine_slot_cap("stub"), 1)
        self.assertEqual(len(self.graph.events_matching(kind="engine_slots.degraded")), 1)

    def test_empty_registry_default_records_degraded_fact_and_falls_back(self):
        service = self._service(
            engines={"codex": _StubEngine(), "claude": _StubEngine()})
        broken = replace(registry()["engine.slots"], default="")
        with mock.patch.dict(REGISTRY, {"engine.slots": broken}):
            codex_cap = service._engine_slot_cap("codex")
            claude_cap = service._engine_slot_cap("claude")
        self.assertEqual(codex_cap, 1)
        self.assertEqual(claude_cap, 1)
        events = self.graph.events_matching(kind="engine_slots.degraded")
        # One durable fact for the corrupt default, not one per engine that
        # happened to consult it while the registry was broken.
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["raw_default"], "")
        self.assertEqual(
            events[0].payload["source"], "engine.slots.registry_default")

    def test_nonuniform_registry_default_records_degraded_fact_for_unlisted_engine(self):
        service = self._service(engines={"stub": _StubEngine()})
        self.assertEqual(service._engine_slot_cap("stub"), 1)
        events = self.graph.events_matching(kind="engine_slots.degraded")
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].payload["raw_default"],
            registry()["engine.slots"].default,
        )

    def test_uniform_registry_default_never_records_degraded_facts(self):
        service = self._service(
            engines={"codex": _StubEngine(), "stub": _StubEngine()})
        uniform = replace(
            registry()["engine.slots"], default="codex=1,claude=1")
        with mock.patch.dict(REGISTRY, {"engine.slots": uniform}):
            cap = service._engine_slot_cap("stub")
        self.assertEqual(cap, 1)
        events = self.graph.events_matching(kind="engine_slots.degraded")
        self.assertEqual(events, [])


class EmptyCanaryCycleTest(_HermeticStateTest):
    """Adapters configured but zero of them are canary-eligible (e.g. only
    hermes) must not read as vacuous success."""

    def test_configured_non_canary_engines_record_degraded_observations(self):
        service = self._service(engines={"hermes": _StubEngine()})
        results = service.run_startup_canaries()
        self.assertIn("hermes", results)
        self.assertFalse(results["hermes"]["passed"])
        events = self.graph.events_matching(kind=CANARY_EVENT_KIND)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["engine"], "hermes")
        self.assertFalse(events[0].payload["passed"])
        self.assertTrue(service.startup_canaries_ready)

    def test_no_configured_engines_stays_vacuously_ready(self):
        # Nothing configured at all remains the documented vacuous case —
        # distinct from "configured but nothing canary-eligible".
        service = self._service(engines={})
        results = service.run_startup_canaries()
        self.assertEqual(results, {})
        self.assertTrue(service.startup_canaries_ready)


class HeartbeatFollowsResultsTest(_HermeticStateTest):
    """The worker heartbeat's canaries_ready publishes the service's own
    barrier-completion value (``startup_canaries_ready`` as set by
    ``run_startup_canaries``) directly, never a shape/row-count guess
    reconstructed from the returned result map."""

    def _stub_service(self, *, canary_results, canaries_ready):
        """A double for the real MissionService contract this mission
        covers: ``run_startup_canaries`` returns a result map as a side
        effect of setting ``startup_canaries_ready`` on the service."""
        service = mock.Mock()
        service.state_root = self.state

        def _run_startup_canaries(**kwargs):
            service.startup_canaries_ready = canaries_ready
            return canary_results

        service.run_startup_canaries.side_effect = _run_startup_canaries
        service.reconcile.side_effect = lambda: None
        service.dispatch_queued.side_effect = lambda: None
        return service

    def _run_and_read_heartbeat(self, service):
        from agentos.worker import write_heartbeat
        stop = threading.Event()
        def completed(*args, **kwargs):
            beat = write_heartbeat(*args, **kwargs)
            if beat.get('startup_complete') is True:
                stop.set()
            return beat
        with mock.patch("agentos.server.Driver"), mock.patch(
                "agentos.worker.write_heartbeat", side_effect=completed):
            run_worker(service, stop_event=stop, parent_watch=False)
        beat = read_heartbeat(self.state)
        self.assertTrue(beat['startup_complete'])
        service.run_startup_canaries.assert_called_once()
        service.reconcile.assert_called_once()
        service.dispatch_queued.assert_called_once()
        return beat

    def test_heartbeat_starts_false_before_the_canary_cycle_completes(self):
        # While the cycle is still in flight, the already-published
        # heartbeat must read as not-ready, and reconcile/dispatch must not
        # have run yet.
        observed = []
        service = mock.Mock()
        service.state_root = self.state

        def _run_startup_canaries(**kwargs):
            observed.append(read_heartbeat(self.state))
            observed.append(service.reconcile.called)
            observed.append(service.dispatch_queued.called)
            service.startup_canaries_ready = True
            return {}

        service.run_startup_canaries.side_effect = _run_startup_canaries
        service.reconcile.side_effect = lambda: None
        service.dispatch_queued.side_effect = lambda: None
        self._run_and_read_heartbeat(service)
        beat_during_cycle, reconciled_early, dispatched_early = observed
        self.assertFalse(beat_during_cycle["canaries_ready"])
        self.assertFalse(reconciled_early)
        self.assertFalse(dispatched_early)

    def test_true_for_zero_configured_engines(self):
        # Vacuous readiness (nothing configured to canary) is the service's
        # own call, mirrored verbatim rather than reinterpreted from an
        # empty result map.
        service = self._stub_service(canary_results={}, canaries_ready=True)
        beat = self._run_and_read_heartbeat(service)
        self.assertTrue(beat["canaries_ready"])

    def test_true_for_terminal_passing_results(self):
        service = self._stub_service(
            canary_results={
                "codex": {"engine": "codex", "passed": True},
            },
            canaries_ready=True,
        )
        beat = self._run_and_read_heartbeat(service)
        self.assertTrue(beat["canaries_ready"])

    def test_true_for_terminal_failing_results(self):
        # A bounded failure still completes the barrier — completion and
        # health are separate facts; healthy-capacity checks read the
        # canary rows, not this flag.
        service = self._stub_service(
            canary_results={
                "hermes": {"engine": "hermes", "passed": False},
            },
            canaries_ready=True,
        )
        beat = self._run_and_read_heartbeat(service)
        self.assertTrue(beat["canaries_ready"])

    def test_true_for_exception_shaped_results(self):
        # Infrastructure exceptions during the cycle still land as recorded
        # (non-boolean-clean) rows; the barrier still completes on the
        # service's own terms, not on a passed-field shape check here.
        service = self._stub_service(
            canary_results={
                "codex": {
                    "engine": "codex", "passed": False,
                    "failure_kind": "spawn", "error": "canary infrastructure failed",
                },
            },
            canaries_ready=True,
        )
        beat = self._run_and_read_heartbeat(service)
        self.assertTrue(beat["canaries_ready"])

    def test_false_when_service_leaves_the_barrier_closed(self):
        # No worker code infers completion from result-map shape or row
        # count: whatever the service decides is published verbatim, in
        # both directions.
        service = self._stub_service(
            canary_results={
                "codex": {"engine": "codex", "passed": True},
            },
            canaries_ready=False,
        )
        beat = self._run_and_read_heartbeat(service)
        self.assertFalse(beat["canaries_ready"])


if __name__ == "__main__":
    unittest.main()
