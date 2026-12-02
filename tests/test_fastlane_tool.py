"""The fast-lane operator driver must be deterministic about state."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.factories import NativeGraphCase
from tests.native_case import NativeCase

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "fastlane", ROOT / "tools/fastlane.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def submit_through_mcp(tool):
    """Route ship's POST /specs seam through the test's mcp fake.

    SubmitIdempotencyTest covers the real HTTP submission; these tests pin
    what ship does with the SPEC_READY view.
    """
    tool._submit_spec = lambda request: tool.mcp("submit_spec", request)


class GroomReportTest(NativeCase):
    """groom reads the read-only report snapshot of the native graph: the
    same export a live state root's report connection makes."""

    def setUp(self):
        super().setUp()
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "graph.sqlite3"

    def export(self, path=None):
        """Write the native graph's report snapshot; groom reads this file."""
        from agentos.storage.report_snapshot import export_snapshot
        path = path or self.path
        path.unlink(missing_ok=True)
        export_snapshot(None, path, graph=self.graph)
        return path

    def idea(self, text, status="queued"):
        return self.graph.put_node(
            "Idea", {"text": text, "repository_root": "/repo",
                     "tags": [], "status": status},
            {"creator": "test"})

    def report(self):
        self.export()
        return self.groom()

    def groom(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.tool.groom(self.path), 0)
        return json.loads(output.getvalue())

    def add_merged_lineage(self, idea, sha="a" * 40):
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        mission = self.graph.put_node(
            "Mission", {"goal": "ship it"}, {"creator": "test"})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        pull_request = self.graph.put_node(
            "PullRequest", {"number": 7}, {"creator": "test"})
        receipt = self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": sha},
            {"creator": "test"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(run.id, pull_request.id, "delivered_as")
        self.graph.put_edge(receipt.id, pull_request.id, "receipt_of")
        return conversation, mission, run, receipt

    def test_exact_duplicates_group_distinct_lifecycles_deterministically(self):
        first = self.idea("Exact CASE")
        second = self.idea("Exact CASE")
        self.idea("exact case")

        report = self.report()

        self.assertEqual(len(report["duplicate_groups"]), 1)
        group = report["duplicate_groups"][0]
        self.assertEqual(group["text"], "Exact CASE")
        self.assertEqual(group["queued_idea_ids"], sorted([first.id, second.id]))
        self.assertEqual(
            [row["root_id"] for row in group["matched_lifecycles"]],
            sorted([first.id, second.id]))
        first_render = json.dumps(report, sort_keys=True, separators=(",", ":"))
        second_render = json.dumps(
            self.report(), sort_keys=True, separators=(",", ":"))
        self.assertEqual(first_render, second_render)

    def test_revisions_in_one_lifecycle_are_not_duplicates(self):
        old = self.idea("same revision text")
        head = self.idea("same revision text")
        self.graph.put_edge(head.id, old.id, "supersedes")

        report = self.report()

        self.assertEqual(report["duplicate_groups"], [])
        self.assertEqual(report["already_merged"], [])

    def test_duplicate_names_only_actionable_queued_heads(self):
        planned = self.idea("one actionable copy")
        actionable = self.idea("one actionable copy")
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        self.graph.put_edge(conversation.id, planned.id, "derived_from")

        group = self.report()["duplicate_groups"][0]

        self.assertEqual(group["queued_idea_ids"], [actionable.id])

    def test_exact_text_lifecycle_reports_complete_merge_evidence(self):
        queued = self.idea("already shipped")
        completed = self.idea("already shipped", status="planning")
        conversation, mission, run, receipt = self.add_merged_lineage(completed)

        report = self.report()

        self.assertEqual(len(report["already_merged"]), 1)
        finding = report["already_merged"][0]
        self.assertEqual(finding["queued_idea_id"], queued.id)
        self.assertEqual(len(finding["evidence"]), 1)
        evidence = finding["evidence"][0]
        self.assertEqual(evidence["matched_idea_id"], completed.id)
        self.assertEqual(
            evidence["matched_idea_lifecycle"]["idea_ids"], [completed.id])
        self.assertEqual(evidence["conversation_id"], conversation.id)
        self.assertEqual(evidence["mission_id"], mission.id)
        self.assertEqual(evidence["run_id"], run.id)
        self.assertEqual(evidence["merge_receipt_id"], receipt.id)
        self.assertEqual(evidence["merge_sha"], "a" * 40)

    def test_own_lifecycle_can_supply_merge_evidence(self):
        queued = self.idea("queued despite historical merged lineage")
        conversation, mission, run, receipt = self.add_merged_lineage(queued)
        # A later re-queued revision is actionable even though an older
        # lifecycle revision retains the canonical completed-work lineage.
        head = self.idea("queued despite historical merged lineage")
        self.graph.put_edge(head.id, queued.id, "supersedes")

        evidence = self.report()["already_merged"][0]["evidence"][0]

        self.assertEqual(evidence["matched_idea_id"], queued.id)
        self.assertEqual(evidence["conversation_id"], conversation.id)
        self.assertEqual(evidence["mission_id"], mission.id)
        self.assertEqual(evidence["run_id"], run.id)
        self.assertEqual(evidence["merge_receipt_id"], receipt.id)

    def test_clean_queue_has_empty_findings(self):
        self.idea("one clean actionable idea")
        self.assertEqual(self.report(), {
            "duplicate_groups": [], "already_merged": [],
        })

    def test_report_does_not_mutate_nodes_or_edges(self):
        self.idea("read only")
        planned = self.idea("planned read only")
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        self.graph.put_edge(conversation.id, planned.id, "derived_from")

        def rows(path):
            with closing(sqlite3.connect(path)) as conn:
                return list(conn.execute(
                    "SELECT id,type,payload,provenance,digest,created_at FROM nodes "
                    "ORDER BY id")), list(conn.execute(
                        "SELECT id,src,dst,type,kind,created_at FROM edges ORDER BY id"))

        before = rows(self.export())
        self.assertEqual((len(before[0]), len(before[1])), (3, 1))

        self.groom()

        # Neither the snapshot groom read nor the native graph changed.
        self.assertEqual(rows(self.path), before)
        self.assertEqual(rows(self.export(Path(self.tmp.name) / "after.sqlite3")), before)

    def test_missing_or_invalid_database_fails_actionably(self):
        missing = Path(self.tmp.name) / "missing.sqlite3"
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertNotEqual(self.tool.groom(missing), 0)
        self.assertIn("cannot read graph database", errors.getvalue())
        self.assertIn(str(missing), errors.getvalue())

    def test_state_root_without_a_native_graph_fails_actionably(self):
        retired = Path(self.tmp.name) / "retired"
        retired.mkdir()
        self.tool.STATE = retired
        errors = io.StringIO()
        with redirect_stderr(errors), mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            self.assertEqual(self.tool.groom(), 1)
        self.assertIn("cannot read graph database", errors.getvalue())
        self.assertIn("native_graph_required", errors.getvalue())
        self.assertEqual(list(retired.iterdir()), [])

    def test_cli_groom_reads_default_state_path_and_emits_json(self):
        home = Path(self.tmp.name) / "home"
        state = home / ".local/state/agent-os-v1"
        state.mkdir(parents=True)
        self.idea("cli fixture")

        def private(path, body):
            path.write_text(body)
            path.chmod(0o600)
            return str(path)

        # The default state root selects this native graph by its marker file.
        private(state / "postgres.json", json.dumps({
            "version": 1, "workspace": str(self.scope.workspace),
            "principal": str(self.scope.principal), "project": str(self.project),
            "host": str(self.identities.host(self.scope.workspace, "groom CLI host")),
            "dsn_file": private(Path(self.tmp.name) / "runtime.dsn", self.runtime_dsn),
            "blobs_dir": str(Path(self.tmp.name) / "blobs")}))

        completed = subprocess.run(
            [sys.executable, "-P", "tools/fastlane.py", "groom"], cwd=ROOT,
            env={**{key: value for key, value in os.environ.items()
                    if key not in ("AGENTOS_STATE_ROOT", "AGENTOS_POSTGRES_CONFIG")},
                 "HOME": str(home)}, capture_output=True,
            text=True)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {
            "duplicate_groups": [], "already_merged": [],
        })


class ScriptLaunchTest(unittest.TestCase):
    """Run as a script, tools/ leads sys.path and tools/operator.py would
    shadow the stdlib operator module unless fastlane drops it first."""

    def launch(self):
        # The child gets its own empty state root: a postgres.json left in
        # the shared root by another module would select native storage.
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = {key: value for key, value in os.environ.items()
               if key not in ("AGENTOS_FASTLANE_REEXEC",
                              "AGENTOS_POSTGRES_CONFIG")}
        env["AGENTOS_STATE_ROOT"] = state.name
        return subprocess.run(
            [sys.executable, "-S", "tools/fastlane.py",
             "definitely-not-a-command"], cwd=ROOT, capture_output=True,
            text=True, env=env)

    def assertUsageExit(self, completed):
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertNotIn("circular import", completed.stderr)
        self.assertNotIn("partially initialized module", completed.stderr)

    def test_script_without_site_or_safe_path_does_not_import_tools_operator(self):
        self.assertUsageExit(self.launch())

    def test_parent_native_storage_selection_does_not_reach_the_child(self):
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        marker = Path(parent.name) / "postgres.json"
        marker.write_text("{}")
        with mock.patch.dict(os.environ, {
                "AGENTOS_STATE_ROOT": parent.name,
                "AGENTOS_POSTGRES_CONFIG": str(marker),
                "AGENTOS_FASTLANE_REEXEC": "1"}):
            self.assertUsageExit(self.launch())

class GateBlockParsingTest(unittest.TestCase):
    """The deploy log's `detail` carries source with braces; a naive
    last-brace scan reads a brace inside a string and reports no block
    when a block exists (observed 2026-07-30)."""

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        (self.state / "logs").mkdir(parents=True)
        self.tool.STATE = self.state
        self.log = self.state / "logs/continuous-deploy.log"
        self.attestation = self.state / "continuous-deploy.json"

    def test_structured_failure_is_read_before_the_log(self):
        self.attestation.write_text(json.dumps({
            "failed_candidate": {
                "commit": "a" * 40,
                "detail": "candidate gate exited 1",
                "failed_at": 500.0,
                "failed_modules": ["test_alpha"],
                "wedged_modules": ["test_beta"],
            },
        }))
        detail = self.tool.gateblock(quiet=True, since=400.0)
        self.assertIn("candidate gate exited 1", detail)
        self.assertIn("test_alpha", detail)
        self.assertIn("test_beta", detail)
        self.assertFalse(self.log.exists())

    def test_structured_failure_older_than_since_does_not_scrape_log(self):
        self.attestation.write_text(json.dumps({
            "failed_candidate": {
                "commit": "a" * 40,
                "detail": "old structured failure",
                "failed_at": 100.0,
            },
        }))
        self.log.write_text(json.dumps({
            "status": "error", "detail": "newer log failure",
        }))
        self.assertEqual(
            self.tool.gateblock(quiet=True, since=200.0), "")

    def test_error_detail_with_braces_is_still_reported(self):
        detail = ('candidate gate failed: if (a) { b(); } else { c(); } '
                  'AssertionError: expected')
        self.log.write_text(
            json.dumps({"status": "unchanged", "commit": "a" * 40})
            + json.dumps({"status": "error", "detail": detail}))
        self.assertIn("AssertionError", self.tool.gateblock(quiet=True))

    def test_healthy_last_record_reports_no_block(self):
        self.log.write_text(
            json.dumps({"status": "error", "detail": "old failure {x}"})
            + json.dumps({"status": "deployed", "commit": "b" * 40}))
        self.assertEqual(self.tool.gateblock(quiet=True), "")

    def test_block_older_than_since_is_not_current(self):
        detail = "candidate gate failed: AssertionError {stale}"
        self.log.write_text(json.dumps({"status": "error", "detail": detail}))
        import os
        old_time = self.log.stat().st_mtime - 600
        os.utime(self.log, (old_time, old_time))
        self.assertEqual(
            self.tool.gateblock(quiet=True, since=old_time + 300), "")
        self.assertIn(
            "AssertionError",
            self.tool.gateblock(quiet=True, since=old_time - 300))

    def test_missing_log_is_not_a_block(self):
        self.assertEqual(self.tool.gateblock(quiet=True), "")


class NativeDriverReexecTest(unittest.TestCase):
    """With native storage selected, the tool must run under the gate
    Python: under the system Python it crashed after a mission had been
    submitted, approved and started (2026-09-14 trial)."""

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.gate = Path(self.tmp.name) / "postgres-python" / "bin" / "python"
        self.gate.parent.mkdir(parents=True)
        self.gate.write_text("#!/bin/sh\n")
        self.tool.GATE_PYTHON = self.gate

    def _no_psycopg(self):
        real_import = __import__
        def fake(name, *args, **kwargs):
            if name == "psycopg":
                raise ImportError("no driver")
            return real_import(name, *args, **kwargs)
        return mock.patch("builtins.__import__", side_effect=fake)

    def test_reexecs_under_gate_python_when_driver_is_missing(self):
        with mock.patch("agentos.storage.runtime.selected_config", return_value="/x/postgres.json"), \
                self._no_psycopg(), mock.patch.object(self.tool.os, "execve") as execve, \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTOS_FASTLANE_REEXEC", None)
            self.tool.ensure_native_driver(["/repo/tools/fastlane.py", "state", "m1"])
        execve.assert_called_once()
        executable, argv, env = execve.call_args.args
        self.assertEqual(executable, str(self.gate))
        self.assertEqual(argv, [str(self.gate), "/repo/tools/fastlane.py", "state", "m1"])
        self.assertEqual(env["AGENTOS_FASTLANE_REEXEC"], "1")

    def test_gate_python_without_driver_refuses_instead_of_looping(self):
        # The venv python resolves to the same binary as the system python;
        # identity is the interpreter prefix, and the re-exec marker guards
        # the second hop.
        for prefix, marker in ((str(self.gate.parent.parent), None), ("/other", "1")):
            with self.subTest(prefix=prefix, marker=marker), \
                    mock.patch("agentos.storage.runtime.selected_config", return_value="/x/postgres.json"), \
                    self._no_psycopg(), mock.patch.object(self.tool.sys, "prefix", prefix), \
                    mock.patch.dict(os.environ, {"AGENTOS_FASTLANE_REEXEC": marker} if marker else {}, clear=False), \
                    mock.patch.object(self.tool.os, "execve") as execve:
                if not marker:
                    os.environ.pop("AGENTOS_FASTLANE_REEXEC", None)
                with self.assertRaises(SystemExit) as raised:
                    self.tool.ensure_native_driver(["fastlane.py", "state", "m1"])
            self.assertIn("has no PostgreSQL driver", str(raised.exception))
            execve.assert_not_called()

    def test_no_reexec_without_native_storage_or_with_driver_present(self):
        with mock.patch("agentos.storage.runtime.selected_config", return_value=None), \
                self._no_psycopg(), mock.patch.object(self.tool.os, "execve") as execv:
            self.tool.ensure_native_driver(["fastlane.py", "state", "m1"])
        execv.assert_not_called()
        fake_driver = types.ModuleType("psycopg")
        with mock.patch("agentos.storage.runtime.selected_config", return_value="/x/postgres.json"), \
                mock.patch.dict("sys.modules", {"psycopg": fake_driver}), \
                mock.patch.object(self.tool.os, "execve") as execv:
            self.tool.ensure_native_driver(["fastlane.py", "state", "m1"])
        execv.assert_not_called()

    def test_missing_gate_python_is_a_named_refusal(self):
        self.tool.GATE_PYTHON = Path(self.tmp.name) / "absent" / "python"
        with mock.patch("agentos.storage.runtime.selected_config", return_value="/x/postgres.json"), \
                self._no_psycopg(), mock.patch.dict(os.environ, {}, clear=False), \
                self.assertRaises(SystemExit) as raised:
            os.environ.pop("AGENTOS_FASTLANE_REEXEC", None)
            self.tool.ensure_native_driver(["fastlane.py", "state", "m1"])
        self.assertIn("gate Python is missing", str(raised.exception))


class ShipServerPreflightTest(unittest.TestCase):
    """ship's guard verdict is server truth: the SPEC_READY view carries the
    same preflight findings approve would enforce, and ship mirrors them —
    refusing on blocking findings, quoting the server's own messages, never
    recomputing a check."""

    def setUp(self):
        self.tool = load_tool()
        submit_through_mcp(self.tool)
        # Base drift-gate health has its own coverage
        # (DriftGateBaseFailureTest); these tests pin only the server-mirror
        # contract, so the local base check is stubbed green.
        self.tool._drift_gate_base_failures = (
            lambda request, repo_root=None: [])
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spec_path = Path(self.tmp.name) / "spec.json"
        self.spec_path.write_text(json.dumps({
            "spec": {
                "writable_paths": [],
                "verification_commands": ["python3 -m unittest tests.test_x"],
            },
        }))

    def mcp_router(self, preflight):
        calls = []

        def route(tool, args=None):
            calls.append(tool)
            if tool == "submit_spec":
                return {"state": "SPEC_READY", "mission_id": "01TEST"}
            if tool == "show_mission":
                return {
                    "mission_digest": "sha256:digest",
                    "mission": {"repository": {"base_commit": "a" * 40}},
                    "preflight": preflight,
                }
            if tool == "cancel_mission":
                return {"state": "CANCELLED"}
            if tool == "approve_mission":
                return {"state": "APPROVED"}
            if tool == "start_run":
                return {"state": "RUNNING"}
            self.fail(f"unexpected MCP call: {tool}")

        return route, calls

    def test_ship_refuses_on_server_blocking_finding_and_quotes_it(self):
        findings = [{
            "code": "candidate_mutating_module", "severity": "blocking",
            "message": ("verification command #1 names candidate-mutating "
                        "test module(s) test_server, which cannot run inside "
                        "contained verification"),
        }]
        route, calls = self.mcp_router(findings)
        with mock.patch.object(self.tool, "mcp", side_effect=route), \
                redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            self.tool.ship(str(self.spec_path))
        message = str(raised.exception)
        self.assertIn("server's verification preflight", message)
        self.assertIn("candidate-mutating", message)
        self.assertIn("test_server", message)
        self.assertNotIn("approve_mission", calls)
        self.assertIn("cancel_mission", calls)

    def test_cancellation_reason_quotes_the_server_finding(self):
        findings = [{
            "code": "unregistered_test_lane", "severity": "blocking",
            "message": ("writable path `tests/test_new_lane.py` adds a test "
                        "module the deploy gate cannot see"),
        }]
        cancelled = {}

        def route(tool, args=None):
            if tool == "cancel_mission":
                cancelled.update(args or {})
                return {"state": "CANCELLED"}
            base_route, _ = self.mcp_router(findings)
            return base_route(tool, args)

        with mock.patch.object(self.tool, "mcp", side_effect=route), \
                redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit):
            self.tool.ship(str(self.spec_path))
        self.assertEqual(cancelled.get("mission_id"), "01TEST")
        self.assertIn("server preflight", cancelled.get("reason", ""))
        self.assertIn("deploy gate cannot see", cancelled.get("reason", ""))

    def test_ship_proceeds_when_server_preflight_is_clean(self):
        route, calls = self.mcp_router([])
        run_result = subprocess.CompletedProcess(
            [], 0, stdout="a" * 40 + "\n", stderr="")
        with mock.patch.object(self.tool, "mcp", side_effect=route), \
                mock.patch.object(
                    self.tool.subprocess, "run", return_value=run_result), \
                mock.patch.object(
                    self.tool, "latest_state",
                    return_value=("RUNNING", "run_started", "")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(self.tool.ship(str(self.spec_path)), 0)
        self.assertIn("approve_mission", calls)

    def test_ship_forwards_top_level_origin_idea_unchanged(self):
        request = json.loads(self.spec_path.read_text())
        request["origin_idea"] = "01QUEUEDIDEA"
        self.spec_path.write_text(json.dumps(request))
        route, _calls = self.mcp_router([])
        submitted = {}

        def capture(tool, args=None):
            if tool == "submit_spec":
                submitted.update(args or {})
            return route(tool, args)

        run_result = subprocess.CompletedProcess(
            [], 0, stdout="a" * 40 + "\n", stderr="")
        with mock.patch.object(self.tool, "mcp", side_effect=capture), \
                mock.patch.object(
                    self.tool.subprocess, "run", return_value=run_result), \
                mock.patch.object(
                    self.tool, "latest_state",
                    return_value=("RUNNING", "run_started", "")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(self.tool.ship(str(self.spec_path)), 0)
        self.assertEqual(submitted["origin_idea"], "01QUEUEDIDEA")

    def test_warnings_print_but_do_not_block(self):
        findings = [{
            "code": "negated_check", "severity": "warning",
            "message": "verification command #1 negates `flake8`: weaker green",
        }]
        route, calls = self.mcp_router(findings)
        run_result = subprocess.CompletedProcess(
            [], 0, stdout="a" * 40 + "\n", stderr="")
        output = io.StringIO()
        with mock.patch.object(self.tool, "mcp", side_effect=route), \
                mock.patch.object(
                    self.tool.subprocess, "run", return_value=run_result), \
                mock.patch.object(
                    self.tool, "latest_state",
                    return_value=("RUNNING", "run_started", "")), \
                redirect_stdout(output):
            self.assertEqual(self.tool.ship(str(self.spec_path)), 0)
        self.assertIn("approve_mission", calls)
        self.assertIn("NOTE preflight warning", output.getvalue())
        self.assertIn("weaker green", output.getvalue())


class _FakeSpecResponse:
    def __init__(self, payload: bytes, headers: dict):
        self.payload = payload
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return self.payload


class _FakeSpecServer:
    """POST /specs with the server's idempotency envelope, socket-free.

    A first request under a key executes (creates one mission) and stores
    its response; a repeat of the same key and body replays it. With
    ``time_out_first`` the first request commits server-side and then the
    client's read times out, the ambiguous case a replay must resolve.
    """

    def __init__(self, *, time_out_first: bool = False):
        self.time_out_first = time_out_first
        self.posts: list[tuple[str, bytes]] = []
        self.stored: dict[str, tuple[bytes, bytes]] = {}
        self.missions: list[str] = []

    def __call__(self, request, timeout=None):
        assert request.get_method() == "POST", request.get_method()
        assert request.full_url.endswith("/specs"), request.full_url
        key = request.get_header("Idempotency-key")
        body = request.data
        self.posts.append((key, body))
        if key in self.stored:
            stored_body, response = self.stored[key]
            assert stored_body == body, "same key bound to a different body"
            return _FakeSpecResponse(response, {"Idempotency-Replayed": "true"})
        mission_id = f"01MISSION{len(self.missions)}"
        self.missions.append(mission_id)
        response = json.dumps(
            {"state": "SPEC_READY", "mission_id": mission_id}).encode()
        self.stored[key] = (body, response)
        if self.time_out_first and len(self.posts) == 1:
            raise TimeoutError("timed out")
        return _FakeSpecResponse(response, {})


class SubmitIdempotencyTest(unittest.TestCase):
    """ship sends one Idempotency-Key per logical submission and replays the
    identical request under it once when the first POST times out."""

    def setUp(self):
        self.tool = load_tool()
        self.tool._drift_gate_base_failures = (
            lambda request, repo_root=None: [])
        self.tmp = tempfile.TemporaryDirectory(
            dir=os.environ.get("AGENTOS_STATE_ROOT") or None)
        self.addCleanup(self.tmp.cleanup)
        self.tool.STATE = Path(self.tmp.name) / "state"
        self.spec_path = Path(self.tmp.name) / "spec.json"
        self.spec_path.write_text(json.dumps({
            "repo_root": "/srv/repo",
            "spec": {"goal": "idempotent ship", "writable_paths": [],
                     "verification_commands": []},
        }))

    def mcp_route(self, tool, args=None):
        if tool == "show_mission":
            return {
                "mission_digest": "sha256:digest",
                "mission": {"repository": {"base_commit": "a" * 40}},
                "preflight": [],
            }
        if tool == "approve_mission":
            return {"state": "APPROVED"}
        if tool == "start_run":
            return {"state": "RUNNING"}
        self.fail(f"unexpected MCP call: {tool}")

    def ship(self, server):
        output = io.StringIO()
        run_result = subprocess.CompletedProcess(
            [], 0, stdout="a" * 40 + "\n", stderr="")
        with mock.patch("urllib.request.urlopen", side_effect=server), \
                mock.patch.object(self.tool, "mcp", side_effect=self.mcp_route), \
                mock.patch.object(
                    self.tool, "_canonical_submission_root",
                    return_value="/srv/repo"), \
                mock.patch.object(self.tool, "_sync_resolved_repo"), \
                mock.patch.object(
                    self.tool.subprocess, "run", return_value=run_result), \
                mock.patch.object(
                    self.tool, "latest_state",
                    return_value=("RUNNING", "run_started", "")), \
                redirect_stdout(output):
            code = self.tool.ship(str(self.spec_path), allow_duplicate=True)
        return code, output.getvalue()

    def stored_keys(self):
        return json.loads(
            (self.tool.STATE / self.tool.IDEMPOTENCY_FILE).read_text())

    def test_timed_out_post_replays_once_with_the_same_key_and_body(self):
        server = _FakeSpecServer(time_out_first=True)
        code, output = self.ship(server)
        self.assertEqual(code, 0)
        self.assertEqual(len(server.posts), 2)
        (first_key, first_body), (second_key, second_body) = server.posts
        self.assertEqual(first_key, second_key)
        self.assertEqual(first_body, second_body)
        self.assertEqual({key for key, _ in server.posts}, {first_key})
        self.assertRegex(first_key, r"^[0-9a-f]{32}$")
        self.assertEqual(server.missions, ["01MISSION0"])
        self.assertIn("SPEC_READY 01MISSION0", output)
        self.assertIn(f"Idempotency-Key {first_key} replayed=yes", output)
        stored = self.stored_keys()
        self.assertEqual(len(stored), 1)
        (digest, entry), = stored.items()
        self.assertTrue(digest.startswith("sha256:"))
        self.assertEqual(entry["key"], first_key)
        self.assertEqual(entry["status"], "accepted")
        self.assertEqual(entry["replayed"], "yes")
        self.assertEqual(entry["mission_id"], "01MISSION0")
        sent = json.loads(first_body)
        self.assertEqual(sent["spec"]["goal"], "idempotent ship")
        self.assertEqual(sent["repo_root"], "/srv/repo")

    def test_second_ship_of_the_same_body_gets_a_fresh_key(self):
        server = _FakeSpecServer()
        self.assertEqual(self.ship(server)[0], 0)
        first = self.stored_keys()
        code, output = self.ship(server)
        self.assertEqual(code, 0)
        second = self.stored_keys()
        self.assertEqual(len(server.posts), 2)
        (first_key, first_body), (second_key, second_body) = server.posts
        self.assertNotEqual(first_key, second_key)
        self.assertEqual(first_body, second_body)
        self.assertEqual(server.missions, ["01MISSION0", "01MISSION1"])
        self.assertIn(f"Idempotency-Key {second_key} replayed=no", output)
        self.assertEqual(first.keys(), second.keys())
        (digest,) = second
        self.assertEqual(first[digest]["key"], first_key)
        self.assertEqual(second[digest]["key"], second_key)

    def test_replay_that_also_times_out_refuses_without_a_new_key(self):
        def always_time_out(request, timeout=None):
            server.posts.append((request.get_header("Idempotency-key"),
                                 request.data))
            raise TimeoutError("timed out")

        server = _FakeSpecServer()
        with self.assertRaises(SystemExit) as raised:
            self.ship(always_time_out)
        self.assertEqual(len(server.posts), 2)
        self.assertEqual(len({key for key, _ in server.posts}), 1)
        self.assertIn("list_missions", str(raised.exception))
        (entry,) = self.stored_keys().values()
        self.assertEqual(entry["status"], "ambiguous")


class ShipDuplicateGuardTest(unittest.TestCase):
    """ship refuses a spec whose exact goal already has an active mission."""

    GOAL = "Show native usage per model on the System page"

    def setUp(self):
        self.tool = load_tool()
        submit_through_mcp(self.tool)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spec_path = Path(self.tmp.name) / "spec.json"
        self.spec_path.write_text(json.dumps({"spec": {"goal": self.GOAL}}))

    def ship_with(self, missions, **kwargs):
        calls = []

        def route(tool, args=None):
            calls.append(tool)
            if tool == "list_missions":
                if isinstance(missions, BaseException):
                    raise missions
                return {"missions": missions}
            raise AssertionError("shipped")

        with mock.patch.object(self.tool, "mcp", side_effect=route), \
                mock.patch.object(self.tool, "_drift_gate_base_failures",
                                  return_value=[]), \
                redirect_stdout(io.StringIO()) as out:
            try:
                code = self.tool.ship(str(self.spec_path), **kwargs)
            except AssertionError:
                code = "shipped"
        return code, calls, out.getvalue()

    def test_active_mission_with_the_same_goal_refuses_before_submission(self):
        code, calls, out = self.ship_with(
            [{"mission_id": "01ACTIVE", "state": "VERIFYING", "goal": self.GOAL}])
        self.assertEqual(code, 2)
        self.assertEqual(calls, ["list_missions"])
        self.assertIn("01ACTIVE", out)
        self.assertIn("VERIFYING", out)

    def test_terminal_or_different_missions_still_ship(self):
        for missions in (
                [{"mission_id": "01DONE", "state": "MERGED", "goal": self.GOAL}],
                [{"mission_id": "01OTHER", "state": "RUNNING", "goal": "Another goal"}],
                []):
            with self.subTest(missions=missions):
                self.assertEqual(self.ship_with(missions)[0], "shipped")

    def test_allow_duplicate_skips_the_lookup(self):
        code, calls, _ = self.ship_with(
            [{"mission_id": "01ACTIVE", "state": "RUNNING", "goal": self.GOAL}],
            allow_duplicate=True)
        self.assertEqual(code, "shipped")
        self.assertNotIn("list_missions", calls)

    def test_lookup_failure_warns_and_ships(self):
        code, _, out = self.ship_with(SystemExit("list_missions: unparseable"))
        self.assertEqual(code, "shipped")
        self.assertIn("duplicate check skipped", out)


class CanonicalShipGuardTest(unittest.TestCase):
    """ship's remaining client-side file reads — the surface-guard advisory
    print and the base-movement inspection — must read the checkout that
    submit_spec will observe. The guard VERDICTS themselves are server-side
    (ShipServerPreflightTest); only these reads stay local."""

    def setUp(self):
        self.tool = load_tool()
        submit_through_mcp(self.tool)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.caller = self.root / "caller"
        self.canonical = self.root / "canonical"
        for checkout in (self.caller, self.canonical):
            (checkout / "tools").mkdir(parents=True)
            (checkout / "tests").mkdir()
        self.spec_path = self.root / "spec.json"

    def write_spec(self, paths, commands=None):
        self.spec_path.write_text(json.dumps({
            "repo_root": str(self.caller),
            "spec": {
                "writable_paths": paths,
                "verification_commands": commands or [],
            },
        }))

    def successful_mcp(self, tool, _args=None):
        if tool == "submit_spec":
            return {"state": "SPEC_READY", "mission_id": "01CANONICAL"}
        if tool == "show_mission":
            return {
                "mission_digest": "sha256:digest",
                "mission": {"repository": {"base_commit": "a" * 40}},
                "preflight": [],
            }
        if tool == "approve_mission":
            return {"state": "APPROVED"}
        if tool == "start_run":
            return {"state": "RUNNING"}
        self.fail(f"unexpected MCP call: {tool}")

    def test_surface_guard_advisories_use_canonical_files(self):
        (self.caller / "tests/test_work_calibration.py").write_text(
            'self.assertNotIn("CALLER", value)\n')
        (self.canonical / "tests/test_work_calibration.py").write_text(
            'self.assertNotIn("CANONICAL", value)\n')
        self.write_spec(["agentos/web/work.js"])

        completed = subprocess.CompletedProcess(
            [], 0, stdout="a" * 40 + "\n", stderr="")
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "_canonical_submission_root",
                return_value=str(self.canonical)), \
                mock.patch.object(self.tool, "_sync_resolved_repo"), \
                mock.patch.object(
                    self.tool, "mcp", side_effect=self.successful_mcp), \
                mock.patch.object(
                    self.tool.subprocess, "run", return_value=completed), \
                mock.patch.object(
                    self.tool, "latest_state",
                    return_value=("RUNNING", "run_started", "")), \
                redirect_stdout(output):
            self.assertEqual(self.tool.ship(str(self.spec_path)), 0)
        self.assertIn("CANONICAL", output.getvalue())
        self.assertNotIn("CALLER", output.getvalue())

    def test_base_movement_inspection_uses_canonical_checkout(self):
        self.write_spec(["agentos/web/work.js"])
        base = "a" * 40
        tip = "b" * 40

        def mcp_result(tool, _args=None):
            if tool == "submit_spec":
                return {"state": "SPEC_READY", "mission_id": "01STALE"}
            if tool == "show_mission":
                return {
                    "mission_digest": "sha256:digest",
                    "mission": {"repository": {"base_commit": base}},
                }
            if tool == "cancel_mission":
                return {"state": "CANCELLED"}
            self.fail(f"unexpected MCP call: {tool}")

        calls = []

        def git_result(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(argv, 0, tip + "\n", "")
            if argv[:2] == ["git", "diff"]:
                return subprocess.CompletedProcess(
                    argv, 0, "agentos/web/work.js\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(
                self.tool, "_canonical_submission_root",
                return_value=str(self.canonical)) as resolve, \
                mock.patch.object(self.tool, "_sync_resolved_repo"), \
                mock.patch.object(self.tool, "mcp", side_effect=mcp_result), \
                mock.patch.object(
                    self.tool.subprocess, "run", side_effect=git_result), \
                redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit):
            self.tool.ship(str(self.spec_path))

        resolve.assert_called_once_with(str(self.caller))
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call[1]["cwd"] == self.canonical
                            for call in calls))


class SurfaceGuardTest(unittest.TestCase):
    """assertNotIn guards in the calibration tests are recorded product
    decisions. ship surfaces them for web specs so an author cannot
    relitigate one unknowingly. (The original visual-card guard was
    deliberately replaced by the owner's 2026-07-30 ruling — Library
    gained accepted Visuals — which is exactly how a guard should die.)"""

    def setUp(self):
        self.tool = load_tool()

    def test_web_spec_surfaces_the_recorded_guards(self):
        guards = self.tool.surface_guards(
            {"spec": {"writable_paths": ["agentos/web/work.js"]}})
        self.assertTrue(guards)
        self.assertTrue(any("Use in Work" in guard for guard in guards))

    def test_non_web_spec_is_not_noised(self):
        self.assertEqual(
            self.tool.surface_guards(
                {"spec": {"writable_paths": ["agentos/service.py"]}}), [])


class TerminalStateTest(unittest.TestCase):
    def test_terminal_set_matches_the_lifecycle_contract(self):
        tool = load_tool()
        self.assertEqual(
            tool.TERMINAL,
            {"CANCELLED", "FAILED", "RECOVERY_REQUIRED", "MERGED"})


class OneShotStateTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_known_mission_prints_one_machine_readable_line(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "latest_state",
                return_value=("MERGED", "merged", "")), \
                redirect_stdout(output):
            result = self.tool.state("01KNOWN")
        self.assertEqual(result, 0)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        # The server cannot be asked in this fixture, so the assurance
        # disposition is honestly unknown — never a fabricated verdict.
        self.assertEqual(json.loads(output.getvalue()), {
            "state": "MERGED", "merged": True, "blocked_reason": "",
            "assurance": {"verification": "unknown", "review": "unknown"},
        })

    def test_unknown_mission_prints_one_line_and_exits_nonzero(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "latest_state", return_value=(None, "", "")), \
                redirect_stdout(output):
            result = self.tool.state("01MISSING")
        self.assertNotEqual(result, 0)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertEqual(json.loads(output.getvalue())["state"], None)


class AssuranceDispositionTest(unittest.TestCase):
    """watch/state must state gate assurance truthfully: a fast-path
    mission whose verification and review were skipped reads SKIPPED,
    never language implying a completed gate (the #583 failure shape:
    REVIEWING (review_begin) then MERGED reported as if verified and
    reviewer-approved when both gates were skipped)."""

    def setUp(self):
        self.tool = load_tool()

    def show(self, evidence, review):
        return {
            "run_id": "01RUN",
            "events": [
                {"state": "REVIEWING", "trigger": "review_begin",
                 "run_id": "01RUN"},
                {"state": "MERGED", "trigger": "merged", "run_id": "01RUN"},
            ],
            "evidence": evidence,
            "review": review,
        }

    def fast_path_show(self):
        # The actual #583 shape: evidence.passed null, both gates recorded
        # skipped under workflow.mode=fast, and no binding review at all.
        return self.show(
            {"passed": None,
             "skipped": {"verification": True, "review": True,
                         "reason": "workflow.mode=fast"}},
            None)

    def run_watch(self, show_payload):
        output = io.StringIO()
        states = [("REVIEWING", "review_begin", ""), ("MERGED", "merged", "")]
        stub_time = types.SimpleNamespace(
            monotonic=mock.Mock(side_effect=[0.0, 1.0]),
            sleep=mock.Mock(), strftime=time.strftime)
        with mock.patch.object(
                self.tool, "latest_state", side_effect=states), \
                mock.patch.object(
                    self.tool, "mcp", return_value=show_payload), \
                mock.patch.object(self.tool, "time", stub_time), \
                redirect_stdout(output):
            result = self.tool.watch(
                "01ASSURANCE", poll_seconds=0, observation_seconds=60)
        return result, output.getvalue()

    def run_state(self, show_payload):
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "latest_state",
                return_value=("MERGED", "merged", "")), \
                mock.patch.object(
                    self.tool, "mcp", return_value=show_payload), \
                redirect_stdout(output):
            result = self.tool.state("01ASSURANCE")
        return result, json.loads(output.getvalue())

    def test_fast_path_watch_states_skipped_from_the_first_known_line(self):
        result, text = self.run_watch(self.fast_path_show())
        self.assertEqual(result, 0)
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIn("verification: SKIPPED (fast lane)", line)
            self.assertIn("review: SKIPPED (fast lane)", line)
        self.assertNotIn("approved", text)
        self.assertNotIn("passed", text)

    def test_fast_path_state_json_carries_skipped_dispositions(self):
        result, payload = self.run_state(self.fast_path_show())
        self.assertEqual(result, 0)
        self.assertEqual(payload["assurance"], {
            "verification": "skipped_fast_lane",
            "review": "skipped_fast_lane",
        })
        self.assertNotIn("approved", json.dumps(payload))

    def test_guarded_pass_and_approval_carry_no_skip_wording(self):
        guarded = self.show(
            {"passed": True, "skipped": {}},
            {"approve": True, "blockers": []})
        result, text = self.run_watch(guarded)
        self.assertEqual(result, 0)
        self.assertIn("verification: passed", text)
        self.assertIn("review: approved", text)
        self.assertNotIn("SKIPPED", text)
        result, payload = self.run_state(guarded)
        self.assertEqual(result, 0)
        self.assertEqual(payload["assurance"],
                         {"verification": "passed", "review": "approved"})

    def test_failed_verification_and_blocked_review_stay_distinguishable(self):
        failed = self.show(
            {"passed": False, "skipped": {}},
            {"approve": False, "blockers": ["breaks the gate"]})
        result, text = self.run_watch(failed)
        self.assertEqual(result, 0)
        self.assertIn("verification: failed", text)
        self.assertIn("review: blocked", text)
        self.assertNotIn("SKIPPED", text)
        blockers_only = self.show(
            {"passed": True, "skipped": {}},
            {"approve": None, "blockers": ["unaddressed"]})
        result, payload = self.run_state(blockers_only)
        self.assertEqual(result, 0)
        self.assertEqual(payload["assurance"],
                         {"verification": "passed", "review": "blocked"})

    def test_unreachable_server_reports_unknown_never_fabricated(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "latest_state",
                return_value=("MERGED", "merged", "")), \
                mock.patch.object(
                    self.tool, "mcp", side_effect=SystemExit("offline")), \
                redirect_stdout(output):
            result = self.tool.state("01ASSURANCE")
        self.assertEqual(result, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["assurance"],
                         {"verification": "unknown", "review": "unknown"})


class LineageTest(NativeGraphCase):
    """lineage reads the report snapshot of the native graph that the
    state root selects."""

    def setUp(self):
        super().setUp()
        self.tool = load_tool()
        self.state = self.configure_native_state()
        self.tool.STATE = self.state
        events = [
            ("01EVENT3", {"mission": "01MISSION", "state": "RUNNING",
                          "trigger": "run_started", "actor": "driver"}),
            ("01EVENT1", {"mission": "01MISSION", "state": "SPEC_READY",
                          "trigger": "spec_submitted", "actor": "owner"}),
            ("01EVENT2", {"mission": "01MISSION", "state": "APPROVED",
                          "trigger": "approved", "actor": "owner"}),
            ("01OTHER", {"mission": "01OTHER", "state": "FAILED",
                         "trigger": "failed", "actor": "other"}),
        ]
        for node_id, payload in events:
            self.graph.put_node("Event", payload, {"creator": "test"},
                                node_id=node_id)

    def test_prints_mission_events_in_id_order(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = self.tool.main(
                ["fastlane.py", "lineage", "01MISSION"])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "SPEC_READY\tspec_submitted\towner",
            "APPROVED\tapproved\towner",
            "RUNNING\trun_started\tdriver",
        ])

    def test_unknown_mission_exits_nonzero(self):
        with redirect_stdout(io.StringIO()), \
                mock.patch.object(self.tool.sys, "stderr", io.StringIO()):
            result = self.tool.main(
                ["fastlane.py", "lineage", "01MISSING"])
        self.assertNotEqual(result, 0)

    def test_opens_graph_with_read_only_uri(self):
        output = io.StringIO()
        with mock.patch("sqlite3.connect", wraps=sqlite3.connect) as connect, \
                redirect_stdout(output):
            self.assertEqual(self.tool.lineage("01MISSION"), 0)
        # The export writes its own file; lineage opens that snapshot only
        # read-only, and never a SQLite graph in the state root.
        readers = [call for call in connect.call_args_list
                   if str(call.args[0]).startswith("file:")]
        self.assertEqual(len(readers), 1)
        self.assertTrue(readers[0].args[0].endswith("?mode=ro"))
        self.assertEqual(readers[0].kwargs, {"uri": True, "timeout": 10})
        self.assertFalse((self.state / "graph.sqlite3").exists())

    def test_a_state_root_without_a_native_graph_is_refused(self):
        from agentos.report_graph import ReportGraphError
        retired = self.root / "retired"
        retired.mkdir()
        self.tool.STATE = retired
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            with self.assertRaisesRegex(ReportGraphError, "native_graph_required"):
                self.tool.lineage("01MISSION")
        self.assertEqual(list(retired.iterdir()), [])


class WatchdogObservationTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_watch_reports_liveness_but_only_terminal_truth_ends_it(self):
        output = io.StringIO()
        states = [
            ("RUNNING", "launch", ""),
            ("RUNNING", "launch", ""),
            ("MERGED", "merged", ""),
        ]
        stub_time = types.SimpleNamespace(
            monotonic=mock.Mock(side_effect=[0.0, 61.0, 62.0]),
            sleep=mock.Mock(), strftime=time.strftime)
        with mock.patch.object(
                self.tool, "latest_state", side_effect=states), \
                mock.patch.object(self.tool, "time", stub_time), \
                mock.patch.object(self.tool, "_run_binding", return_value={}), \
                redirect_stdout(output):
            result = self.tool.watch(
                "01WATCH", poll_seconds=0, observation_seconds=60)
        self.assertEqual(result, 0)
        self.assertEqual(stub_time.sleep.call_count, 2)
        self.assertIn("watchdog · RUNNING", output.getvalue())
        self.assertNotIn("timed out", output.getvalue().casefold())

    def test_watch_sleep_count_is_immune_to_concurrent_real_sleep_calls(self):
        """A neighboring thread hammering the real time.sleep must not
        inflate this test's stub sleep count: proves self.tool.time is a
        module-local stub, not the process-global time module."""
        output = io.StringIO()
        states = [
            ("RUNNING", "launch", ""),
            ("RUNNING", "launch", ""),
            ("MERGED", "merged", ""),
        ]
        stub_time = types.SimpleNamespace(
            monotonic=mock.Mock(side_effect=[0.0, 61.0, 62.0]),
            sleep=mock.Mock(), strftime=time.strftime)
        stop = threading.Event()

        def hammer():
            while not stop.is_set():
                time.sleep(0.001)

        thread = threading.Thread(target=hammer)
        thread.start()
        try:
            with mock.patch.object(
                    self.tool, "latest_state", side_effect=states), \
                    mock.patch.object(self.tool, "time", stub_time), \
                    mock.patch.object(
                        self.tool, "_run_binding", return_value={}), \
                    redirect_stdout(output):
                result = self.tool.watch(
                    "01WATCH", poll_seconds=0, observation_seconds=60)
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertEqual(result, 0)
        self.assertEqual(stub_time.sleep.call_count, 2)

    def test_deployed_keeps_observing_until_target_is_really_ready(self):
        target = "abcdef12"
        output = io.StringIO()
        stub_time = types.SimpleNamespace(
            time=time.time,
            monotonic=mock.Mock(side_effect=[61.0, 122.0]),
            sleep=mock.Mock(), strftime=time.strftime)
        with mock.patch.object(
                self.tool, "_readiness",
                side_effect=[OSError("offline"), ("12345678", "ready"),
                             (target, "ready")]), \
                mock.patch.object(self.tool, "gateblock", return_value=""), \
                mock.patch.object(self.tool, "time", stub_time), \
                redirect_stdout(output):
            result = self.tool.deployed(
                target, poll_seconds=0, observation_seconds=60)
        self.assertEqual(result, 0)
        self.assertEqual(stub_time.sleep.call_count, 2)
        self.assertIn("watchdog · awaiting", output.getvalue())
        self.assertIn(f"DEPLOYED {target}", output.getvalue())

    def test_deployed_stops_on_real_gate_block_not_elapsed_time(self):
        stub_time = types.SimpleNamespace(
            time=time.time, monotonic=mock.Mock(), sleep=mock.Mock(),
            strftime=time.strftime)
        with mock.patch.object(
                self.tool, "_readiness", return_value=("12345678", "ready")), \
                mock.patch.object(
                    self.tool, "gateblock", return_value="candidate gate exited 1"), \
                mock.patch.object(self.tool, "time", stub_time), \
                redirect_stdout(io.StringIO()):
            result = self.tool.deployed("abcdef12")
        self.assertEqual(result, 2)
        stub_time.sleep.assert_not_called()


class _StubLandingHandle:
    def __init__(self):
        self.released = 0

    def release(self):
        self.released += 1


def _stub_landing_lock(case, tool):
    """Unit tests must not flock the live state root."""
    case.landing_handle = _StubLandingHandle()
    patcher = mock.patch.object(
        tool, "_landing_lock", return_value=case.landing_handle)
    patcher.start()
    case.addCleanup(patcher.stop)


class LandCleanConfirmationTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        _stub_landing_lock(self, self.tool)
        self.commits = ["a" * 40, "b" * 40]

    def run_result(self, argv, **_kwargs):
        if argv[:3] == ["git", "log", "--format=%H"]:
            # git log is newest first; landclean displays oldest first.
            return subprocess.CompletedProcess(
                argv, 0, stdout="\n".join(reversed(self.commits)) + "\n",
                stderr="")
        if argv[:3] == ["git", "show", "-s"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"subject {argv[-1][0]}\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def test_refuses_unconfirmed_multi_commit_set_after_naming_it(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=self.run_result), \
                redirect_stdout(output):
            result = self.tool.landclean()
        self.assertEqual(result, 3)
        text = output.getvalue()
        self.assertIn(self.commits[0], text)
        self.assertIn(self.commits[1], text)
        self.assertIn("no confirmation", text)

    def merge_parents(self, main_parent):
        merge, side = self.commits[1], "m" * 40

        def run_result(argv, **kwargs):
            if argv[:3] == ["git", "rev-list", "--parents"] and argv[-1] == merge:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=f"{merge} {self.commits[0]} {side}\n", stderr="")
            if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
                on_main = argv[3] == side and main_parent
                return subprocess.CompletedProcess(argv, 0 if on_main else 1, stdout="", stderr="")
            return self.run_result(argv, **kwargs)
        return run_result

    def test_refuses_a_set_that_merges_main_into_the_work_branch(self):
        output = io.StringIO()
        with mock.patch.object(self.tool.subprocess, "run", side_effect=self.merge_parents(True)), \
                redirect_stdout(output):
            result = self.tool.landclean(expected_count=2)
        self.assertEqual(result, 3)
        self.assertIn(f"{self.commits[1]} merge main into the work branch", output.getvalue())

    def test_a_merge_of_a_side_branch_is_not_a_merge_of_main(self):
        with mock.patch.object(self.tool.subprocess, "run", side_effect=self.merge_parents(False)):
            self.assertEqual(self.tool._merges_of_main(self.commits), [])

    def test_refuses_foreign_sha_set_after_naming_actual_commits(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=self.run_result), \
                redirect_stdout(output):
            result = self.tool.landclean(expected_commits=["c" * 40])
        self.assertEqual(result, 3)
        self.assertIn(self.commits[0], output.getvalue())
        self.assertIn("does not confirm the set", output.getvalue())

    def test_refreshclis_confirms_the_commit_it_created(self):
        created = "d" * 40

        def refresh_result(argv, **_kwargs):
            if argv[:3] == ["git", "status", "--porcelain"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=" M corpus/clis/codex.txt\n", stderr="")
            if argv[:3] == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=created + "\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=refresh_result), \
                mock.patch.object(
                    self.tool, "landclean", return_value=0) as landclean:
            self.assertEqual(self.tool.refreshclis(), 0)
        landclean.assert_called_once_with(expected_commits=[created])


class SingleProofLandingTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        _stub_landing_lock(self, self.tool)
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tool.STATE = self.state
        self.tool.DEPLOY_JOB_PLIST = self.state / "continuous-deploy.plist"
        self.tool.DEPLOY_JOB_PLIST.write_bytes(plistlib.dumps({"EnvironmentVariables": {
            "DEVELOPER_DIR": "/fixture/CommandLineTools", "PATH": "/fixture/bin",
            "AGENTOS_POSTGRES_CONFIG": "/fixture/secret-config", "FLY_API_TOKEN": "fixture-secret-token"}}))
        self.commit = "a" * 40
        self.calls: list[list[str]] = []
        self.enterContext(mock.patch("agentos.release_checks.gate_contract_identity", return_value="fixture-contract"))

    def landclean_result(self, argv, **_kwargs):
        self.calls.append(list(argv))
        if argv[:3] == ["git", "log", "--format=%H"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=self.commit + "\n", stderr="")
        if argv[:3] == ["git", "show", "-s"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="watchdog repair\n", stderr="")
        if argv[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="git@github.com:btmerr/agent-os-v1.git\n",
                stderr="")
        if argv and argv[0] == self.tool.sys.executable:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="FAIL: real failure\n")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def test_landclean_leaves_the_only_full_gate_to_continuous_deploy(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=self.landclean_result), \
                mock.patch.object(
                    self.tool, "_impacted_lane_gate", return_value=0) as gate, \
                mock.patch.object(
                    self.tool, "_post_push_canonical_handoff",
                    return_value=0) as handoff, \
                redirect_stdout(output):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        full_gate_calls = [call for call in self.calls
                           if call and call[0] == self.tool.sys.executable]
        push_calls = [call for call in self.calls if call[:2] == ["git", "push"]]
        self.assertEqual(full_gate_calls, [])
        gate.assert_called_once()
        handoff.assert_called_once()
        self.assertEqual(len(push_calls), 1)
        self.assertIn("PUSHED", output.getvalue())

    def test_post_push_refresh_failure_preserves_push_success_report(self):
        error = self.tool.CanonicalCheckoutRefreshError(
            "repository.canonical_checkout_dirty",
            "canonical checkout /repo is dirty")
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "handoff_pushed_commit", side_effect=error), \
                redirect_stdout(output):
            result = self.tool._post_push_canonical_handoff(
                Path("/push-repo"), self.commit)

        self.assertEqual(result, 1)
        report = output.getvalue()
        self.assertIn("REMOTE PUSH SUCCEEDED", report)
        self.assertIn("canonical refresh FAILED", report)
        self.assertIn("repository.canonical_checkout_dirty", report)

    def test_landclean_preserves_direct_fast_forward_commit_identity(self):
        def direct_result(argv, **kwargs):
            if argv[:3] == ["git", "rev-list", "--reverse"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=self.commit + "\n", stderr="")
            return self.landclean_result(argv, **kwargs)

        output = io.StringIO()
        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=direct_result), \
                mock.patch.object(
                    self.tool, "_impacted_lane_gate", return_value=0), \
                redirect_stdout(output):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        self.assertIn(
            ["git", "reset", "--hard", self.commit], self.calls)
        self.assertFalse(any(
            call[:3] == ["git", "cherry-pick", "-x"]
            for call in self.calls
        ))
        self.assertIn("preserving exact commit identities", output.getvalue())

    def test_landclean_cherry_picks_when_main_is_not_an_ancestor(self):
        def divergent_result(argv, **kwargs):
            if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
                self.calls.append(list(argv))
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="")
            return self.landclean_result(argv, **kwargs)

        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=divergent_result), \
                mock.patch.object(
                    self.tool, "_impacted_lane_gate", return_value=0), \
                redirect_stdout(io.StringIO()):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        self.assertIn(
            ["git", "cherry-pick", "-x", self.commit], self.calls)
        self.assertFalse(any(
            call[:3] == ["git", "reset", "--hard"]
            for call in self.calls
        ))

    def test_landclean_red_impacted_lane_gate_refuses_the_push(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=self.landclean_result), \
                mock.patch.object(
                    self.tool, "_impacted_lane_gate", return_value=3), \
                redirect_stdout(output):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 3)
        push_calls = [call for call in self.calls if call[:2] == ["git", "push"]]
        self.assertEqual(push_calls, [])

    def test_landclean_override_refuses_before_git_or_gate(self):
        with mock.patch.object(self.tool.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            result = self.tool.landclean(expected_commits=[self.commit], override_reason="already proved")
        self.assertEqual(result, 3)
        run.assert_not_called()

    def _landing_gate_run(self, code, *, head="b" * 40, dirty=""):
        def run(argv, **kwargs):
            if argv[:2] == ["git", "show"]:
                return subprocess.CompletedProcess(argv, 0, stdout=f"{head} composed-tree\n", stderr="")
            if argv[:2] == ["git", "status"]:
                return subprocess.CompletedProcess(argv, 0, stdout=dirty, stderr="")
            path = Path(argv[argv.index("--verdict-path") + 1])
            path.write_text(json.dumps({
                "schema": "agentos.gate-verdict.v1", "passed": code == 0, "complete": True,
                "executed_checks": ["test_alpha", "test_mission_contract"],
                "required_checks": ["test_alpha", "test_mission_contract", "tools/example_proof.py"],
                "checks": [{"checks": ["test_alpha", "test_mission_contract"], "exit_code": code, "incomplete": False}],
                "deferred_checks": ["tools/example_proof.py"],
                "failed_modules": [] if code == 0 else ["test_alpha"], "wedged_modules": [],
                "qualified_test_routes": []}))
            return subprocess.CompletedProcess(argv, code)
        return run

    def test_focused_landing_propagates_failure_and_exact_base(self):
        for code, expected in ((0, 0), (1, 3), (124, 3)):
            with self.subTest(code=code), mock.patch.object(
                    self.tool.subprocess, "run", side_effect=self._landing_gate_run(code)) as run, mock.patch.object(
                        self.tool, '_native_landing_transport', return_value=([], None)), \
                    mock.patch.object(self.tool, "_attribute_red_lanes") as attribute:
                result = self.tool._impacted_lane_gate(
                    Path("/tmp/clone"), "a" * 40, "b" * 40)
            self.assertEqual(result, expected)
            gate = run.call_args_list[0]
            verdict_path = self.state / "verification-evidence" / "landing" / ("b" * 40) / "verdict.json"
            self.assertEqual(gate.args[0][2:], [
                "tools/release_gate.py", "--focused", "--base", "a" * 40,
                "--gate-module", "test_mission_contract", "--gate-module", "test_structure_ratchet_lane",
                "--verdict-path", str(verdict_path)])
            self.assertEqual(attribute.call_count, 0 if code == 0 else 1)
            self.assertEqual(gate.kwargs["cwd"], Path("/tmp/clone"))
            receipt = json.loads(verdict_path.with_name("gate-receipt.json").read_text())
            self.assertEqual(receipt["schema"], "agentos.landing-gate-receipt.v2")
            self.assertEqual(receipt["binding"], {
                "head_commit": "b" * 40, "tree": "composed-tree", "base_commit": "a" * 40,
                "python": self.tool.sys.executable})
            self.assertEqual(receipt["result"]["passed"], code == 0)
            self.assertEqual(receipt["result"]["exit_code"], code)
            self.assertEqual(receipt["result"]["covered_checks"],
                             ["test_alpha", "test_mission_contract"] if code == 0 else [])
            self.assertEqual(receipt["result"]["deferred_checks"], ["tools/example_proof.py"])

    def test_green_landing_whose_clone_drifted_records_no_coverage(self):
        for drift in ({"head": "c" * 40}, {"dirty": " M agentos/deploy.py\n"}):
            with self.subTest(drift=drift), mock.patch.object(
                    self.tool.subprocess, "run", side_effect=self._landing_gate_run(0, **drift)), mock.patch.object(
                        self.tool, '_native_landing_transport', return_value=([], None)):
                self.assertEqual(self.tool._impacted_lane_gate(Path("/tmp/clone"), "a" * 40, "b" * 40), 3)
            receipt = json.loads((self.state / "verification-evidence" / "landing" / ("b" * 40)
                                  / "gate-receipt.json").read_text())
            self.assertFalse(receipt["result"]["passed"])
            self.assertEqual(receipt["result"]["covered_checks"], [])

    def test_push_result_finalizes_only_the_gated_attempt(self):
        from agentos.release_checks import landing_coverage
        for code in (0, 2):
            def land(gate):
                self.assertEqual(gate(Path("/tmp/clone"), "a" * 40, "b" * 40), 0)
                self.assertIsNone(landing_coverage(self.tool.STATE, candidate="b" * 40, tree="composed-tree"))
                return code
            # Keep earlier finalized attempts while testing a fresh landing.
            with tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(self.tool, "STATE", Path(directory)), \
                    mock.patch.object(self.tool.subprocess, "run", side_effect=self._landing_gate_run(0)), \
                    mock.patch.object(self.tool, "_native_landing_transport", return_value=([], None)):
                self.assertEqual(self.tool._record_landing_result(land), code)
                self.assertEqual(landing_coverage(Path(directory), candidate="b" * 40, tree="composed-tree") is not None,
                                 code == 0)

    def test_landing_gate_takes_the_deploy_job_environment_not_the_callers_shell(self):
        caller = {key: value for key, value in os.environ.items() if key != "DEVELOPER_DIR"}
        for transport_env in (None, {"HOME": "/fixture-home", "FLY_API_TOKEN": "gate-owned"}):
            output = io.StringIO()
            with self.subTest(transport_env=transport_env), mock.patch.dict(os.environ, caller, clear=True), \
                    mock.patch.object(self.tool, "_native_landing_transport", return_value=([], transport_env)), \
                    mock.patch.object(self.tool.subprocess, "run", side_effect=self._landing_gate_run(0)) as run, \
                    redirect_stdout(output):
                self.assertEqual(self.tool._impacted_lane_gate(Path("/tmp/clone"), "a" * 40, "b" * 40), 0)
            env = run.call_args_list[0].kwargs["env"]
            self.assertEqual(env["DEVELOPER_DIR"], "/fixture/CommandLineTools")
            self.assertEqual(env["PATH"], "/fixture/bin")
            self.assertNotIn("AGENTOS_POSTGRES_CONFIG", env)
            self.assertNotEqual(env.get("FLY_API_TOKEN"), "fixture-secret-token")
            text = output.getvalue()
            self.assertIn("landing gate environment from the deploy job: DEVELOPER_DIR, PATH", text)
            self.assertEqual(text.count("from the deploy job"), 1)
            for value in ("/fixture/CommandLineTools", "/fixture/bin", "secret"):
                self.assertNotIn(value, text)
                self.assertFalse(any(value in part for part in run.call_args_list[0].args[0]))

    def test_unreadable_deploy_job_environment_refuses_the_landing(self):
        for content in (None, b"not a plist", plistlib.dumps({"Label": "no-env"}),
                        plistlib.dumps({"EnvironmentVariables": {"PATH": 1}})):
            if content is None:
                self.tool.DEPLOY_JOB_PLIST.unlink(missing_ok=True)
            else:
                self.tool.DEPLOY_JOB_PLIST.write_bytes(content)
            output = io.StringIO()
            with self.subTest(content=content), mock.patch.object(self.tool, "_native_landing_transport") as transport, \
                    mock.patch.object(self.tool.subprocess, "run") as run, redirect_stdout(output):
                self.assertEqual(self.tool._impacted_lane_gate(Path("/tmp/clone"), "a" * 40, "b" * 40), 2)
            transport.assert_not_called()
            run.assert_not_called()
            self.assertIn("refusing landing: LANDING_ENV_UNAVAILABLE", output.getvalue())

    def test_one_comparison_landing_forwards_the_defer_native_flag(self):
        with mock.patch.dict(os.environ, {"AGENTOS_LANDING_DEFER_NATIVE": "1"}), \
                mock.patch.object(self.tool, "_native_landing_transport", return_value=([], None)), \
                mock.patch.object(self.tool.subprocess, "run", side_effect=self._landing_gate_run(0)) as run:
            self.assertEqual(self.tool._impacted_lane_gate(Path("/tmp/clone"), "a" * 40, "b" * 40), 0)
        self.assertIn("--defer-native", run.call_args_list[0].args[0])

    def test_one_native_proof_prepares_fly_below_the_normal_offload_threshold(self):
        from contextlib import nullcontext
        candidate = "b" * 40
        deployer = mock.Mock()
        deployer._prepare_fly_gate.return_value = (["--fly-image", "fixture-image"], "")
        deployer.gate_environment.return_value = {}
        with mock.patch("tools.pr_landing.gate_transport", return_value=([], None)), \
                mock.patch("agentos.release_checks.candidate_scope", return_value={
                    "kind": "focused", "modules": ["tools/postgres_service_proof.py"]}), \
                mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=set()), \
                mock.patch.object(self.tool.runpy, "run_path", return_value={"resolved_deploy_posture": lambda env: {}}), \
                mock.patch("tools.pr_landing.image_stage", return_value=nullcontext(Path("/fixture-stage"))), \
                mock.patch("agentos.deploy.Deployer", return_value=deployer):
            options, _environment = self.tool._native_landing_transport(Path("/fixture-clone"), "a" * 40, candidate)
        self.assertEqual(options, ["--fly-image", "fixture-image", "--fly-hold-path",
            str(self.tool.STATE / "verification-evidence" / "landing" / f"{candidate}.fly-hold.json")])
        deployer._prepare_fly_gate.assert_called_once_with(candidate, Path("/fixture-stage"))

    def test_wide_landing_replaces_deploy_hold_path(self):
        candidate = "b" * 40
        options = ["--fly-image", "fixture-image", "--fly-hold-path", "/deploy/fly-gate-reconciliation.json"]
        with mock.patch("tools.pr_landing.gate_transport", return_value=(options, {})):
            landing, environment = self.tool._native_landing_transport(Path("/fixture-clone"), "a" * 40, candidate)
        self.assertEqual(landing, ["--fly-image", "fixture-image", "--fly-hold-path",
            str(self.tool.STATE / "verification-evidence" / "landing" / f"{candidate}.fly-hold.json")])
        self.assertEqual(environment, {})
        self.assertEqual(options[-1], "/deploy/fly-gate-reconciliation.json")

    def test_native_image_preparation_failure_defers_instead_of_crashing_landing(self):
        from contextlib import nullcontext
        for failure in (RuntimeError("build failed"), OSError("disk full")):
            deployer = mock.Mock()
            deployer._prepare_fly_gate.side_effect = failure
            with self.subTest(failure=type(failure).__name__), \
                    mock.patch("tools.pr_landing.gate_transport", return_value=([], None)), \
                    mock.patch("agentos.release_checks.candidate_scope", return_value={
                        "kind": "focused", "modules": ["tools/postgres_service_proof.py"]}), \
                    mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=set()), \
                    mock.patch.object(self.tool.runpy, "run_path", return_value={"resolved_deploy_posture": lambda env: {}}), \
                    mock.patch("tools.pr_landing.image_stage", return_value=nullcontext(Path("/fixture-stage"))), \
                    mock.patch("agentos.deploy.Deployer", return_value=deployer), redirect_stdout(io.StringIO()):
                self.assertEqual(self.tool._native_landing_transport(Path("/fixture-clone"), "a" * 40, "b" * 40), ([], None))

    def test_finalized_green_landing_record_is_handed_to_the_release_host(self):
        # Owner ruling 2026-10-13: the release host receives the landing
        # record so it gates only what the landing did not prove.
        from agentos.release_checks import record_landing_receipt
        from contextlib import nullcontext
        posted = []
        def urlopen(request, timeout=None):
            posted.append((request.full_url, request.get_method(), json.loads(request.data),
                           request.get_header("Authorization")))
            return nullcontext(mock.Mock(status=201))
        for exit_code, url, expect_posts in ((0, "https://core.example/api/agent/v1/", 1),
                                             (2, "https://core.example/api/agent/v1", 0),
                                             (0, "", 0)):
            with self.subTest(exit_code=exit_code, url=url), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(self.tool, "STATE", Path(directory)), \
                    mock.patch.dict(os.environ, {self.tool.LANDING_RECORD_URL_VAR: url, "AGENTOS_AGENT_TOKEN": "fixture-token"}), \
                    mock.patch("urllib.request.urlopen", side_effect=urlopen), \
                    redirect_stdout(io.StringIO()) as output:
                attempt = record_landing_receipt(self.tool.STATE, candidate="b" * 40, tree="composed-tree", base_commit="a" * 40,
                    verdict={"passed": True, "complete": True, "required_checks": ["test_alpha"],
                             "executed_checks": ["test_alpha"], "checks": [{"checks": ["test_alpha"], "exit_code": 0}]},
                    exit_code=0, python=self.tool.sys.executable)
                posted.clear()
                self.tool._finalize_landing_attempt(attempt, exit_code)
            self.assertEqual(len(posted), expect_posts)
            if expect_posts:
                full_url, method, body, authorization = posted[0]
                self.assertEqual((full_url, method), ("https://core.example/api/agent/v1/landing-records", "POST"))
                self.assertEqual(body["record"]["record_id"], attempt["record_id"])
                self.assertEqual(body["record"]["eligible"], True)
                self.assertEqual(authorization, "Bearer fixture-token")
                self.assertIn("landing record published", output.getvalue())
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(self.tool, "STATE", Path(directory)), \
                mock.patch.dict(os.environ, {self.tool.LANDING_RECORD_URL_VAR: "https://core.example/api/agent/v1"}), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("unreachable")), \
                redirect_stdout(io.StringIO()) as output:
            attempt = record_landing_receipt(self.tool.STATE, candidate="b" * 40, tree="composed-tree", base_commit="a" * 40,
                verdict={"passed": True, "complete": True, "required_checks": ["test_alpha"],
                         "executed_checks": ["test_alpha"], "checks": [{"checks": ["test_alpha"], "exit_code": 0}]},
                exit_code=0, python=self.tool.sys.executable)
            self.tool._finalize_landing_attempt(attempt, 0)
        self.assertIn("not published", output.getvalue())

    def test_receipt_recording_failure_keeps_merge_push_result(self):
        from agentos.release_checks import landing_coverage
        def land(gate):
            self.assertIs(gate, self.tool._impacted_lane_gate)
            self.assertEqual(gate(Path("/tmp/clone"), "a" * 40, "b" * 40), 0)
            print("PUSHED " + "b" * 12)
            return 0
        with mock.patch.object(self.tool.subprocess, "run", side_effect=self._landing_gate_run(0)), \
                mock.patch.object(self.tool, "_native_landing_transport", return_value=([], None)), \
                mock.patch("agentos.release_checks.record_landing_push", side_effect=OSError("fixture")), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.tool._record_landing_result(land), 0)
        self.assertIn("PUSHED", output.getvalue())
        self.assertIsNone(landing_coverage(self.state, candidate="b" * 40, tree="composed-tree"))

    def test_landclean_finalizes_push_race_and_preserves_success_on_recording_failure(self):
        from agentos.release_checks import record_landing_receipt, landing_coverage
        for push_code, recording_fails in ((2, False), (0, True)):
            with self.subTest(push_code=push_code), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(self.tool, "STATE", Path(directory)):
                def gate(clone, base, head, **_):
                    record_landing_receipt(self.tool.STATE, candidate=head, tree="composed-tree", base_commit=base,
                        verdict={"passed": True, "complete": True, "required_checks": ["test_alpha"],
                            "executed_checks": ["test_alpha"], "checks": [{"checks": ["test_alpha"], "exit_code": 0}]},
                        exit_code=0, python=self.tool.sys.executable)
                    return 0
                def run(argv, **kwargs):
                    if argv[:2] == ["git", "rev-parse"]:
                        # HEAD, FETCH_HEAD and the tree all read the same: main did not move.
                        return subprocess.CompletedProcess(argv, 0, "b" * 40, "")
                    if argv[:2] == ["git", "push"]:
                        said = "remote: Internal Server Error\n" if push_code else ""
                        return subprocess.CompletedProcess(argv, push_code, "", said)
                    return self.landclean_result(argv, **kwargs)
                with mock.patch.object(self.tool.subprocess, "run", side_effect=run), \
                        mock.patch.object(self.tool, "_impacted_lane_gate", side_effect=gate), \
                        mock.patch.object(self.tool, "_post_push_canonical_handoff", return_value=0), \
                        redirect_stdout(io.StringIO()) as output:
                    if recording_fails:
                        with mock.patch("agentos.release_checks.record_landing_push", side_effect=OSError("fixture")):
                            result = self.tool.landclean(expected_commits=[self.commit])
                    else:
                        result = self.tool.landclean(expected_commits=[self.commit])
                self.assertEqual(result, push_code)
                self.assertIsNone(landing_coverage(self.tool.STATE, candidate="b" * 40, tree="composed-tree"))
                if push_code:
                    record = json.loads((self.tool.STATE / "verification-evidence/landing" / ("b" * 40) / "release-record.json").read_text())
                    self.assertEqual(record["push_exit_code"], push_code)
                    self.assertFalse(record["eligible"])
                    self.assertIn("PUSH-RACE", output.getvalue())
                    self.assertIn("git push said: remote: Internal Server Error", output.getvalue())
                else:
                    self.assertIn("PUSHED", output.getvalue())

    def test_smoke_only_scope_keeps_image_preparation_at_deploy(self):
        with mock.patch("tools.pr_landing.gate_transport", return_value=([], None)), \
                mock.patch("agentos.release_checks.candidate_scope", return_value={
                    "kind": "focused", "modules": ["tools/postgres_cli_startup_proof.py"]}), \
                mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=set()), \
                mock.patch.object(self.tool.runpy, "run_path") as prepare:
            self.assertEqual(self.tool._native_landing_transport(Path("/fixture-clone"), "a" * 40, "b" * 40), ([], None))
        prepare.assert_not_called()

    def test_locked_landing_also_refuses_an_override(self):
        with mock.patch.object(self.tool.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            result = self.tool._landclean_locked(expected_commits=[self.commit], override_reason="already proved")
        self.assertEqual(result, 3)
        run.assert_not_called()

    def test_landclean_refuses_when_a_lane_mutates_the_push_clone(self):
        moved = "f" * 40

        def mutated_result(argv, **_kwargs):
            if argv[:2] == ["git", "rev-parse"] and argv[-1] == "HEAD":
                self.calls.append(list(argv))
                # First read = base, second = composed, third = settled
                reads = sum(call[:2] == ["git", "rev-parse"]
                            and call[-1] == "HEAD" for call in self.calls)
                sha = {1: "b" * 40, 2: "c" * 40}.get(reads, moved)
                return subprocess.CompletedProcess(
                    argv, 0, stdout=sha + "\n", stderr="")
            return self.landclean_result(argv)

        output = io.StringIO()
        with mock.patch.object(
                self.tool.subprocess, "run", side_effect=mutated_result), \
                mock.patch.object(
                    self.tool, "_impacted_lane_gate", return_value=0), \
                redirect_stdout(output):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 3)
        self.assertIn("a lane mutated the push clone", output.getvalue())
        push_calls = [call for call in self.calls if call[:2] == ["git", "push"]]
        self.assertEqual(push_calls, [])

    def test_landmain_uses_the_confirmed_private_landing_path(self):
        def result(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout=self.commit + "\n" if argv[:2] == ["git", "log"] else "", stderr="")
        with mock.patch.object(self.tool.subprocess, "run", side_effect=result), mock.patch.object(
                self.tool, "_landclean_locked", return_value=2) as land:
            outcome = self.tool.landmain()
        self.assertEqual(outcome, 2)
        land.assert_called_once_with(expected_commits=[self.commit])

    def test_landclean_refuses_changed_push_destination(self):
        def changed(argv, **kwargs):
            if argv[:5] == ['git', 'remote', 'get-url', '--push', '--all']:
                return subprocess.CompletedProcess(argv, 0, stdout='wrong.git\n', stderr='')
            return self.landclean_result(argv, **kwargs)
        with mock.patch.object(self.tool.subprocess, 'run', side_effect=changed), mock.patch.object(
                self.tool, '_impacted_lane_gate', return_value=0), redirect_stdout(io.StringIO()):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 3)
        self.assertFalse(any(call[:2] == ['git', 'push'] for call in self.calls))


class LandingLockVerbTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_busy_lock_refuses_before_any_compose_work(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool.landing_mod, "acquire", return_value=None), \
             mock.patch.object(
                self.tool.landing_mod, "probe", return_value={
                    "held": True, "record": {
                        "kind": "mission", "pid": 123,
                        "acquired_at": "2026-08-29T01:00:00Z"}}), \
             mock.patch.object(
                self.tool.landing_mod, "repository_identity_for_root",
                return_value="identity"), \
             mock.patch.object(self.tool.subprocess, "run") as run, \
             redirect_stdout(output):
            result = self.tool.landclean(serial=True)
        self.assertEqual(result, 2)
        self.assertIn("LANDING-LOCK BUSY", output.getvalue())
        self.assertIn("mission pid 123", output.getvalue())
        run.assert_not_called()

    def test_landclean_releases_the_lock_on_every_exit(self):
        handle = _StubLandingHandle()
        with mock.patch.object(
                self.tool, "_landing_lock", return_value=handle), \
             mock.patch.object(
                self.tool, "_landclean_locked", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.tool.landclean(serial=True)
        self.assertEqual(handle.released, 1)

    def test_mergepr_holds_the_lock_through_exact_candidate_landing(self):
        handle = _StubLandingHandle()
        calls = []

        def land(root, number, extra, *, gate):
            calls.append((number, extra, gate, handle.released))
            return 0

        with mock.patch.object(
                self.tool, "_landing_lock", return_value=handle), \
             mock.patch('tools.pr_landing.merge', side_effect=land):
            result = self.tool.mergepr("830")
        self.assertEqual(result, 0)
        number, extra, gate, released_during = calls[0]
        self.assertEqual(number, '830')
        self.assertIsNone(extra)
        self.assertIs(gate, self.tool._impacted_lane_gate)
        self.assertEqual(released_during, 0)  # held during the merge
        self.assertEqual(handle.released, 1)

    def test_mergepr_passes_extra_arguments_through(self):
        handle = _StubLandingHandle()
        seen = []

        def land(root, number, extra, *, gate):
            seen.append((number, extra))
            return 0

        with mock.patch.object(
                self.tool, "_landing_lock", return_value=handle), \
             mock.patch('tools.pr_landing.merge', side_effect=land):
            self.tool.mergepr("830", ["--merge"])
        self.assertEqual(seen[0], ('830', ['--merge']))

    def test_landpr_merges_with_a_merge_commit(self):
        # A squash cuts a commit-bound proof manifest's ancestry (cefe8b3, 2026-08-02).
        seen = []

        def land(root, number, extra, *, gate):
            seen.append((number, extra))
            return 0

        with mock.patch.object(self.tool, "_landing_lock", return_value=_StubLandingHandle()), \
             mock.patch('tools.pr_landing.merge', side_effect=land):
            self.tool.landpr("1293")
        self.assertEqual(seen, [('1293', ['--merge'])])

    def test_mergetrain_holds_the_lock_and_keeps_the_given_pr_order(self):
        handle = _StubLandingHandle()
        trains = []

        def land(root, numbers, extra, *, gate):
            trains.append((list(numbers), extra, gate, handle.released))
            return 0

        with mock.patch.object(
                self.tool, "_landing_lock", return_value=handle) as lock, \
             mock.patch('tools.pr_landing.merge_train', side_effect=land):
            self.assertEqual(self.tool.mergetrain(["1231", "1229", "1230"], ["--merge"]), 0)
            self.assertEqual(self.tool.mergetrain(["--merge"]), 2)
        self.assertEqual(trains[0][:2], (["1231", "1229", "1230"], ["--merge"]))
        self.assertIs(trains[0][2], self.tool._impacted_lane_gate)
        self.assertEqual(trains[0][3], 0)
        lock.assert_called_once_with("mergetrain")
        self.assertEqual(handle.released, 1)

    def test_mergetrain_dispatch_separates_pr_numbers_from_flags(self):
        with mock.patch.object(self.tool, "mergetrain", return_value=0) as train:
            self.tool.main(["fastlane", "mergetrain", "1231", "--delete-branch", "1229"])
        train.assert_called_once_with(["1231", "1229"], ["--delete-branch"])


class RedLaneAttributionTest(unittest.TestCase):
    """A red train names which composed PR's files each failing lane proves."""

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.verdict = Path(self.tmp.name) / "verdict.json"
        self.subjects = {"m1": "Merge PR #1229: alpha", "m2": "Merge PR #1231: beta"}

    def git_result(self, argv, **_kwargs):
        if argv[1] == "rev-list":
            return subprocess.CompletedProcess(argv, 0, stdout="m1\nm2\n", stderr="")
        if argv[1] == "rev-parse":
            return subprocess.CompletedProcess(argv, 0, stdout="parent-of-" + argv[2] + "\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout=self.subjects[argv[-1]] + "\n", stderr="")

    def attribute(self):
        output = io.StringIO()
        scopes = {"m1": ["test_alpha", "test_structure_ratchet"], "m2": ["test_beta", "test_structure_ratchet"]}
        with mock.patch.object(self.tool.subprocess, "run", side_effect=self.git_result), \
             mock.patch("agentos.release_checks.candidate_scope",
                        side_effect=lambda clone, parent, step: {"kind": "focused", "modules": scopes[step]}) as scope, \
             redirect_stdout(output):
            self.tool._attribute_red_lanes(Path("/tmp/clone"), "base", "head", self.verdict)
        return output.getvalue(), scope

    def test_failing_lanes_are_attributed_to_the_commit_whose_files_they_prove(self):
        self.verdict.write_text(json.dumps({
            "failed_modules": ["test_alpha", "test_structure_ratchet_lane"], "wedged_modules": ["test_beta"],
            "infrastructure_blockers": [{"check": "postgres", "reason": "unavailable"}]}))
        output, scope = self.attribute()
        self.assertEqual(scope.call_args_list[0].args, (Path("/tmp/clone"), "parent-of-m1^", "m1"))
        self.assertIn("RED LANE test_alpha: Merge PR #1229: alpha", output)
        self.assertIn("RED LANE test_beta: Merge PR #1231: beta", output)
        self.assertIn("RED LANE test_structure_ratchet_lane: not attributable", output)
        self.assertIn("infrastructure blockers", output)

    def test_missing_verdict_is_reported_not_guessed(self):
        output, scope = self.attribute()
        self.assertIn("no verdict evidence", output)
        scope.assert_not_called()


class ParityProofTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_runs_in_canonical_root_and_propagates_real_failure_code(self):
        canonical = Path("/canonical/agent-os-v1")
        failed = subprocess.CompletedProcess([], 7)
        output = io.StringIO()
        stub_time = types.SimpleNamespace(
            monotonic=mock.Mock(side_effect=[10.0, 153.0]))
        with mock.patch.object(
                self.tool, "_canonical_submission_root",
                return_value=str(canonical)) as resolve, \
                mock.patch.object(
                    self.tool.subprocess, "run", return_value=failed) as run, \
                mock.patch.object(self.tool, "time", stub_time), \
                mock.patch.object(
                    self.tool.os, "getloadavg",
                    return_value=(1.25, 2.5, 3.75)), \
                redirect_stdout(output):
            result = self.tool.main(["fastlane.py", "parityproof"])

        self.assertEqual(result, 7)
        resolve.assert_called_once_with(str(self.tool.ROOT))
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0], [
            self.tool.sys.executable, "-m", "unittest",
            "tests.test_containment_parity",
        ])
        self.assertEqual(kwargs["cwd"], canonical)
        self.assertEqual(kwargs["env"]["AGENTOS_PARITY_PROOF"], "1")
        report = output.getvalue()
        self.assertIn("exit=7", report)
        self.assertIn("load_average=1.25/2.50/3.75", report)
        self.assertIn("elapsed_seconds=143.0", report)
        self.assertIn(f"canonical_root={canonical}", report)


class DriftGateBaseFailureTest(unittest.TestCase):
    """ship refuses to submit onto a base whose drift gates are red."""

    MODULES = ("test_panel_parity", "test_ios_theme",
               "test_docs_consistency", "test_posture_consistency")

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "tests").mkdir()
        for module in self.MODULES:
            (self.repo / "tests" / f"{module}.py").write_text("")

    def _run(self, request=None, returncode=0, stderr="", which="node"):
        completed = subprocess.CompletedProcess([], returncode, stdout="",
                                                stderr=stderr)
        output = io.StringIO()
        with mock.patch.object(self.tool.subprocess, "run",
                               return_value=completed) as run, \
                mock.patch.object(self.tool.shutil, "which",
                                  return_value=which), \
                redirect_stdout(output):
            failures = self.tool._drift_gate_base_failures(
                request or {"spec": {}}, self.repo)
        return failures, run, output.getvalue()

    def test_red_module_is_reported_with_output_tail(self):
        failures, _, _ = self._run(
            returncode=1, stderr="FAIL: test_x (tests.test_ios_theme)")
        self.assertEqual(len(failures), len(self.MODULES))
        self.assertIn("tests.test_ios_theme exit=1", "\n".join(failures))
        self.assertIn("FAIL: test_x", failures[0])

    def test_green_run_prints_one_driftgate_summary(self):
        failures, run, printed = self._run()
        self.assertEqual(failures, [])
        self.assertEqual(run.call_count, len(self.MODULES))
        self.assertIn("DRIFTGATE green modules=4", printed)

    def test_invocation_shape_matches_parityproof(self):
        _, run, _ = self._run()
        args, kwargs = run.call_args
        self.assertEqual(args[0][:3],
                         [self.tool.sys.executable, "-m", "unittest"])
        self.assertTrue(args[0][3].startswith("tests.test_"))
        self.assertEqual(kwargs["cwd"], self.repo)

    def test_missing_module_file_is_skipped(self):
        (self.repo / "tests" / "test_ios_theme.py").unlink()
        _, run, _ = self._run()
        invoked = [call.args[0][3] for call in run.call_args_list]
        self.assertNotIn("tests.test_ios_theme", invoked)

    def test_missing_node_skips_panel_parity_with_warning(self):
        _, run, printed = self._run(which=None)
        invoked = [call.args[0][3] for call in run.call_args_list]
        self.assertNotIn("tests.test_panel_parity", invoked)
        self.assertIn("WARN drift gate tests.test_panel_parity skipped",
                      printed)
        self.assertEqual(run.call_count, len(self.MODULES) - 1)

    def test_writable_red_module_is_waived_with_note(self):
        request = {"spec": {"writable_paths": [
            f"tests/{m}.py" for m in self.MODULES]}}
        failures, _, printed = self._run(request, returncode=1, stderr="FAIL")
        self.assertEqual(failures, [])
        self.assertIn("proceeding (repair mission)", printed)


class ShipDriftGateRefusalTest(unittest.TestCase):
    """A red base refuses before any server mutation."""

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spec_path = Path(self.tmp.name) / "spec.json"
        self.spec_path.write_text(json.dumps({"spec": {
            "writable_paths": ["agentos/doctor.py"],
            "verification_commands": [],
        }}))

    def test_red_base_refuses_before_submit(self):
        with mock.patch.object(
                self.tool, "_drift_gate_base_failures",
                return_value=["tests.test_ios_theme exit=1: FAIL"]), \
                mock.patch.object(self.tool, "mcp") as mcp, \
                redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            self.tool.ship(str(self.spec_path))
        message = str(raised.exception)
        self.assertIn("drift gates already red", message)
        self.assertIn("tests.test_ios_theme exit=1", message)
        self.assertIn("#369", message)
        mcp.assert_not_called()


class OptimisticLandingTest(unittest.TestCase):
    """landclean gates off the lock and holds it only to re-observe main and push.

    The fake git moves main's tip only after the lock is taken, so each test
    chooses what the lock-time observation sees; the fake gate records a real
    receipt so the release record (and its ``basis``) can be read back.
    """
    BASE, COMPOSED, MOVED, RECOMPOSED, DELTA = ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "d" * 40)

    def setUp(self):
        self.tool = load_tool()
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tool.STATE = self.state
        self.commit = "a" * 40
        self.origin = "git@github.com:btmerr/agent-os-v1.git"
        self.order: list = []
        self.calls: list[list[str]] = []
        self.heads = [self.BASE]
        self.locked = self.moved = self.conflict_on_recompose = self.busy = False
        self.delta_lanes = ["test_structure_ratchet", "test_other"]
        self.candidate_lanes = ["test_structure_ratchet", "test_alpha"]
        self.enterContext(mock.patch("agentos.release_checks.gate_contract_identity", return_value="fixture-contract"))
        self.enterContext(mock.patch("agentos.release_checks.candidate_scope", side_effect=self.scope))
        self.enterContext(mock.patch.object(self.tool, "_post_push_canonical_handoff", return_value=0))
        self.enterContext(mock.patch.object(self.tool.subprocess, "run", side_effect=self.git))
        self.enterContext(mock.patch.object(self.tool, "_impacted_lane_gate", side_effect=self.gate))
        self.enterContext(mock.patch.object(self.tool, "_landing_lock", side_effect=self.lock))
        self.enterContext(redirect_stdout(io.StringIO()))

    def main_tip(self) -> str:
        return self.MOVED if self.moved and self.locked else self.BASE

    def lock(self, verb):
        self.order.append("lock")
        self.locked = True
        return None if self.busy else _StubLandingHandle()

    def scope(self, clone, base, head):
        lanes = self.delta_lanes if (base, head) == (self.BASE, self.MOVED) else self.candidate_lanes
        return {"kind": "focused", "modules": list(lanes)}

    def gate(self, clone, base, head, *, modules=None, carry=None):
        from agentos.release_checks import record_landing_receipt
        self.order.append(("gate", base, head, modules, carry))
        lanes = list(modules) if modules is not None else [*self.candidate_lanes, *self.tool.MANDATORY_GATE_MODULES]
        verdict = {"passed": True, "complete": True, "required_checks": lanes, "executed_checks": lanes,
                   "checks": [{"checks": lanes, "exit_code": 0}]}
        if carry is not None:
            verdict = self.tool._merge_verdicts(carry, verdict)
        path = self.tool._verdict_path(head)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(verdict))
        record_landing_receipt(self.state, candidate=head, tree="tree-" + head[:4], base_commit=base,
                               verdict=verdict, exit_code=0, python=self.tool.sys.executable)
        return 0

    def git(self, argv, **_kwargs):
        self.calls.append(list(argv))
        done = lambda stdout="", code=0: subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")
        if argv[:3] == ["git", "log", "--format=%H"]:
            return done(self.commit + "\n")
        if argv[:3] == ["git", "show", "-s"]:
            return done("watchdog repair\n")
        if argv[:3] == ["git", "remote", "get-url"]:
            return done(self.origin + "\n")
        if argv[:2] == ["git", "rev-parse"]:
            if argv[-1] == "FETCH_HEAD":
                return done(self.main_tip())
            if argv[-1] == "HEAD^{tree}":
                return done("tree-" + self.heads[-1][:4])
            return done(self.heads[-1])
        if argv[:3] == ["git", "checkout", "--quiet"]:
            self.heads.append(self.main_tip())
            return done()
        if argv[:2] == ["git", "cherry-pick"]:
            if self.locked and self.conflict_on_recompose:
                return done("CONFLICT (content): slopcheck_baselines.json", 1)
            self.heads.append(self.RECOMPOSED if self.locked and self.moved else self.COMPOSED)
            return done()
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            # The landed commit is never an ancestor of main (cherry-pick path);
            # the off-lock tip is an ancestor of the moved tip (no rewrite).
            return done("", 1 if argv[-1] == self.commit else 0)
        if argv[:3] == ["git", "rev-list", "--reverse"]:
            return done(self.DELTA + "\n" if argv[-1] == f"{self.BASE}..{self.MOVED}" else "")
        if argv[:2] == ["git", "push"]:
            self.order.append(("push", argv[-1].split(":")[0]))
            return done()
        return done()

    def release_record(self, candidate: str) -> dict:
        return json.loads((self.state / "verification-evidence/landing" / candidate / "release-record.json").read_text())

    def gates(self):
        return [item for item in self.order if isinstance(item, tuple) and item[0] == "gate"]

    def test_unchanged_main_pushes_the_off_lock_composition_after_a_short_lock(self):
        result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        self.assertEqual([item[0] if isinstance(item, tuple) else item for item in self.order],
                         ["gate", "lock", "push"])
        self.assertEqual(self.gates(), [("gate", self.BASE, self.COMPOSED, None, None)])
        self.assertEqual(self.order[-1], ("push", self.COMPOSED))
        basis = self.release_record(self.COMPOSED)["basis"]
        self.assertEqual(basis["mode"], "optimistic")
        self.assertEqual(basis["observed_main"], {"off_lock": self.BASE, "under_lock": self.BASE})
        self.assertEqual(basis["regate"]["kind"], "none")
        self.assertEqual(basis["off_lock_gate"]["candidate"], self.COMPOSED)

    def test_deadline_expiring_during_gate_prevents_the_actual_push(self):
        clock = {"now": 1}
        def gate(*args, **kwargs):
            result = self.gate(*args, **kwargs)
            clock["now"] = 100
            return result
        with mock.patch.dict(os.environ, {"AGENTOS_LANDING_DEADLINE": "50"}), \
                mock.patch.object(self.tool.time, "time", side_effect=lambda: clock["now"]), \
                mock.patch.object(self.tool, "_impacted_lane_gate", side_effect=gate):
            self.assertEqual(self.tool.landclean(expected_commits=[self.commit]), 2)
        self.assertEqual(len(self.gates()), 1)
        self.assertFalse(any(call[:2] == ["git", "push"] for call in self.calls))

    def test_invalid_deadline_never_reaches_push(self):
        for value in ("nan", "inf", "invalid"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"AGENTOS_LANDING_DEADLINE": value}):
                self.assertEqual(self.tool._push_composition(Path("fixture"), self.COMPOSED, {}), 2)
        self.assertFalse(any(call[:2] == ["git", "push"] for call in self.calls))

    def test_moved_main_with_disjoint_impact_pushes_the_recomposition_and_records_the_skip(self):
        from agentos.release_checks import landing_coverage
        self.moved = True
        self.delta_lanes = ["test_other"]
        result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        self.assertEqual(self.gates(), [("gate", self.BASE, self.COMPOSED, None, None)])
        self.assertEqual(self.order[-1], ("push", self.RECOMPOSED))
        record = self.release_record(self.RECOMPOSED)
        basis = record["basis"]
        self.assertEqual(basis["observed_main"], {"off_lock": self.BASE, "under_lock": self.MOVED})
        self.assertEqual(basis["delta_commits"], [self.DELTA])
        self.assertEqual(basis["regate"]["kind"], "skipped")
        self.assertIn("no common lane", basis["regate"]["reason"])
        self.assertEqual(basis["regate"]["delta_lanes"], ["test_other"])
        self.assertEqual(basis["off_lock_gate"]["candidate"], self.COMPOSED)
        self.assertEqual(record["binding"], {"head_commit": self.RECOMPOSED, "tree": "tree-4444",
                                             "base_commit": self.MOVED, "python": self.tool.sys.executable})
        self.assertEqual(sorted(landing_coverage(self.state, candidate=self.RECOMPOSED, tree="tree-4444")),
                         sorted(["test_structure_ratchet", "test_alpha", *self.tool.MANDATORY_GATE_MODULES]))

    def test_moved_main_with_overlapping_impact_regates_only_the_common_lanes(self):
        from agentos.release_checks import landing_coverage
        self.moved = True
        result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        first, second = self.gates()
        self.assertEqual(first, ("gate", self.BASE, self.COMPOSED, None, None))
        self.assertEqual(second[1:4], (self.MOVED, self.RECOMPOSED,
                                       ["test_structure_ratchet", *self.tool.MANDATORY_GATE_MODULES]))
        self.assertEqual(second[4]["executed_checks"],
                         ["test_structure_ratchet", "test_alpha", *self.tool.MANDATORY_GATE_MODULES])
        self.assertEqual(self.order[-1], ("push", self.RECOMPOSED))
        basis = self.release_record(self.RECOMPOSED)["basis"]
        self.assertEqual(basis["regate"]["kind"], "focused")
        self.assertEqual(basis["regate"]["modules"], ["test_structure_ratchet", *self.tool.MANDATORY_GATE_MODULES])
        self.assertEqual(basis["regate"]["candidate"], self.RECOMPOSED)
        # test_alpha was proved off the lock only; the merged receipt keeps it.
        self.assertIn("test_alpha", landing_coverage(self.state, candidate=self.RECOMPOSED, tree="tree-4444"))

    def test_moved_main_with_a_blocked_delta_scope_regates_in_full(self):
        self.moved = True
        with mock.patch("agentos.release_checks.candidate_scope", side_effect=lambda clone, base, head: (
                {"kind": "blocked", "reason": "focused_proof_missing"} if (base, head) == (self.BASE, self.MOVED)
                else {"kind": "focused", "modules": self.candidate_lanes})):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 0)
        self.assertEqual(self.gates()[1][1:4], (self.MOVED, self.RECOMPOSED, None))
        self.assertEqual(self.release_record(self.RECOMPOSED)["basis"]["regate"]["kind"], "full")

    def test_recomposition_conflict_refuses_without_a_push(self):
        self.moved = self.conflict_on_recompose = True
        result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 3)
        self.assertEqual(len(self.gates()), 1)
        self.assertFalse(any(isinstance(item, tuple) and item[0] == "push" for item in self.order))

    def test_red_off_lock_gate_never_takes_the_lock(self):
        with mock.patch.object(self.tool, "_impacted_lane_gate", return_value=3):
            result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 3)
        self.assertNotIn("lock", self.order)

    def test_busy_lock_after_the_off_lock_gate_refuses_without_a_push(self):
        self.busy = True
        result = self.tool.landclean(expected_commits=[self.commit])
        self.assertEqual(result, 2)
        self.assertEqual(len(self.gates()), 1)
        self.assertFalse(any(isinstance(item, tuple) and item[0] == "push" for item in self.order))

    def test_serial_holds_the_lock_for_the_whole_cycle(self):
        result = self.tool.landclean(expected_commits=[self.commit], serial=True)
        self.assertEqual(result, 0)
        self.assertEqual([item[0] if isinstance(item, tuple) else item for item in self.order],
                         ["lock", "gate", "push"])
        self.assertEqual(self.release_record(self.COMPOSED)["basis"]["mode"], "serial")

    def test_cli_serial_flag_reaches_landclean(self):
        with mock.patch.object(self.tool, "landclean", return_value=0) as landclean:
            self.assertEqual(self.tool.main(["fastlane", "landclean", "--expect", "1", "--serial"]), 0)
            self.assertEqual(self.tool.main(["fastlane", "landclean", self.commit]), 0)
        self.assertEqual(landclean.call_args_list, [
            mock.call(expected_count=1, override_reason=None, serial=True),
            mock.call(expected_commits=[self.commit], override_reason=None, serial=False)])

    def test_merge_verdicts_lets_the_regate_override_rerun_lanes(self):
        prior = {"passed": True, "complete": True, "executed_checks": ["test_a", "test_b"],
                 "required_checks": ["test_a", "test_b"],
                 "checks": [{"checks": ["test_a", "test_b"], "exit_code": 0}]}
        current = {"passed": False, "complete": True, "executed_checks": ["test_b"],
                   "required_checks": ["test_b"], "failed_modules": ["test_b"],
                   "checks": [{"checks": ["test_b"], "exit_code": 1}]}
        merged = self.tool._merge_verdicts(prior, current)
        self.assertFalse(merged["passed"])
        self.assertEqual(merged["executed_checks"], ["test_a", "test_b"])
        self.assertEqual(merged["failed_modules"], ["test_b"])
        self.assertEqual([row["exit_code"] for row in merged["checks"]], [0, 1])

    def test_focused_regate_names_exact_lanes_without_the_impact_base(self):
        tool = load_tool()  # the real gate, not this class's fake
        tool.STATE = self.state
        tool.DEPLOY_JOB_PLIST = self.state / "continuous-deploy.plist"
        tool.DEPLOY_JOB_PLIST.write_bytes(plistlib.dumps({"EnvironmentVariables": {"PATH": "/fixture/bin"}}))
        commands = []

        def run(argv, **kwargs):
            if argv and argv[0] == tool.sys.executable:
                commands.append(list(argv))
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv[:3] == ["git", "show", "-s"]:
                return subprocess.CompletedProcess(argv, 0, f"{self.RECOMPOSED} tree\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(tool.subprocess, "run", side_effect=run), \
                mock.patch.object(tool, "_native_landing_transport", return_value=([], None)) as transport:
            self.assertEqual(tool._impacted_lane_gate(
                Path("/fixture-clone"), self.MOVED, self.RECOMPOSED, modules=["test_b", "test_mission_contract"]), 3)
        transport.assert_called_once_with(Path("/fixture-clone"), self.MOVED, self.RECOMPOSED,
                                          ["test_b", "test_mission_contract"])
        [command] = commands
        self.assertNotIn("--base", command)
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "--gate-module"],
                         ["test_b", "test_mission_contract"])
