"""Focused engine-capability proofs for read-only doctor projections."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.backup import MirrorResolution
from agentos.doctor import (
    diagnose,
    process_local_posture_warning,
    shallow_diagnose,
)
from agentos.engine_health import (
    CANARY_MAX_AGE_SECONDS,
    POSTURE_PROVENANCE_LIVE_SERVICE,
    POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP,
    POSTURE_PROVENANCE_REGISTERED_DEFAULT,
    absent_bootstrap_posture_keys,
    build_engine_capability_table,
    clear_canary_cache,
    present_bootstrap_posture_keys,
    record_canary_event,
    resolve_posture_provenance,
)
from agentos.server import agent_doctor_projection
from agentos.storage.database import StorageError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


NO_MIRROR = MirrorResolution(None, "unavailable", "test fixture")


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DoctorEngineCapabilityTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = time.time()
        self.addCleanup(clear_canary_cache, self.graph)

    def _cold_capabilities(self, *, observation: dict | None = None) -> dict:
        canaries = {"codex": observation} if observation is not None else {}
        return build_engine_capability_table(
            configured_engines={"codex"},
            discovered_engines={"codex"},
            disabled_engines=set(),
            startup_observed_at=self.now - 10,
            canary_observations=canaries,
            now=self.now,
        )

    def _report(self, capabilities: dict) -> dict:
        before = len(self.graph.nodes_of_type("Event", limit=100))
        with (
            mock.patch("agentos.engine_health.probe_engine") as auth_probe,
            mock.patch("agentos.engine_health.run_engine_canary") as canary,
            mock.patch("agentos.doctor.refresh_stale_async") as refresh,
            mock.patch("agentos.doctor.time.time", return_value=self.now),
        ):
            report = shallow_diagnose(
                self.graph, root=self.root,
                engine_capabilities=capabilities,
            )
        self.assertEqual(
            len(self.graph.nodes_of_type("Event", limit=100)), before)
        auth_probe.assert_not_called()
        canary.assert_not_called()
        refresh.assert_not_called()
        return report

    def test_cold_cache_uses_fresh_recorded_pass_for_admission(self) -> None:
        record_canary_event(self.graph, {
            "engine": "codex", "passed": True, "latency_ms": 7,
            "observed_at": self.now - 1,
        })
        clear_canary_cache(self.graph)
        service = SimpleNamespace(
            graph=self.graph, state_root=self.root,
            engines={"codex": object()}, transports={},
            engine_inventory=frozenset({"codex"}),
            _engine_inventory_explicit=True,
            disabled_engines=frozenset(),
            engine_inventory_observed_at=self.now - 10,
            _engine_quota_observations={},
        )
        before = len(self.graph.nodes_of_type("Event", limit=100))
        with (
            mock.patch("agentos.engine_health.probe_engine") as auth_probe,
            mock.patch("agentos.engine_health.run_engine_canary") as canary,
            mock.patch("agentos.doctor.refresh_stale_async") as refresh,
            mock.patch("agentos.doctor.time.time", return_value=self.now),
            mock.patch("agentos.server.time.time", return_value=self.now),
        ):
            report = agent_doctor_projection(service)
        self.assertEqual(
            len(self.graph.nodes_of_type("Event", limit=100)), before)
        auth_probe.assert_not_called()
        canary.assert_not_called()
        refresh.assert_not_called()

        row = report["engine_capabilities"]["codex"]

        self.assertEqual(row["state"], "available")
        self.assertEqual(row["reason_code"], "canary_passed")
        self.assertEqual(row["canary"]["state"], "passed")
        self.assertFalse(row["canary"]["stale"])
        self.assertTrue(row["eligibility"]["admission"])
        self.assertTrue(row["eligibility"]["automatic_routing"])

    def test_missing_stale_and_latest_failed_evidence_fail_closed(self) -> None:
        missing = self._report(
            self._cold_capabilities())["engine_capabilities"]["codex"]
        self.assertEqual(missing["reason_code"], "canary_missing")
        self.assertFalse(missing["eligibility"]["admission"])

        with self.graph.lock:
            self.graph.put_node("Event", {
                "kind": "engine.canary", "engine": "codex",
                "passed": True, "latency_ms": 1,
            }, {"creator": "retired-shape-test"})
        clear_canary_cache(self.graph)
        malformed = self._report(
            self._cold_capabilities())["engine_capabilities"]["codex"]
        self.assertEqual(malformed["reason_code"], "canary_missing")
        self.assertFalse(malformed["eligibility"]["admission"])

        record_canary_event(self.graph, {
            "engine": "codex", "passed": True, "latency_ms": 3,
            "observed_at": self.now - CANARY_MAX_AGE_SECONDS,
        })
        clear_canary_cache(self.graph)
        stale = self._report(
            self._cold_capabilities())["engine_capabilities"]["codex"]
        self.assertEqual(stale["reason_code"], "canary_stale")
        self.assertTrue(stale["canary"]["stale"])
        self.assertFalse(stale["eligibility"]["admission"])

        record_canary_event(self.graph, {
            "engine": "codex", "passed": False, "latency_ms": 4,
            "observed_at": self.now - 1,
            "failure_kind": "nonzero_exit", "error": "provider failed",
        })
        clear_canary_cache(self.graph)
        failed = self._report(
            self._cold_capabilities())["engine_capabilities"]["codex"]
        self.assertEqual(failed["reason_code"], "canary_failed")
        self.assertEqual(failed["canary"]["state"], "failed")
        self.assertFalse(failed["eligibility"]["admission"])

    def test_usable_in_process_observation_is_not_replaced(self) -> None:
        record_canary_event(self.graph, {
            "engine": "codex", "passed": False, "latency_ms": 4,
            "observed_at": self.now - 1,
            "failure_kind": "nonzero_exit", "error": "recorded failure",
        })
        clear_canary_cache(self.graph)
        capabilities = self._cold_capabilities(observation={
            "passed": True, "latency_ms": 2,
            "observed_at": self.now,
        })

        row = self._report(capabilities)["engine_capabilities"]["codex"]

        self.assertEqual(row["reason_code"], "canary_passed")
        self.assertEqual(row["canary"]["state"], "passed")
        self.assertTrue(row["eligibility"]["admission"])

    def test_service_context_defaults_to_live_service_provenance(self) -> None:
        """Resident HTTP doctor is live-service by construction (no server edit)."""
        service = SimpleNamespace(
            graph=self.graph, state_root=self.root,
            engines={}, transports={},
            engine_inventory=frozenset({"claude"}),
            _engine_inventory_explicit=True,
            disabled_engines=frozenset({"claude"}),
            engine_inventory_observed_at=self.now - 10,
            _engine_quota_observations={},
        )
        with (
            mock.patch("agentos.engine_health.probe_engine") as auth_probe,
            mock.patch("agentos.engine_health.run_engine_canary") as canary,
            mock.patch("agentos.doctor.refresh_stale_async") as refresh,
            mock.patch("agentos.doctor.time.time", return_value=self.now),
            mock.patch("agentos.server.time.time", return_value=self.now),
        ):
            report = agent_doctor_projection(service)
        auth_probe.assert_not_called()
        canary.assert_not_called()
        refresh.assert_not_called()

        row = report["engine_capabilities"]["claude"]
        self.assertEqual(row["state"], "disabled")
        self.assertEqual(row["reason_code"], "owner_disabled")
        self.assertFalse(row["eligibility"]["selectable"])
        self.assertEqual(row["provenance"], POSTURE_PROVENANCE_LIVE_SERVICE)
        self.assertEqual(
            report["posture"]["provenance"], POSTURE_PROVENANCE_LIVE_SERVICE)
        self.assertEqual(report["posture"]["context"], "live-service")
        self.assertIsNone(report["posture"]["warning"])
        self.assertEqual(
            report["admission_posture"]["provenance"],
            POSTURE_PROVENANCE_LIVE_SERVICE,
        )

    def test_process_local_registered_default_vs_live_service_disabled(
            self) -> None:
        """Bare process defaults must not contradict live disabled posture."""
        # Live-service construction: owner disabled claude at serve spawn.
        live_capabilities = build_engine_capability_table(
            configured_engines={"claude"},
            discovered_engines={"claude"},
            disabled_engines={"claude"},
            startup_observed_at=self.now - 10,
            canary_observations={},
            now=self.now,
            posture_provenance=POSTURE_PROVENANCE_LIVE_SERVICE,
        )
        live = self._report_with_provenance(
            live_capabilities, POSTURE_PROVENANCE_LIVE_SERVICE,
            present_bootstrap_keys=frozenset(),
        )
        live_row = live["engine_capabilities"]["claude"]
        self.assertEqual(live_row["state"], "disabled")
        self.assertEqual(live_row["reason_code"], "owner_disabled")
        self.assertFalse(live_row["eligibility"]["selectable"])
        self.assertEqual(live_row["provenance"], POSTURE_PROVENANCE_LIVE_SERVICE)
        self.assertEqual(
            live["posture"]["provenance"], POSTURE_PROVENANCE_LIVE_SERVICE)

        # Process-local bare process: bootstrap keys absent → registry default
        # (claude not disabled). Same graph; different constructing context.
        local_capabilities = build_engine_capability_table(
            configured_engines={"claude"},
            discovered_engines={"claude"},
            disabled_engines=set(),
            startup_observed_at=self.now - 10,
            canary_observations={},
            now=self.now,
            posture_provenance=POSTURE_PROVENANCE_REGISTERED_DEFAULT,
        )
        absent = absent_bootstrap_posture_keys(frozenset())
        local = self._report_with_provenance(
            local_capabilities, POSTURE_PROVENANCE_REGISTERED_DEFAULT,
            present_bootstrap_keys=frozenset(),
        )
        local_row = local["engine_capabilities"]["claude"]
        self.assertEqual(
            local_row["provenance"], POSTURE_PROVENANCE_REGISTERED_DEFAULT)
        self.assertNotEqual(local_row["state"], "disabled")
        self.assertTrue(local_row["eligibility"]["selectable"])
        self.assertEqual(local["posture"]["context"], "process-local")
        self.assertEqual(
            local["posture"]["provenance"],
            POSTURE_PROVENANCE_REGISTERED_DEFAULT,
        )
        self.assertEqual(
            local["admission_posture"]["provenance"],
            POSTURE_PROVENANCE_REGISTERED_DEFAULT,
        )
        warning = process_local_posture_warning(absent)
        self.assertIsNotNone(warning)
        self.assertEqual(local["posture"]["warning"], warning)
        for key in (
            "AGENTOS_DISABLED_ENGINES",
            "AGENTOS_ENGINE_SLOTS",
            "AGENTOS_REPO_SLOTS",
        ):
            self.assertIn(key, warning)
        self.assertIn("live-service", warning)
        self.assertIn("/api/agent/v1/doctor", warning)

    def test_process_local_bootstrap_provenance_when_keys_present(self) -> None:
        present = frozenset({"AGENTOS_DISABLED_ENGINES", "AGENTOS_ENGINE_SLOTS"})
        capabilities = build_engine_capability_table(
            configured_engines={"codex"},
            discovered_engines={"codex"},
            disabled_engines={"codex"},
            startup_observed_at=self.now - 10,
            canary_observations={},
            now=self.now,
            posture_provenance=POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP,
        )
        report = self._report_with_provenance(
            capabilities, POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP,
            present_bootstrap_keys=present,
        )
        row = report["engine_capabilities"]["codex"]
        self.assertEqual(
            row["provenance"], POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP)
        self.assertEqual(row["reason_code"], "owner_disabled")
        self.assertEqual(report["posture"]["context"], "process-local")
        self.assertEqual(
            sorted(report["posture"]["bootstrap_keys_present"]),
            sorted(present),
        )
        self.assertEqual(
            report["posture"]["bootstrap_keys_absent"],
            ["AGENTOS_REPO_SLOTS"],
        )
        # Partial absence still surfaces a bounded warning naming the gap.
        self.assertIn("AGENTOS_REPO_SLOTS", report["posture"]["warning"] or "")

    def _report_with_provenance(
        self,
        capabilities: dict,
        provenance: str,
        *,
        present_bootstrap_keys: frozenset[str],
    ) -> dict:
        before = len(self.graph.nodes_of_type("Event", limit=100))
        with (
            mock.patch("agentos.engine_health.probe_engine") as auth_probe,
            mock.patch("agentos.engine_health.run_engine_canary") as canary,
            mock.patch("agentos.doctor.refresh_stale_async") as refresh,
            mock.patch("agentos.doctor.time.time", return_value=self.now),
        ):
            report = shallow_diagnose(
                self.graph, root=self.root,
                engine_capabilities=capabilities,
                posture_provenance=provenance,
                present_bootstrap_keys=present_bootstrap_keys,
            )
        self.assertEqual(
            len(self.graph.nodes_of_type("Event", limit=100)), before)
        auth_probe.assert_not_called()
        canary.assert_not_called()
        refresh.assert_not_called()
        return report


class DoctorCliPostureWarningTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.graph.state_root = self.root

    def test_cli_doctor_warns_when_bootstrap_keys_absent(self) -> None:
        from agentos import cli

        graph = self.graph

        service = SimpleNamespace(
            graph=graph,
            engine_capabilities=lambda: {},
            engine_slots={},
        )
        clean_env = {
            key: value for key, value in os.environ.items()
            if key not in (
                "AGENTOS_DISABLED_ENGINES",
                "AGENTOS_ENGINE_SLOTS",
                "AGENTOS_REPO_SLOTS",
            )
        }
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(cli, "build_service", return_value=service),
            mock.patch.object(
                cli, "diagnose", return_value={"posture": {"provenance":
                    POSTURE_PROVENANCE_REGISTERED_DEFAULT}}),
            mock.patch("sys.stderr", stderr),
            mock.patch("sys.stdout", io.StringIO()),
        ):
            code = cli.main(["doctor"])
        self.assertEqual(code, 0)
        warning = stderr.getvalue()
        self.assertIn("process-local doctor lacks bootstrap-only env keys", warning)
        self.assertIn("AGENTOS_DISABLED_ENGINES", warning)
        self.assertIn("live-service", warning)
        self.assertEqual(
            resolve_posture_provenance(
                live_service=False,
                present_bootstrap_keys=present_bootstrap_posture_keys(clean_env),
            ),
            POSTURE_PROVENANCE_REGISTERED_DEFAULT,
        )

    def test_cli_doctor_skips_warning_when_all_bootstrap_keys_present(self) -> None:
        from agentos import cli

        graph = self.graph

        service = SimpleNamespace(
            graph=graph,
            engine_capabilities=lambda: {},
            engine_slots={"codex": 2},
        )
        env = {
            **os.environ,
            "AGENTOS_DISABLED_ENGINES": "",
            "AGENTOS_ENGINE_SLOTS": "codex=2",
            "AGENTOS_REPO_SLOTS": "agent-os-v1=3",
        }
        stderr = io.StringIO()
        diagnose_kwargs: dict = {}

        def capture_diagnose(*args, **kwargs):
            diagnose_kwargs.update(kwargs)
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(cli, "build_service", return_value=service),
            mock.patch.object(cli, "diagnose", side_effect=capture_diagnose),
            mock.patch("sys.stderr", stderr),
            mock.patch("sys.stdout", io.StringIO()),
        ):
            code = cli.main(["doctor"])
        self.assertEqual(code, 0)
        self.assertNotIn(
            "process-local doctor lacks bootstrap-only env keys", stderr.getvalue())
        self.assertEqual(
            diagnose_kwargs.get("posture_provenance"),
            POSTURE_PROVENANCE_PROCESS_LOCAL_BOOTSTRAP,
        )


class DoctorRetiredSqliteGraphTest(unittest.TestCase):
    """Doctor reads only the configured PostgreSQL graph or no graph at all."""

    def test_graph_without_native_database_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stand_in = SimpleNamespace(
                db_path=root / "graph.sqlite3", state_root=root,
                verify_integrity=mock.Mock(side_effect=AssertionError("read")))
            for call in (
                lambda: diagnose(stand_in, mirror=NO_MIRROR),
                lambda: diagnose(stand_in, deep=False, engine_capabilities={}),
                lambda: shallow_diagnose(stand_in, root=root),
                lambda: shallow_diagnose(stand_in),
            ):
                with self.assertRaises(StorageError) as caught:
                    call()
                self.assertEqual(
                    str(caught.exception), "storage.native_runtime_unavailable")
            stand_in.verify_integrity.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def _offline_report(self, root: Path) -> dict:
        with (
            mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(root)}),
            mock.patch("agentos.doctor.refresh_stale_async") as refresh,
            mock.patch("agentos.doctor.sqlite3.connect",
                       side_effect=AssertionError("SQLite read")),
        ):
            report = diagnose(mirror=NO_MIRROR)
        refresh.assert_not_called()
        self.assertEqual(report["state_root"], root.as_posix())
        self.assertEqual(report["posture"]["diagnostic_mode"], "offline")
        self.assertEqual(report["engine_auth"]["kimi"]["status"], "not_probed")
        self.assertEqual(report["recovery_inventory"]["state_root"], str(root))
        self.assertNotIn("graph_db", report)
        self.assertNotIn("chain", report)
        return report

    def test_graphless_doctor_reports_offline_without_sqlite_graph(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report = self._offline_report(Path(directory))
        self.assertNotIn("graph.sqlite3", json.dumps(report))

    def test_graphless_doctor_leaves_a_retired_sqlite_file_unread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            retired = root / "graph.sqlite3"
            retired.write_bytes(b"retired sqlite graph")
            report = self._offline_report(root)
            self.assertEqual(retired.read_bytes(), b"retired sqlite graph")
        # Only the on-disk recovery inventory may name a file that exists.
        outside_inventory = {
            key: value for key, value in report.items()
            if key != "recovery_inventory"}
        self.assertNotIn("graph.sqlite3", json.dumps(outside_inventory))

    def test_doctor_and_watchdog_sources_name_no_sqlite_graph(self) -> None:
        package = Path(__file__).resolve().parents[1] / "agentos"
        for name in ("doctor.py", "live_proof.py"):
            with self.subTest(module=name):
                source = (package / name).read_text(encoding="utf-8")
                self.assertNotIn("graph.sqlite3", source)
                self.assertNotIn("db_path", source)
                self.assertIsNone(re.search(r"\bGraph\(", source))


if __name__ == "__main__":
    unittest.main()
