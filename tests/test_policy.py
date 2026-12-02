"""Hermetic tests for the typed policy registry (M1).

All disk I/O is confined to a TemporaryDirectory state root via
AGENTOS_STATE_ROOT — never the live ~/.local/state/agent-os-v1 tree.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentos import cli
from tests.factories import NativeGraphCase
from agentos.service import MissionService
from agentos.policy import (
    ENGINE_SLOTS_DEGRADED_FALLBACK,
    ERR_ENGINE_SLOTS_VALUE,
    ERR_ENUM_VALUE,
    ERR_SAFETY_FLOOR,
    ERR_TYPE_MISMATCH,
    ERR_UNKNOWN_KEY,
    EVENT_KIND,
    POLICY_TYPES,
    PolicyError,
    PolicyStore,
    REGISTRY,
    get_bool,
    get_enum,
    get_float,
    get_globs,
    get_int,
    get_string,
    parse_engine_slots,
    policy_path,
    registry,
    reset_store,
    set_value,
)


class PolicyRegistryTest(unittest.TestCase):
    """Static registry completeness — no disk, no graph."""

    def test_codex_tool_interrupt_mode_is_an_off_by_default_scope_enum(self):
        entry = REGISTRY["codex.tool_interrupt_mode"]
        self.assertEqual(
            (entry.type, entry.default, entry.category, entry.bounds, entry.safety_floor),
            ("enum", "off", "scope", frozenset({"off", "shadow", "enforce"}), False))

    def test_claude_tool_interrupt_mode_is_one_off_by_default_scope_enum(self):
        entry = REGISTRY["claude.tool_interrupt_mode"]
        self.assertEqual((entry.type, entry.default, entry.category), ("enum", "off", "scope"))
        self.assertEqual(entry.bounds, frozenset({"off", "shadow", "enforce"}))
        self.assertFalse(entry.safety_floor)

    def test_registry_completeness(self):
        self.assertGreaterEqual(len(REGISTRY), 30)
        self.assertIs(registry(), REGISTRY)
        for key, entry in REGISTRY.items():
            self.assertEqual(entry.key, key)
            self.assertIn(entry.type, POLICY_TYPES, key)
            self.assertIsNotNone(entry.default)
            # bounds-or-none: numeric and enum require bounds; bool/globs None.
            if entry.type in ("int", "float"):
                self.assertIsInstance(entry.bounds, tuple, key)
                self.assertEqual(len(entry.bounds), 2, key)
                lo, hi = entry.bounds
                self.assertLessEqual(lo, hi, key)
            elif entry.type == "enum":
                self.assertIsInstance(entry.bounds, frozenset, key)
                self.assertIn(entry.default, entry.bounds, key)
            else:
                self.assertIsNone(entry.bounds, key)
            self.assertIsInstance(entry.category, str, key)
            self.assertTrue(entry.category, key)
            self.assertIsInstance(entry.description, str, key)
            self.assertTrue(entry.description.strip(), key)
            self.assertIsInstance(entry.risk_note, str, key)
            self.assertIsInstance(entry.requires_restart, bool, key)
            self.assertIsInstance(entry.safety_floor, bool, key)

    def test_plan_defaults_including_off_flags(self):
        # Judgment defaults from the plan, including the OFF ships.
        for retired in (
            "fix.max_auto_runs",
            "fix.severity_continuation",
            "fix.continuation_auto_for_light_blockers",
        ):
            self.assertNotIn(retired, REGISTRY)
        self.assertEqual(REGISTRY["workflow.mode"].default, "guarded")
        self.assertEqual(
            REGISTRY["workflow.mode"].bounds,
            frozenset({"fast", "guarded", "high_assurance"}))
        self.assertIn(
            "workflow.guarded_paths",
            REGISTRY["workflow.mode"].description)
        self.assertIn(
            "full guarded lane", REGISTRY["workflow.mode"].description)
        self.assertIn(
            "High assurance", REGISTRY["workflow.mode"].description)
        guarded = REGISTRY["workflow.guarded_paths"]
        self.assertIn("FLOOR_MODULES", guarded.description)
        self.assertIn("PROTECTED_ADMISSION_PREFIXES", guarded.description)
        self.assertIn("engine_health.py", guarded.risk_note)
        self.assertIn("oracle/*", guarded.risk_note)
        self.assertIn("cli.py", guarded.risk_note)
        self.assertIs(REGISTRY["checkpoint.mid_run_reviews"].default, False)
        self.assertIs(REGISTRY["cards.reraise_blocked"].default, False)
        self.assertEqual(REGISTRY["github.automerge_rearm_limit"].default, 3)
        self.assertIs(REGISTRY["gate.load_scaling"].default, False)
        self.assertNotIn("admission.mode", REGISTRY)
        self.assertEqual(REGISTRY["admission.max_concurrent_per_repo"].default, 3)
        self.assertEqual(
            REGISTRY["scope.tool_pollution_ignore"].default,
            ["uv.lock", ".DS_Store", "*.lock"],
        )
        self.assertEqual(REGISTRY["notify.digest_max_count"].default, 5)
        self.assertEqual(REGISTRY["notify.digest_max_age_seconds"].default, 600)
        self.assertEqual(REGISTRY["missions.page_default"].default, 50)
        self.assertEqual(REGISTRY["missions.page_max"].default, 100)
        self.assertEqual(REGISTRY["graph.window_default"].default, 1500)
        self.assertEqual(REGISTRY["graph.window_max"].default, 4000)
        queue_groom = REGISTRY["queue.auto_groom"]
        self.assertEqual(queue_groom.type, "bool")
        self.assertIs(queue_groom.default, True)
        self.assertFalse(queue_groom.requires_restart)

    def test_ceremony_auto_answers_registered_default_on(self):
        entry = REGISTRY["autonomy.ceremony_auto_answers"]
        self.assertEqual(entry.type, "bool")
        self.assertIs(entry.default, True)
        self.assertEqual(entry.category, "delivery")
        self.assertFalse(entry.safety_floor)
        # The description is the operator contract: it must name the three
        # covered kinds and the recorded actor.
        for named in ("merged_head_mismatch", "delivery_recovery",
                      "auto_merge_blocked", "agentos-policy"):
            self.assertIn(named, entry.description)

    def test_database_budget_classes_registered(self):
        expected = {
            "database.budget.interactive_statement_ms": (5000, (100, 5000)),
            "database.budget.job_statement_ms": (30000, (1000, 300000)),
            "database.budget.job_lock_ms": (20000, (500, 300000)),
            "database.budget.report_statement_ms": (60000, (1000, 600000)),
        }
        for key, (default, bounds) in expected.items():
            entry = REGISTRY[key]
            self.assertEqual(entry.type, "int", key)
            self.assertEqual(entry.default, default, key)
            self.assertEqual(entry.bounds, bounds, key)
            self.assertEqual(entry.category, "storage", key)
            self.assertFalse(entry.safety_floor, key)

    def test_heap_report_threshold_registered_as_storage(self):
        entry = REGISTRY["storage.heap_report_threshold_mb"]
        self.assertEqual(
            (entry.type, entry.default, entry.bounds, entry.category, entry.safety_floor),
            ("int", 1500, (256, 65536), "storage", False))
        for named in ("heap-report.json", "process.heap_report", "30 minutes"):
            self.assertIn(named, entry.description)

    def test_planning_auto_retry_dial_registered_with_bounds(self):
        entry = REGISTRY["planning.auto_retry_attempts"]
        self.assertEqual(entry.type, "int")
        self.assertEqual(entry.default, 1)
        self.assertEqual(entry.bounds, (0, 2))
        self.assertEqual(entry.category, "surfaces")
        self.assertFalse(entry.safety_floor)

    def test_muse_engine_slot_registered_with_default_one(self):
        # Muse capacity lives in the consolidated engine.slots string (the
        # historical admission.engine_slots.<id> per-key family). Every
        # Muse must ship at 1 so fail-closed admission treats it as a
        # configured engine rather than an unknown zero-cap id.
        entry = REGISTRY["engine.slots"]
        self.assertEqual(entry.type, "string")
        self.assertEqual(entry.category, "admission")
        slots = parse_engine_slots(entry.default)
        self.assertEqual(slots["muse"], 1)
        self.assertIn("muse", frozenset(slots))
        self.assertEqual(slots, {
            "claude": 2,
            "codex": 2,
            "grok": 1,
            "kimi": 1,
            "opencode": 1,
            "muse": 1,
        })

    def test_constitutional_keys_are_safety_floors(self):
        expected = {
            "gate.load_scaling",
            "scope.tool_pollution_ignore",
            "scope.writable_path_enforcement",
            "review.cross_vendor_required",
            "protected_paths.enforced",
        }
        floor = [e for e in REGISTRY.values() if e.safety_floor]
        self.assertTrue(expected.issubset({entry.key for entry in floor}))
        for key in expected:
            self.assertTrue(REGISTRY[key].risk_note, key)


class PolicyStoreTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.configure_native_state()
        self.path = self.root / "policy.json"
        self.store = PolicyStore(self.path)

    def test_codex_tool_interrupt_mode_persists_only_its_three_values(self):
        key = "codex.tool_interrupt_mode"
        self.assertEqual(PolicyStore(self.path).get_enum(key), "off")
        for mode in ("shadow", "enforce", "off"):
            with self.subTest(mode=mode):
                self.store.set_value(key, mode, "codex-policy-test")
                self.assertEqual(PolicyStore(self.path).get_enum(key), mode)
        for invalid in ("never", "on-request", "untrusted", "auto", "allow", "SHADOW",
                        "OFF", "", True, False, None, 0, 1, 0.5, [], {}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(PolicyError):
                    self.store.set_value(key, invalid, "codex-policy-test")
                self.assertEqual(PolicyStore(self.path).get_enum(key), "off")

    def test_claude_tool_interrupt_mode_round_trip_and_rejections(self):
        key = "claude.tool_interrupt_mode"
        self.assertEqual(self.store.get_enum(key), "off")
        for value in ("shadow", "enforce", "off"):
            self.assertEqual(self.store.set_value(key, value, "owner-test"), value)
            self.assertEqual(self.store.get_enum(key), value)
        for value in ("auto", "allow", "SHADOW", "", True, None, 1):
            with self.subTest(value=value), self.assertRaises(PolicyError):
                self.store.set_value(key, value, "owner-test")
            self.assertEqual(self.store.get_enum(key), "off")

    def test_defaults_without_file(self):
        self.assertIs(self.store.get_bool("checkpoint.mid_run_reviews"), False)
        self.assertIs(self.store.get_bool("cards.reraise_blocked"), False)
        self.assertEqual(self.store.get_float("driver.poll_seconds"), 5.0)
        self.assertEqual(self.store.get_enum("verify.scope"), "full")
        self.assertEqual(self.store.get_enum("workflow.mode"), "guarded")
        self.assertEqual(
            self.store.get_globs("scope.tool_pollution_ignore"),
            ["uv.lock", ".DS_Store", "*.lock"],
        )
        self.assertEqual(self.store.overrides(), {})

    def test_high_assurance_mode_round_trips_as_an_owner_override(self):
        self.assertEqual(
            self.store.set_value("workflow.mode", "high_assurance", "test"),
            "high_assurance")
        self.assertEqual(
            self.store.get_enum("workflow.mode"), "high_assurance")

    def test_paid_route_switch_defaults_and_resets_to_zero(self):
        key = "routing.paid_route_switch_limit_usd"
        self.assertEqual(self.store.get_float(key), 0.0)
        self.assertNotIn(key, self.store.overrides())
        self.store.set_value("driver.poll_seconds", 8, "test")
        self.assertEqual(PolicyStore(self.path).get_float(key), 0.0)
        self.assertNotIn(key, self.store.overrides())
        self.store.set_value(key, 2.5, "test")
        self.assertEqual(self.store.set_value(key, REGISTRY[key].default, "test"), 0.0)
        self.assertEqual(PolicyStore(self.path).get_float(key), 0.0)

    def test_paid_route_switch_accepts_explicit_finite_nonnegative_amounts(self):
        key = "routing.paid_route_switch_limit_usd"
        for value in (0, 0.01, 2.5, 10, sys.float_info.max):
            with self.subTest(value=value):
                self.assertEqual(self.store.set_value(key, value, "test"), value)
                self.assertEqual(PolicyStore(self.path).get_float(key), value)

    def test_paid_route_switch_rejects_invalid_values_without_changing_policy(self):
        key = "routing.paid_route_switch_limit_usd"
        self.store.set_value(key, 2.5, "test")
        before = self.path.read_bytes()
        for value in (-1, -0.01, "2.5", "never", None, True, False, [], {},
                      float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(PolicyError) as raised:
                self.store.set_value(key, value, "test")
            self.assertEqual(raised.exception.code, ERR_TYPE_MISMATCH)
            self.assertEqual(self.store.get_float(key), 2.5)
            self.assertEqual(self.path.read_bytes(), before)

    def test_clamping_on_set_and_get(self):
        # Above max → clamp to hi.
        self.assertEqual(
            self.store.set_value("notify.digest_max_count", 999, "test"), 100)
        self.assertEqual(self.store.get_int("notify.digest_max_count"), 100)
        # Below min → clamp to lo.
        self.assertEqual(
            self.store.set_value("notify.digest_max_count", -5, "test"), 1)
        self.assertEqual(self.store.get_int("notify.digest_max_count"), 1)
        # Float clamp.
        self.assertEqual(
            self.store.set_value("driver.poll_seconds", 0.1, "test"), 0.5)
        self.assertEqual(self.store.get_float("driver.poll_seconds"), 0.5)
        # External file with out-of-bounds value is clamped on read.
        payload = {"version": 1, "values": {"notify.digest_max_count": 5000}}
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        # Force mtime change visibility: an explicit future timestamp, not
        # utime(None) — on a fast machine both writes can land inside one
        # filesystem timestamp tick and the cache never invalidates.
        stat = self.path.stat()
        os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        self.assertEqual(self.store.get_int("notify.digest_max_count"), 100)

    def test_planning_auto_retry_dial_clamps_within_bounds(self):
        self.assertEqual(self.store.get_int("planning.auto_retry_attempts"), 1)
        # Above max → clamp to hi (2, not the raised-error path — the dial
        # is owner-facing and must degrade gracefully at the edges).
        self.assertEqual(
            self.store.set_value("planning.auto_retry_attempts", 5, "test"), 2)
        self.assertEqual(self.store.get_int("planning.auto_retry_attempts"), 2)
        # Below min → clamp to lo (0 disables auto-retry entirely).
        self.assertEqual(
            self.store.set_value("planning.auto_retry_attempts", -1, "test"), 0)
        self.assertEqual(self.store.get_int("planning.auto_retry_attempts"), 0)

    def test_hot_reload_picks_up_external_edit(self):
        self.assertEqual(self.store.get_int("jobs.history_retention_days"), 7)
        payload = {"version": 1,
                   "values": {"jobs.history_retention_days": 14}}
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        # Bump mtime past any same-second race with the previous write.
        now = time.time() + 1.0
        os.utime(self.path, (now, now))
        self.assertEqual(self.store.get_int("jobs.history_retention_days"), 14)
        # A second edit also reloads.
        payload["values"]["jobs.history_retention_days"] = 30
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        now = time.time() + 2.0
        os.utime(self.path, (now, now))
        self.assertEqual(self.store.get_int("jobs.history_retention_days"), 30)

    def test_reload_sees_an_edit_with_an_unchanged_mtime(self):
        # Linux file times can be too coarse to separate two quick writes;
        # an edit that keeps the old mtime must still reload (2026-11-16).
        self.store.set_value("jobs.history_retention_days", 14, "test")
        before = self.path.stat()
        payload = {"version": 1, "values": {"jobs.history_retention_days": 9}}
        replacement = self.path.with_name(self.path.name + ".next")
        replacement.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(replacement, self.path)
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.store.get_int("jobs.history_retention_days"), 9)

    def test_queue_auto_groom_is_hot_reloadable(self):
        self.assertIs(self.store.get_bool("queue.auto_groom"), True)
        payload = {"version": 1, "values": {"queue.auto_groom": False}}
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        now = time.time() + 1.0
        os.utime(self.path, (now, now))
        self.assertIs(self.store.get_bool("queue.auto_groom"), False)

    def test_safety_floor_write_rejected(self):
        for key in (
            "gate.load_scaling",
            "scope.tool_pollution_ignore",
            "scope.writable_path_enforcement",
            "review.cross_vendor_required",
            "protected_paths.enforced",
            "safety.kernel_sandbox",
            "safety.digest_bound_approval",
            "safety.append_only_graph",
            "safety.csrf_auth",
            "safety.agent_token",
        ):
            with self.assertRaises(PolicyError) as ctx:
                self.store.set_value(key, REGISTRY[key].default, "test")
            self.assertEqual(ctx.exception.code, ERR_SAFETY_FLOOR)
            self.assertIn(key, str(ctx.exception))
            # Value unchanged.
            self.assertEqual(self.store.get_raw(key), REGISTRY[key].default)
        self.assertFalse(self.path.exists())

    def test_retired_self_healing_controls_are_unknown(self):
        for key in (
            "fix.max_auto_runs",
            "fix.severity_continuation",
            "fix.continuation_auto_for_light_blockers",
        ):
            with self.subTest(key=key), self.assertRaises(PolicyError) as ctx:
                self.store.set_value(key, 1, "test")
            self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
        self.assertFalse(self.path.exists())

    def test_unsafe_file_overrides_are_rejected_with_diagnostics(self):
        payload = {
            "version": 1,
            "values": {
                "gate.load_scaling": True,
                "scope.tool_pollution_ignore": ["*"],
                "scope.writable_path_enforcement": False,
                "review.cross_vendor_required": False,
                "protected_paths.enforced": False,
                "driver.poll_seconds": 12,
            },
        }
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        self.store = PolicyStore(self.path)

        self.assertIs(self.store.get_bool("gate.load_scaling"), False)
        self.assertEqual(
            self.store.get_globs("scope.tool_pollution_ignore"),
            ["uv.lock", ".DS_Store", "*.lock"])
        self.assertIs(
            self.store.get_bool("scope.writable_path_enforcement"), True)
        self.assertIs(
            self.store.get_bool("review.cross_vendor_required"), True)
        self.assertIs(self.store.get_bool("protected_paths.enforced"), True)
        self.assertEqual(self.store.get_float("driver.poll_seconds"), 12)
        diagnostics = self.store.diagnostics()
        for key in payload["values"].keys() - {"driver.poll_seconds"}:
            self.assertEqual(diagnostics[key]["code"], ERR_SAFETY_FLOOR)
        self.assertNotIn("driver.poll_seconds", diagnostics)

        # A successful write persists only the already-validated operational
        # overrides. Rejected keys are removed from disk and must disappear
        # from diagnostics immediately, without a restart.
        self.store.set_value("driver.poll_seconds", 13, "test")
        self.assertEqual(self.store.diagnostics(), {})
        persisted = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["values"], {
            "driver.poll_seconds": 13.0,
        })

    def test_unknown_key_errors(self):
        with self.assertRaises(PolicyError) as ctx:
            self.store.get_int("not.a.real.key")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
        with self.assertRaises(PolicyError) as ctx:
            self.store.set_value("not.a.real.key", 1, "test")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)

    def test_type_mismatch_and_enum_rejection(self):
        with self.assertRaises(PolicyError):
            self.store.set_value("notify.digest_max_count", "two", "test")
        with self.assertRaises(PolicyError) as ctx:
            self.store.set_value("verify.scope", "partial", "test")
        self.assertEqual(ctx.exception.code, ERR_ENUM_VALUE)
        # Wrong getter for the key type.
        with self.assertRaises(PolicyError):
            self.store.get_bool("notify.digest_max_count")
        with self.assertRaises(PolicyError):
            self.store.get_int("checkpoint.mid_run_reviews")

    def test_provenance_event_recorded(self):
        graph = self.graph
        self.store.set_value(
            "notify.digest_max_count", 9, "owner-test", graph=graph)
        events = [
            n for n in graph.nodes_of_type("Event", limit=100)
            if n.payload.get("kind") == EVENT_KIND
        ]
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["key"], "notify.digest_max_count")
        self.assertEqual(payload["old"], 5)
        self.assertEqual(payload["new"], 9)
        self.assertEqual(payload["actor"], "owner-test")
        self.assertEqual(events[0].provenance.get("creator"), "owner-test")
        # A second change appends; no update-in-place.
        # nodes_of_type is newest-first by default.
        self.store.set_value(
            "notify.digest_max_count", 3, "owner-test", graph=graph)
        events = [
            n for n in graph.nodes_of_type("Event", limit=100)
            if n.payload.get("kind") == EVENT_KIND
        ]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].payload["old"], 9)
        self.assertEqual(events[0].payload["new"], 3)
        self.assertEqual(events[1].payload["old"], 5)
        self.assertEqual(events[1].payload["new"], 9)

    def test_set_without_graph_still_persists(self):
        self.store.set_value("github.automerge", False, "test")
        reloaded = PolicyStore(self.path)
        self.assertIs(reloaded.get_bool("github.automerge"), False)
        self.assertIn("github.automerge", reloaded.overrides())


class NativeStateRootTest(NativeGraphCase):
    def test_setup_creates_a_missing_state_root(self):
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        missing = private / "release" / "state"
        probe_class = type("Probe", (NativeGraphCase,), {
            "runTest": lambda self: None, "dsn": self.dsn, "admin": self.admin,
            "runtime_dsn": self.runtime_dsn})
        probe = probe_class()
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(missing)}):
            try:
                probe.setUp()
                self.assertTrue(missing.is_dir())
                self.assertEqual(stat.S_IMODE(missing.stat().st_mode), 0o700)
                self.assertEqual(probe.root.parent, missing)
                self.assertTrue(probe.root.is_dir())
            finally:
                probe.doCleanups()
        self.assertFalse(probe.root.exists())


class PolicyModuleApiTest(NativeGraphCase):
    """Module-level getters honor AGENTOS_STATE_ROOT for hermetic use."""

    def setUp(self):
        super().setUp()
        self.configure_native_state()
        self._prev = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = str(self.root)
        reset_store()

    def tearDown(self):
        reset_store()
        if self._prev is None:
            os.environ.pop("AGENTOS_STATE_ROOT", None)
        else:
            os.environ["AGENTOS_STATE_ROOT"] = self._prev

    def test_module_getters_and_set_value(self):
        self.assertEqual(policy_path(), self.root / "policy.json")
        self.assertEqual(get_int("notify.digest_max_count"), 5)
        self.assertIs(get_bool("checkpoint.mid_run_reviews"), False)
        self.assertEqual(get_float("brain.driver_interval_seconds"), 45.0)
        self.assertEqual(
            get_globs("scope.tool_pollution_ignore")[0], "uv.lock")
        set_value("notify.digest_max_count", 1, "module-test")
        self.assertEqual(get_int("notify.digest_max_count"), 1)
        self.assertTrue((self.root / "policy.json").is_file())

    def test_module_unknown_and_safety_floor(self):
        with self.assertRaises(PolicyError) as ctx:
            get_int("totally.missing")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
        with self.assertRaises(PolicyError) as ctx:
            set_value("safety.agent_token", False, "module-test")
        self.assertEqual(ctx.exception.code, ERR_SAFETY_FLOOR)


class AdmissionSlotAuthorityTest(NativeGraphCase):
    """ARCH-1 S1: the policy registry is the one authority for engine slots,
    repo slots, and admission mode. A constructor argument (itself only ever
    seeded from ambient env once, at CLI bootstrap) beats policy when
    explicitly supplied; otherwise policy is live and hot-reloadable."""

    def setUp(self):
        super().setUp()
        self.configure_native_state()
        self.state = self.root / "state"
        self.configure_native_state(self.state)
        self._prev_state = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = str(self.state)
        reset_store()

    def tearDown(self):
        reset_store()
        if self._prev_state is None:
            os.environ.pop("AGENTOS_STATE_ROOT", None)
        else:
            os.environ["AGENTOS_STATE_ROOT"] = self._prev_state

    def _service(self, *, engines=None, **kwargs):
        return self.make_service(
            engines=engines if engines is not None else {"codex": object()},
            **kwargs,
        )

    def test_engine_slot_policy_flip_takes_effect_without_restart(self):
        service = self._service()
        self.assertEqual(service._engine_slot_cap("codex"), 2)
        set_value("engine.slots", "codex=3", "test")
        self.assertEqual(service._engine_slot_cap("codex"), 3)
        set_value("engine.slots", "codex=1", "test")
        self.assertEqual(service._engine_slot_cap("codex"), 1)

    def test_muse_slot_cap_reads_registered_default(self):
        service = self._service(engines={"muse": object()})
        self.assertEqual(service._engine_slot_cap("muse"), 1)
        live = parse_engine_slots(get_string("engine.slots"))
        self.assertEqual(live["muse"], 1)
        self.assertIn("muse", frozenset(live))

    def test_constructor_engine_slot_override_beats_policy(self):
        service = self._service(engine_slots={"codex": 4})
        set_value("engine.slots", "codex=1", "test")
        self.assertEqual(service._engine_slot_cap("codex"), 4)

    def test_ambient_env_alone_does_not_override_explicit_constructor_arg(self):
        # F4 regression: an explicit constructor-level override must win
        # even when ambient env disagrees. MissionService never reads
        # os.environ itself, so ambient env cannot leak into resolution
        # except through the CLI's one-time bootstrap translation.
        with mock.patch.dict(os.environ, {"AGENTOS_ENGINE_SLOTS": "codex=1"}):
            service = self._service(engine_slots={"codex": 4})
            self.assertEqual(service._engine_slot_cap("codex"), 4)

    def test_unconfigured_engine_gets_zero_admission_capacity(self):
        # Neither "hermes" nor "some-future-engine" was passed in the
        # engines= map at construction, so neither is registered at all.
        service = self._service()
        self.assertEqual(service._engine_slot_cap("hermes"), 0)
        self.assertEqual(service._engine_slot_cap("some-future-engine"), 0)

    def test_configured_engine_without_policy_key_gets_registry_default(self):
        # Constructing the service with a "stub" engine IS registering it —
        # every test-fixture stub engine hits this path. It has no entry of
        # its own in the live engine.slots string, but it is configured, so
        # it must not fail closed to zero like a truly unknown engine.
        service = self._service(
            engines={"codex": object(), "stub": object()})
        live = parse_engine_slots(get_string("engine.slots"))
        self.assertNotIn("stub", live)
        self.assertEqual(
            service._engine_slot_cap("stub"),
            ENGINE_SLOTS_DEGRADED_FALLBACK,
        )

    def test_constructor_override_beats_registry_default_for_unkeyed_engine(self):
        service = self._service(
            engines={"codex": object(), "stub": object()},
            engine_slots={"stub": 4})
        self.assertEqual(service._engine_slot_cap("stub"), 4)

    def test_malformed_engine_slots_strings_rejected(self):
        for bad in (
            "codex", "codex=", "codex=one", "codex=-1", "codex=99",
            "codex=1,codex=2", "cod ex=1", "=1", "codex=1,",
        ):
            with self.subTest(value=bad):
                with self.assertRaises(PolicyError) as ctx:
                    set_value("engine.slots", bad, "test")
                self.assertEqual(ctx.exception.code, ERR_ENGINE_SLOTS_VALUE)

    def test_empty_engine_slots_string_is_valid(self):
        set_value("engine.slots", "", "test")
        service = self._service()
        self.assertEqual(
            service._engine_slot_cap("codex"),
            service._engine_slot_registry_default())

    def test_no_numeric_slot_literal_in_service_resolution_path(self):
        for fn in (
            MissionService._engine_slot_cap,
            MissionService._engine_slot_registry_default,
        ):
            numeric_literals = {
                const for const in fn.__code__.co_consts
                if isinstance(const, (int, float))
                and not isinstance(const, bool)
                and const != 0
            }
            self.assertEqual(
                numeric_literals, set(),
                f"{fn.__name__} must resolve capacity from the policy "
                "registry or an explicit engine_slots override, never a "
                "literal in service.py (zero, the fail-closed value for an "
                "unconfigured engine, is the sole exception)")

    def test_admission_mode_key_is_retired(self):
        # The pessimistic path was demolished, leaving a one-value enum and
        # a constructor override with nothing left to override. Both are
        # gone: the key must not resolve, and stores must reject it outright.
        self.assertNotIn("admission.mode", REGISTRY)
        with self.assertRaises(PolicyError) as ctx:
            get_enum("admission.mode")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
        with self.assertRaises(PolicyError) as ctx:
            set_value("admission.mode", "optimistic", "test")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)

    def test_runtime_split_key_is_retired(self):
        # The single-process serve path was demolished, leaving a switch
        # that selects nothing. The key must not resolve, and stores must
        # reject it outright.
        self.assertNotIn("runtime.split", REGISTRY)
        with self.assertRaises(PolicyError) as ctx:
            get_bool("runtime.split")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
        with self.assertRaises(PolicyError) as ctx:
            set_value("runtime.split", True, "test")
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)

    def test_deprecated_pinned_timeout_keys_are_retired(self):
        # These four keys were pinned to disabled (0.0/0, safety_floor) for
        # weeks — elapsed time never fails a gate, startup proof, or
        # contained verification. With no live reader left, the keys
        # themselves are gone: they must not resolve, and stores must
        # reject them outright.
        for key, getter in (
            ("gate.wall_clock_seconds", get_float),
            ("verify.rlimit_cpu_seconds", get_int),
            ("deploy.health_timeout_seconds", get_float),
            ("deploy.gate_timeout_seconds", get_float),
        ):
            with self.subTest(key=key):
                self.assertNotIn(key, REGISTRY)
                with self.assertRaises(PolicyError) as ctx:
                    getter(key)
                self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)
                with self.assertRaises(PolicyError) as ctx:
                    set_value(key, 0, "test")
                self.assertEqual(ctx.exception.code, ERR_UNKNOWN_KEY)

    def test_repo_slots_constructor_default_still_overrides(self):
        # Existing admission semantics for an explicit constructor-level
        # override are unchanged (still exercised directly by other test
        # modules); only the CLI's env-to-constructor plumbing changes.
        service = self._service(repo_slots={"default": 7})
        self.assertEqual(service._repo_slot_cap("some/repo"), 7)

    def test_repo_slots_no_override_reads_live_policy(self):
        set_value("admission.max_concurrent_per_repo", 5, "test")
        service = self._service()
        self.assertEqual(service._repo_slot_cap("some/repo"), 5)

    def test_cli_bootstrap_drops_repo_slots_default_component(self):
        """The real-world defect: a checked-in AGENTOS_REPO_SLOTS
        'default=' posture value must not permanently shadow a live policy
        change, because cli.py never forwards it to the constructor."""
        adapter_names = (
            "ClaudeAdapter", "CodexAdapter", "GrokAdapter", "HermesAdapter",
            "KimiAdapter", "OpenCodeAdapter",
        )
        patches = [
            mock.patch(f"agentos.cli.{adapter}.resolve_executable",
                       return_value=Path("/bin/true"))
            for adapter in adapter_names
        ]
        for patch in patches:
            patch.start()
        try:
            with (
                mock.patch.dict(
                    os.environ,
                    {"AGENTOS_REPO_SLOTS": "default=9,agent-os-v1=2",
                     "AGENTOS_ADMISSION": "", "AGENTOS_ENGINE_SLOTS": "",
                     "AGENTOS_DISABLED_ENGINES": ""},
                ),
                mock.patch("agentos.cli.state_root",
                           return_value=self.state),
            ):
                service = cli.build_service()
            try:
                self.assertNotIn("default", service.repo_slots)
                self.assertEqual(service.repo_slots["agent-os-v1"], 2)
                set_value("admission.max_concurrent_per_repo", 5, "test")
                self.assertEqual(
                    service._repo_slot_cap("unrelated/repo"), 5)
            finally:
                service.graph.close()
        finally:
            for patch in reversed(patches):
                patch.stop()


if __name__ == "__main__":
    unittest.main()
