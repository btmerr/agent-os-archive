"""Pinned planning snapshots: reply turns always refresh a stale pin;
Planner.start keeps its supplied pin unless a retry carries refresh intent
after a base_freshness readiness block."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import sys
import unittest
from unittest import mock

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import wait_until

from factories import ScriptedOracleTransport as ScriptedTransport, with_requirements

from agentos import policy as policy_api, spec_gate as spec_gate_api
from agentos.git_inspection import (
    CANONICAL_CHECKOUT_DIRTY, CanonicalCheckoutRefreshError,
    handoff_pushed_commit,
)
from agentos.oracle.jobs import Jobs
from agentos.oracle.planner import _bounded_readiness_checks
from agentos.oracle.planner import (
    Planner, READINESS_CORRECTION_TEMPLATE, observe_repository,
)
from agentos.oracle.transport import OracleError, OracleTurn
from agentos.context_assembly import reference as assembled_ref  # the planner's accounting-aware ref
from agentos.repositories import RepositoryRegistry
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import git


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def _proposal(goal: str) -> dict:
    return {"kind": "proposal", "text": f"Ready: {goal}.", "mission": {
        "goal": goal,
        "outcome": "The widget change is planned against the current base",
        "why": "The owner continued an existing planning conversation",
        "included_scope": ["update the widget"],
        "excluded_scope": ["unrelated files"],
        "writable_paths": ["agentos/widget.py"],
        "verification_commands": [["python3", "-m", "unittest",
                                   "tests.test_oracle_snapshot_refresh"]],
        "criteria_coverage": None,
        "network": False,
        "limits": {"timeout_seconds": 1800, "max_files": 2,
                   "max_diff_lines": 300},
        "delivery": {"title": goal},
        "success_criteria": ["The Mission names the current base commit"],
        "risks": [], "size_judgment": "small-code", "executor": None,
        "planning_effort": None, "reviewer_tier": None,
    }}


class OracleSnapshotRefreshTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()

    def _repository(self) -> tuple[Path, Path, str]:
        root = Path(self.tmp.name)
        remote = root / "remote.git"
        canonical = root / "canonical"
        git(root, "init", "--bare", "-q", str(remote))
        git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
        git(root, "clone", "-q", str(remote), str(canonical))
        (canonical / "agentos").mkdir()
        (canonical / "agentos" / "widget.py").write_text("one\n")
        git(canonical, "add", "-A")
        git(canonical, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "one")
        git(canonical, "push", "-q", "origin", "HEAD:main")
        return remote, canonical, git(canonical, "rev-parse", "HEAD")

    def _snapshot(self, canonical: Path, remote: Path, commit: str,
                  snapshot: Path | None = None) -> dict:
        snapshot = snapshot or Path(self.tmp.name) / "pin-a"
        git(canonical, "worktree", "add", "--quiet", "--detach",
            str(snapshot), commit)
        return {
            "version": 1, "planning_job_id": "job-0001",
            "canonical_root": str(canonical.resolve()), "slug": None,
            "remote": str(remote), "branch": "main", "commit": commit,
            "snapshot_root": str(snapshot.resolve()),
        }

    def _advance_origin(self, remote: Path, canonical: Path) -> str:
        publisher = Path(self.tmp.name) / "publisher"
        git(Path(self.tmp.name), "clone", "-q", str(remote), str(publisher))
        (publisher / "agentos" / "widget.py").write_text("two\n")
        git(publisher, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qam", "two")
        git(publisher, "push", "-q", "origin", "HEAD:main")
        return git(publisher, "rev-parse", "HEAD")

    def _readiness_planner(self, turns):
        _, canonical, _ = self._repository()
        repository = observe_repository(canonical)
        repository["slug"] = "btmerr/agent-os-v1"
        self.enterContext(mock.patch(
            "agentos.oracle.planner.observe_repository", return_value=repository))
        transport = ScriptedTransport(turns)
        return Planner(self.graph, {"stub": transport}, {"stub"}), transport, canonical

    @staticmethod
    def _blocked(*check_ids):
        return {"ready": False, "checks": [
            {"id": check_id, "status": "blocked", "severity": "blocking",
             "remedy": f"Repair {check_id}"} for check_id in check_ids],
            "corrective_reply": "Fix the verification commands. Keep everything else unchanged."}

    def _correction_events(self):
        return [node.payload for node in self.graph.nodes_of_type("Event")
                if node.payload.get("kind") == "oracle.readiness_correction"]

    def test_start_corrects_blocked_proposal_and_records_accepted_event(self):
        original = _proposal("Plan the widget")
        corrected = _proposal("Plan the widget")
        corrected["mission"]["verification_commands"].append(
            ["python3", "-m", "agentos.widget", "--help"])
        planner, transport, canonical = self._readiness_planner([original, corrected])
        blocked = self._blocked("cli_smoke_coverage", "criteria_test_coverage")
        stream = Path(self.tmp.name) / "stream.jsonl"
        with mock.patch("agentos.oracle.planner.spec_gate.evaluate",
                        side_effect=[blocked, {"ready": True}]) as evaluate:
            result = planner.start(idea_text="Plan the widget", repo_root=str(canonical),
                                   engine="stub", stream_path=stream)

        self.assertEqual(result["state"], "SPEC_READY")
        mission = self.graph.require(result["mission_id"])
        # Agent OS adds the Mission field census to a spec writing agentos/*.py.
        self.assertEqual(mission.payload["verification_commands"],
                         [*corrected["mission"]["verification_commands"], ["python3", "-m", "unittest", "tests.test_mission_contract"]])
        self.assertNotIn(corrected["mission"]["verification_commands"][-1],
                         evaluate.call_args_list[0].args[0]["verification_commands"])
        self.assertEqual(evaluate.call_args_list[1].args[0], mission.payload)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(transport.calls[-1]["thread_id"], "thread-1")
        for key in ("schema", "stream_path", "reasoning_effort"):
            self.assertEqual(transport.calls[-1][key], transport.calls[0][key])
        self.assertEqual(transport.workdirs, [canonical.resolve(), canonical.resolve()])
        prompt = transport.prompts[-1]
        self.assertIn(json.dumps(blocked["checks"], sort_keys=True), prompt)
        self.assertIn(blocked["corrective_reply"], prompt)
        events = self._correction_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0], {
            "kind": "oracle.readiness_correction", "engine": "stub",
            "conversation_id": result["conversation_id"],
            "blocking_check_ids": ["cli_smoke_coverage", "criteria_test_coverage"],
            "corrective_reply": blocked["corrective_reply"],
            "prompt_ref": assembled_ref(READINESS_CORRECTION_TEMPLATE, prompt),
            "accepted": True, "restored": [],
            "blocking": _bounded_readiness_checks(
                [check for check in blocked["checks"] if check.get("severity") == "blocking"]),
            "outcome": "accepted",
        })
        conversations = list(self.graph.nodes_of_type("Conversation"))
        self.assertEqual(len(conversations), 1)
        self.assertEqual(len(conversations[0].payload["turns"]), 2)
        # The scripted planner records its goal as the one requirement it covers.
        self.assertEqual(conversations[0].payload["turns"][-1]["mission"],
                         with_requirements(original)["mission"])

    def test_still_blocked_reports_both_sets_after_exactly_one_correction(self):
        proposal = _proposal("Plan the widget")
        planner, transport, canonical = self._readiness_planner([proposal, proposal])
        first = self._blocked("cli_smoke_coverage", "criteria_test_coverage")
        after = self._blocked("cli_smoke_coverage")
        with mock.patch("agentos.oracle.planner.spec_gate.evaluate",
                        side_effect=[first, after]) as evaluate:
            with self.assertRaises(OracleError) as caught:
                planner.start(idea_text="Plan the widget", repo_root=str(canonical),
                              engine="stub")
        self.assertEqual(caught.exception.code, "oracle.spec_readiness_blocked")
        self.assertEqual(caught.exception.detail, {
            "first_blocking_checks": first["checks"],
            "post_correction_blocking_checks": after["checks"],
        })
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(transport.calls[-1]["thread_id"], "thread-1")
        self.assertEqual(list(self.graph.nodes_of_type("Mission")), [])
        events = self._correction_events()
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0]["accepted"])
        self.assertEqual(events[0]["outcome"], "still_blocked")
        self.assertEqual(events[0]["blocking_check_ids"],
                         ["cli_smoke_coverage", "criteria_test_coverage"])

    def test_reply_corrects_on_the_same_thread(self):
        planner, transport, canonical = self._readiness_planner([
            {"kind": "message", "text": "1. Which widget behavior should change?",
             "mission": None}, _proposal("Plan the widget"), _proposal("Plan the widget")])
        first = planner.start(idea_text="Plan the widget", repo_root=str(canonical),
                              engine="stub")
        with mock.patch("agentos.oracle.planner.spec_gate.evaluate", side_effect=[
                self._blocked("cli_smoke_coverage"), {"ready": True}]):
            result = planner.reply(conversation_id=first["conversation_id"],
                                   user_message="Update the widget output.")
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(transport.calls[-1], transport.calls[-2])
        self.assertEqual(transport.calls[-1]["thread_id"], "thread-1")
        self.assertEqual(transport.workdirs[-1], transport.workdirs[-2])
        self.assertEqual(len(self._correction_events()), 1)
        self.assertEqual(len(list(self.graph.nodes_of_type("Conversation"))), 2)
        self.assertEqual(len(self.graph.require(result["conversation_id"]).payload["turns"]), 4)

    def test_import_spec_blocks_without_a_correction_turn(self):
        planner, transport, canonical = self._readiness_planner([])
        spec = _proposal("Owner widget spec")["mission"]
        before = json.dumps(spec, sort_keys=True)
        blocked = self._blocked("cli_smoke_coverage")
        with mock.patch("agentos.oracle.planner.spec_gate.evaluate",
                        return_value=blocked) as evaluate:
            with self.assertRaises(OracleError) as caught:
                planner.import_spec(spec=spec, repo_root=str(canonical),
                                    execution_engine="stub")
        self.assertEqual(caught.exception.code, "oracle.spec_readiness_blocked")
        self.assertEqual(caught.exception.detail, {
            "first_blocking_checks": blocked["checks"],
            "post_correction_blocking_checks": blocked["checks"],
        })
        evaluate.assert_called_once()
        self.assertEqual(transport.calls, [])
        self.assertEqual(self._correction_events(), [])
        self.assertEqual(json.dumps(spec, sort_keys=True), before)
        self.assertEqual(list(self.graph.nodes_of_type("Mission")), [])

    def _move_observed_origin(self, remote: Path, canonical: Path) -> str:
        """Move the local origin/main observation without network access."""
        pushed = self._advance_origin(remote, canonical)
        git(canonical, "fetch", "-q", str(remote),
            f"+{pushed}:refs/remotes/origin/main")
        return pushed

    def _jobs_service(
        self, canonical: Path, transport: ScriptedTransport,
    ) -> tuple[Jobs, MissionService]:
        previous = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = self.tmp.name
        policy_api.reset_store()

        def restore_env():
            policy_api.reset_store()
            if previous is None:
                os.environ.pop("AGENTOS_STATE_ROOT", None)
            else:
                os.environ["AGENTOS_STATE_ROOT"] = previous

        self.addCleanup(restore_env)
        # Keep the production slug while forcing the recovery seam's
        # best-effort fetch to fail locally and deterministically. Tests move
        # the authoritative local origin/main ref explicitly above.
        git(canonical, "remote", "set-url", "origin",
            "https://github.com/btmerr/agent-os-v1.git")
        git(canonical, "config", "http.proxy", "http://127.0.0.1:9")
        service = self.make_service(
            oracle_transports={"stub": transport},
            engines={"stub": object()})
        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        return jobs, service

    def _assert_job_recovers_after_move(
        self, *, jobs: Jobs, job_id: str, remote: Path, canonical: Path,
        old_head: str, transport: ScriptedTransport, oracle_turns: int,
    ) -> None:
        original_evaluate = spec_gate_api.evaluate
        moved = []

        def move_once(*args, **kwargs):
            if not moved:
                moved.append(self._move_observed_origin(remote, canonical))
            return original_evaluate(*args, **kwargs)

        with mock.patch(
                "agentos.oracle.planner.spec_gate.evaluate",
                side_effect=move_once):
            jobs.launch(job_id)
            done = self._wait(jobs, job_id, "done")

        self.assertNotEqual(old_head, moved[0])
        self.assertEqual(done["result"]["state"], "SPEC_READY")
        self.assertEqual(
            done["result"]["mission"]["repository"]["base_commit"],
            moved[0])
        self.assertEqual(len(transport.workdirs), oracle_turns)
        self.assertEqual(
            [entry["retry_class"] for entry in done["automatic_retries"]],
            ["base_freshness"])

    def _register_and_handoff(
        self, canonical: Path, pushed_commit: str, state_root: Path,
    ) -> None:
        github_url = "https://github.com/btmerr/agent-os-v1.git"
        publisher = Path(self.tmp.name) / "publisher"
        git(canonical, "remote", "set-url", "origin", github_url)
        git(publisher, "remote", "set-url", "origin", github_url)
        RepositoryRegistry(state_root)._save({"btmerr/agent-os-v1": {
            "slug": "btmerr/agent-os-v1",
            "root": str(canonical.resolve()),
            "source": "github", "status": "linked",
        }})
        handoff_pushed_commit(
            publisher, pushed_commit, state_root=state_root)

    def test_post_push_handoff_advances_registered_clone_without_remote_fetch(self):
        remote, canonical, head_a = self._repository()
        head_b = self._advance_origin(remote, canonical)
        state_root = Path(self.tmp.name) / "state"

        with mock.patch(
                "agentos.git_inspection.subprocess.run",
                wraps=__import__("subprocess").run) as run:
            self._register_and_handoff(canonical, head_b, state_root)

        self.assertNotEqual(head_a, head_b)
        self.assertEqual(git(canonical, "rev-parse", "origin/main"), head_b)
        self.assertEqual(git(canonical, "rev-parse", "HEAD"), head_b)
        fetches = [
            list(call.args[0]) for call in run.call_args_list
            if "fetch" in call.args[0]
        ]
        self.assertTrue(fetches)
        self.assertFalse(any("origin" in argv for argv in fetches))
        self.assertTrue(any(
            str((Path(self.tmp.name) / "publisher").resolve()) in argv
                            for argv in fetches))

    def test_post_push_handoff_preserves_dirty_clone_and_reports_existing_error(self):
        remote, canonical, head_a = self._repository()
        head_b = self._advance_origin(remote, canonical)
        state_root = Path(self.tmp.name) / "state"
        dirty = canonical / "agentos" / "widget.py"
        dirty.write_text("operator work\n")

        with self.assertRaises(CanonicalCheckoutRefreshError) as raised:
            self._register_and_handoff(canonical, head_b, state_root)

        self.assertEqual(raised.exception.code, CANONICAL_CHECKOUT_DIRTY)
        self.assertEqual(git(canonical, "rev-parse", "HEAD"), head_a)
        self.assertEqual(dirty.read_text(), "operator work\n")

    def test_post_push_handoff_leaves_unmanaged_checkout_unchanged(self):
        remote, canonical, head_a = self._repository()
        head_b = self._advance_origin(remote, canonical)
        before_origin = git(canonical, "rev-parse", "origin/main")
        before_file = (canonical / "agentos" / "widget.py").read_text()

        refreshed = handoff_pushed_commit(
            Path(self.tmp.name) / "publisher", head_b,
            state_root=Path(self.tmp.name) / "unmanaged-state")

        self.assertIsNone(refreshed)
        self.assertEqual(git(canonical, "rev-parse", "HEAD"), head_a)
        self.assertEqual(git(canonical, "rev-parse", "origin/main"),
                         before_origin)
        self.assertEqual((canonical / "agentos" / "widget.py").read_text(),
                         before_file)

    def test_malformed_detail_never_counts_as_base_freshness_block(self):
        """Fail closed: only a parsed structured check triggers the retry
        refresh — a truncated or malformed detail merely CONTAINING the id
        text must not (reviewer blocker on the substring fallback)."""
        from agentos.oracle.jobs import _detail_blocks_base_freshness
        structured = ("[{'id': 'base_freshness', 'status': 'blocked', "
                      "'severity': 'blocking'}]")
        self.assertTrue(_detail_blocks_base_freshness(structured))
        self.assertFalse(_detail_blocks_base_freshness(
            "[{'id': 'base_freshness', 'sev"))
        self.assertFalse(_detail_blocks_base_freshness(
            "prose mentioning 'id': 'base_freshness' outside a list"))
        self.assertFalse(_detail_blocks_base_freshness(
            "[{'id': 'base_freshness', 'severity': 'advisory'}]"))
        self.assertFalse(_detail_blocks_base_freshness(""))

    def test_readiness_correction_replays_when_the_session_is_gone(self):
        # 2026-10-29: C09's readiness correction resumed its first turn's session
        # minutes later, found it gone on the worker, and spent a planning attempt.
        original = _proposal("Plan the widget")
        corrected = _proposal("Plan the widget")
        corrected["mission"]["verification_commands"].append(
            ["python3", "-m", "agentos.widget", "--help"])
        lost = OracleError("oracle.turn_failed",
                           "{'exit': 1, 'stderr': 'No conversation found with session ID: abc'}")
        planner, transport, canonical = self._readiness_planner([original, lost, corrected])
        blocked = self._blocked("cli_smoke_coverage", "criteria_test_coverage")
        with mock.patch("agentos.oracle.planner.spec_gate.evaluate",
                        side_effect=[blocked, {"ready": True}]):
            result = planner.start(idea_text="Plan the widget", repo_root=str(canonical), engine="stub")
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual([call["thread_id"] for call in transport.calls], [None, "thread-1", None])
        self.assertIn("original session is not available", transport.prompts[2])
        self.assertIn(transport.prompts[0][:200], transport.prompts[2])
        self.assertIn(blocked["corrective_reply"], transport.prompts[2])
        self.assertEqual(self.graph.require(result["mission_id"]).payload["verification_commands"],
                         [*corrected["mission"]["verification_commands"], ["python3", "-m", "unittest", "tests.test_mission_contract"]])

    def test_reply_replays_the_transcript_when_the_thread_is_gone_on_this_host(self):
        # A conversation planned on another host carries that host's CLI
        # session id; here the resume fails and the reply continues in a
        # fresh session with the transcript (2026-10-13).
        remote, canonical, head_a = self._repository()
        for stderr in ("No conversation found with session ID: abc",  # claude
                       "Error: thread/resume: thread/resume failed: no rollout found for thread id abc (code -32600)"):  # codex
            lost = OracleError("oracle.turn_failed", "{'exit': 1, 'stderr': '" + stderr + "'}")
            transport = ScriptedTransport([_proposal("Plan the widget"), lost,
                                           _proposal("Revise the widget plan")])
            planner = Planner(self.graph, {"stub": transport}, {"stub"})
            first = planner.start(idea_text="Plan the widget", repo_root=str(canonical), engine="stub")
            revised = planner.reply(conversation_id=first["conversation_id"],
                                    user_message="Revise this plan against the latest main.")
            self.assertEqual(transport.calls[1]["thread_id"], "thread-1", stderr)
            self.assertIsNone(transport.calls[2]["thread_id"])
            self.assertIn("original session is not available", transport.prompts[2])
            self.assertIn("[Brian] Plan the widget", transport.prompts[2])
            self.assertIn("[oracle proposal]", transport.prompts[2])
            self.assertIn("Revise this plan against the latest main.", transport.prompts[2])
            self.assertEqual(revised["state"], "SPEC_READY")
        # Any other failure, or a conversation without a thread, still raises.
        transport.turns.append(OracleError("oracle.turn_failed", "{'exit': 1, 'stderr': 'boom'}"))
        with self.assertRaises(OracleError):
            planner.reply(conversation_id=revised["conversation_id"], user_message="Again.")

    def _fly_reply_planner(self, canonical, engine, outcomes):
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        from tests.test_oracle_transport_schema_conformance import TRANSPORTS

        state = Path(self.tmp.name) / engine
        make_delegate, stream = TRANSPORTS[engine]
        requests = []
        for outcome in outcomes:
            if isinstance(outcome, dict):
                outcome["mission"].update(
                    criterion_obligations=None, execution_model=None,
                    execution_effort=None, structure_growth_budget=None)
                outcome["mission"]["delivery"].update(endpoint="pull_request", integrate_upstream=None)

        def transcript(request):
            if not requests or requests[-1] is not request:
                requests.append(request)
            outcome = outcomes[len(requests) - 1]
            worker.status = {"exit_code": int(isinstance(outcome, str))}
            if isinstance(outcome, str):
                return json.dumps({"type": "error", "error": outcome})
            return stream(json.dumps(outcome))

        worker = TurnMachines(transcript)
        host = RemoteHost.from_dict(fly_entry(
            canonical, engines=[engine], engine_slots={engine: 1}))
        transport = FlyOracleTransport(make_delegate(state), host, state_root=state,
                                       fly=worker.transport(state))
        return Planner(self.graph, {engine: transport}, {engine}), requests

    def test_fly_reply_recovers_a_lost_provider_session_once(self):
        from agentos.oracle.remote_turn import session_key

        _, canonical, _ = self._repository()
        for engine, lost in (
                ("claude", "No conversation found with session ID: sess-1"),
                ("codex", "no rollout found for thread id thread-1")):
            with self.subTest(engine=engine):
                planner, requests = self._fly_reply_planner(canonical, engine, [
                    _proposal("Plan the widget"), lost, _proposal("Revise the widget plan")])
                first = planner.start(idea_text="Plan the widget", repo_root=str(canonical),
                                      engine=engine)
                conversation = self.graph.require(first["conversation_id"])
                thread_id = conversation.payload["thread_id"]
                job_id = f"lost-session-{engine}"
                revised = planner.reply(
                    conversation_id=conversation.id, user_message="Revise the widget output.",
                    planning_job_id=job_id)
                self.assertEqual(revised["state"], "SPEC_READY")
                self.assertEqual(len(requests), 3)
                self.assertIn(thread_id, requests[1]["argv"])
                self.assertEqual(requests[1]["session_key"], session_key(engine, thread_id))
                self.assertIsNone(requests[2]["session_key"])
                self.assertNotIn("--resume", requests[2]["argv"])
                self.assertNotIn("resume", requests[2]["argv"])
                self.assertIn("[Brian] Plan the widget", requests[2]["prompt"])
                self.assertIn("[oracle] Ready: Plan the widget.", requests[2]["prompt"])
                self.assertIn('[oracle proposal] {"criteria_coverage": null', requests[2]["prompt"])
                self.assertIn("Revise the widget output.", requests[2]["prompt"])
                events = [node.payload for node in self.graph.nodes_of_type("Event")
                          if node.payload.get("kind") == "oracle.session_lost"
                          and node.payload.get("conversation_id") == conversation.id]
                self.assertEqual(events, [{
                    "kind": "oracle.session_lost", "conversation_id": conversation.id,
                    "engine": engine, "thread_id": thread_id,
                    "session_key": session_key(engine, thread_id), "planning_job_id": job_id,
                }])

    def test_fly_reply_does_not_retry_a_second_loss_or_other_failure(self):
        _, canonical, _ = self._repository()
        for engine, lost in (
                ("claude", "No conversation found with session ID: sess-1"),
                ("codex", "no rollout found for thread id thread-1")):
            for failures in ([lost, lost], ["provider exploded"], [lost, "provider exploded"]):
                with self.subTest(engine=engine, failures=failures):
                    planner, requests = self._fly_reply_planner(
                        canonical, engine, [_proposal("Plan the widget"), *failures])
                    first = planner.start(idea_text="Plan the widget", repo_root=str(canonical),
                                          engine=engine)
                    with self.assertRaises(OracleError) as caught:
                        planner.reply(conversation_id=first["conversation_id"], user_message="Revise it.")
                    self.assertEqual(caught.exception.code, "oracle.turn_failed")
                    self.assertEqual(len(requests), 1 + len(failures))
                    events = [node.payload for node in self.graph.nodes_of_type("Event")
                              if node.payload.get("kind") == "oracle.session_lost"
                              and node.payload.get("conversation_id") == first["conversation_id"]]
                    self.assertEqual(len(events), int(failures[0] == lost))

    def test_reply_refreshes_stale_pin_and_retains_it_for_later_turns(self):
        remote, canonical, head_a = self._repository()
        supplied = self._snapshot(canonical, remote, head_a)
        transport = ScriptedTransport([
            _proposal("Plan the widget"), _proposal("Revise the widget plan"),
            _proposal("Refine the revised plan"),
        ])
        run_turn = transport.run_turn

        def kimi_turn(**kwargs):
            turn = run_turn(**kwargs)
            return OracleTurn("kimi", kwargs.get("thread_id") or
                              f"session-{len(transport.calls)}",
                              turn.message, turn.tokens, turn.raw_stdout)

        transport.run_turn = kimi_turn
        planner = Planner(self.graph, {"kimi": transport}, {"kimi"})
        first = planner.start(
            idea_text="Plan the widget", repo_root=str(canonical),
            engine="kimi", planning_snapshot=supplied)
        original = self.graph.require(first["conversation_id"]).payload
        head_b = self._advance_origin(remote, canonical)
        self.assertNotEqual(head_a, head_b)

        revised = planner.reply(
            conversation_id=first["conversation_id"],
            user_message="Revise this plan against the latest main.")

        self.assertEqual(revised["mission"]["repository"]["base_commit"],
                         head_b)
        refreshed = self.graph.require(revised["conversation_id"]).payload
        self.assertIn("planning_snapshot", refreshed)
        self.assertEqual(refreshed["planning_snapshot"]["commit"], head_b)
        refreshed_root = Path(refreshed["planning_snapshot"]["snapshot_root"])
        self.assertEqual(transport.workdirs[-1], refreshed_root)
        self.assertEqual((refreshed_root / "agentos/widget.py").read_text(),
                         "two\n")
        self.assertEqual(refreshed["turns"][:len(original["turns"])],
                         original["turns"])
        self.assertEqual(len(transport.calls), 2)
        self.assertIsNone(transport.calls[-1]["thread_id"])
        self.assertIn("[Brian] Plan the widget", transport.prompts[-1])
        self.assertIn("[oracle proposal]", transport.prompts[-1])
        self.assertIn("planning directory changed", transport.prompts[-1])
        self.assertEqual(refreshed["thread_id"], "session-2")
        self.assertEqual(original["thread_id"], "session-1")
        for field in ("execution_role", "engine_mix",
                      "available_execution_engines"):
            self.assertEqual(refreshed[field], original[field])

        later = planner.reply(
            conversation_id=revised["conversation_id"],
            user_message="Keep the same base and tighten the wording.")
        later_head = self.graph.require(later["conversation_id"]).payload
        self.assertIn("planning_snapshot", later_head)
        self.assertEqual(later_head["planning_snapshot"],
                         refreshed["planning_snapshot"])
        self.assertEqual(transport.workdirs[-1], refreshed_root)
        self.assertEqual(transport.calls[-1]["thread_id"], "session-2")
        self.assertEqual(later["mission"]["repository"]["base_commit"],
                         head_b)

    def test_reply_keeps_a_matching_pin_without_refresh(self):
        remote, canonical, head_a = self._repository()
        supplied = self._snapshot(canonical, remote, head_a)
        transport = ScriptedTransport([
            _proposal("Plan the widget"), _proposal("Refine the widget"),
        ])
        planner = Planner(self.graph, {"kimi": transport}, {"kimi"})
        first = planner.start(
            idea_text="Plan the widget", repo_root=str(canonical),
            engine="kimi", planning_snapshot=supplied)

        replied = planner.reply(
            conversation_id=first["conversation_id"],
            user_message="Refine the wording without changing the base.")

        head = self.graph.require(replied["conversation_id"]).payload
        self.assertEqual(head["planning_snapshot"], supplied)
        self.assertEqual(transport.workdirs[-1],
                         Path(supplied["snapshot_root"]))
        self.assertEqual(transport.calls[-1]["thread_id"], "thread-1")

    def _state_root(self) -> Path:
        state = Path(self.tmp.name) / "state"
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(state)}))
        return state

    def _owned_conversation(self, turns: list) -> tuple:
        """A conversation pinned under <state-root>/planning-snapshots/<job>/."""
        remote, canonical, head_a = self._repository()
        job_root = self._state_root() / "planning-snapshots" / "job-0001"
        supplied = self._snapshot(canonical, remote, head_a,
                                  job_root / "worktree")
        transport = ScriptedTransport(turns)
        planner = Planner(self.graph, {"stub": transport}, {"stub"})
        first = planner.start(
            idea_text="Plan the widget", repo_root=str(canonical),
            engine="stub", planning_snapshot=supplied)
        return remote, canonical, job_root, supplied, planner, transport, first

    @staticmethod
    def _listed_worktrees(canonical: Path) -> list[str]:
        return [line.split(" ", 1)[1] for line in git(
            canonical, "worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")]

    def test_refreshing_reply_removes_the_superseded_snapshot_folder(self):
        remote, canonical, job_root, supplied, planner, transport, first = (
            self._owned_conversation([_proposal("Plan the widget"),
                                      _proposal("Revise the widget plan")]))
        head_b = self._move_observed_origin(remote, canonical)

        revised = planner.reply(
            conversation_id=first["conversation_id"],
            user_message="Revise this plan against the latest main.")

        self.assertEqual(revised["mission"]["repository"]["base_commit"],
                         head_b)
        pinned = self.graph.require(
            revised["conversation_id"]).payload["planning_snapshot"]
        self.assertEqual(
            [path.name for path in job_root.iterdir() if path.is_dir()],
            [f"refresh-{head_b}"])
        self.assertEqual(Path(pinned["snapshot_root"]),
                         (job_root / f"refresh-{head_b}").resolve())
        listed = self._listed_worktrees(canonical)
        self.assertNotIn(supplied["snapshot_root"], listed)
        self.assertIn(pinned["snapshot_root"], listed)
        self.assertEqual(transport.workdirs[-1], Path(pinned["snapshot_root"]))

    def test_reply_rebuilds_a_deleted_snapshot_folder_at_current_origin(self):
        remote, canonical, job_root, supplied, planner, transport, first = (
            self._owned_conversation([_proposal("Plan the widget"),
                                      _proposal("Revise the widget plan"),
                                      _proposal("Refine the widget plan")]))
        head_a = supplied["commit"]
        # Folder gone, origin unchanged: rebuilt at the same commit.
        shutil.rmtree(job_root)
        rebuilt = planner.reply(
            conversation_id=first["conversation_id"],
            user_message="Revise the wording.")
        self.assertEqual(rebuilt["state"], "SPEC_READY")
        self.assertEqual(rebuilt["mission"]["repository"]["base_commit"],
                         head_a)
        pinned = self.graph.require(
            rebuilt["conversation_id"]).payload["planning_snapshot"]
        self.assertTrue(Path(pinned["snapshot_root"]).is_dir())
        self.assertEqual(transport.workdirs[-1], Path(pinned["snapshot_root"]))
        self.assertNotIn(supplied["snapshot_root"],
                         self._listed_worktrees(canonical))

        # Folder gone after origin moved: rebuilt at the new origin/main.
        shutil.rmtree(job_root)
        head_b = self._move_observed_origin(remote, canonical)
        moved = planner.reply(
            conversation_id=rebuilt["conversation_id"],
            user_message="Revise this plan against the latest main.")
        self.assertEqual(moved["state"], "SPEC_READY")
        self.assertEqual(moved["mission"]["repository"]["base_commit"],
                         head_b)
        pinned = self.graph.require(
            moved["conversation_id"]).payload["planning_snapshot"]
        self.assertEqual(pinned["commit"], head_b)
        self.assertEqual(
            (Path(pinned["snapshot_root"]) / "agentos/widget.py").read_text(),
            "two\n")
        self.assertEqual(
            [path.name for path in job_root.iterdir() if path.is_dir()],
            [f"refresh-{head_b}"])

    def test_reply_still_refuses_an_existing_dirty_or_moved_snapshot(self):
        remote, canonical, job_root, supplied, planner, transport, first = (
            self._owned_conversation([_proposal("Plan the widget")]))
        snapshot = Path(supplied["snapshot_root"])
        widget = snapshot / "agentos" / "widget.py"
        widget.write_text("local edit\n")
        with self.assertRaises(OracleError) as dirty:
            planner.reply(conversation_id=first["conversation_id"],
                          user_message="Revise the wording.")
        self.assertEqual(dirty.exception.code,
                         "repository.planning_snapshot_invalid")

        widget.write_text("one\n")
        head_b = self._move_observed_origin(remote, canonical)
        git(snapshot, "checkout", "--quiet", "--detach", head_b)
        with self.assertRaises(OracleError) as moved:
            planner.reply(conversation_id=first["conversation_id"],
                          user_message="Revise the wording.")
        self.assertEqual(moved.exception.code,
                         "repository.planning_snapshot_invalid")
        self.assertTrue(snapshot.is_dir())
        self.assertEqual(len(transport.calls), 1)

    def test_reply_survives_a_failed_snapshot_removal(self):
        remote, canonical, job_root, supplied, planner, transport, first = (
            self._owned_conversation([_proposal("Plan the widget"),
                                      _proposal("Revise the widget plan")]))
        head_b = self._move_observed_origin(remote, canonical)
        real_run = subprocess.run

        def refuse_removal(argv, *args, **kwargs):
            if list(argv[1:3]) == ["worktree", "remove"]:
                raise OSError("simulated worktree removal failure")
            return real_run(argv, *args, **kwargs)

        with mock.patch("agentos.oracle.planner.subprocess.run",
                        side_effect=refuse_removal), \
                self.assertLogs("agentos.oracle.planner", "WARNING") as logs:
            revised = planner.reply(
                conversation_id=first["conversation_id"],
                user_message="Revise this plan against the latest main.")

        self.assertEqual(revised["state"], "SPEC_READY")
        self.assertEqual(revised["mission"]["repository"]["base_commit"],
                         head_b)
        self.assertTrue(any(supplied["snapshot_root"] in line
                            for line in logs.output), logs.output)
        self.assertTrue(Path(supplied["snapshot_root"]).is_dir())

    def test_refreshed_pin_outside_the_state_root_stays_in_place(self):
        remote, canonical, head_a = self._repository()
        self._state_root()
        supplied = self._snapshot(canonical, remote, head_a)
        transport = ScriptedTransport([_proposal("Plan the widget"),
                                       _proposal("Revise the widget plan")])
        planner = Planner(self.graph, {"stub": transport}, {"stub"})
        first = planner.start(
            idea_text="Plan the widget", repo_root=str(canonical),
            engine="stub", planning_snapshot=supplied)
        head_b = self._move_observed_origin(remote, canonical)

        revised = planner.reply(
            conversation_id=first["conversation_id"],
            user_message="Revise this plan against the latest main.")

        self.assertEqual(revised["mission"]["repository"]["base_commit"],
                         head_b)
        self.assertTrue(Path(supplied["snapshot_root"]).is_dir())
        self.assertIn(supplied["snapshot_root"],
                      self._listed_worktrees(canonical))

    def test_readiness_reobservation_rebuilds_but_removes_no_folder(self):
        remote, canonical, job_root, supplied, planner, transport, first = (
            self._owned_conversation([_proposal("Plan the widget")]))
        conversation = self.graph.head_of(first["conversation_id"])
        mission = {"repository": {"root": str(canonical.resolve())}}
        head_b = self._move_observed_origin(remote, canonical)

        rebased, observed_root = planner._reobserve_readiness_base(
            conversation, mission, "job-0001")

        self.assertEqual(rebased["repository"]["base_commit"], head_b)
        self.assertEqual(Path(observed_root),
                         (job_root / f"refresh-{head_b}").resolve())
        self.assertTrue(Path(supplied["snapshot_root"]).is_dir())
        self.assertIn(supplied["snapshot_root"],
                      self._listed_worktrees(canonical))

        # A deleted bound folder is rebuilt at current origin/main.
        shutil.rmtree(supplied["snapshot_root"])
        shutil.rmtree(observed_root)
        rebased, observed_root = planner._reobserve_readiness_base(
            conversation, mission, "job-0001")
        self.assertEqual(rebased["repository"]["base_commit"], head_b)
        self.assertEqual(
            (Path(observed_root) / "agentos/widget.py").read_text(), "two\n")

    def test_start_retains_its_supplied_pin_without_refresh(self):
        remote, canonical, head_a = self._repository()
        supplied = self._snapshot(canonical, remote, head_a)
        head_b = self._advance_origin(remote, canonical)
        self.assertNotEqual(head_a, head_b)
        transport = ScriptedTransport([_proposal("Plan the pinned widget")])
        planner = Planner(self.graph, {"stub": transport}, {"stub"})

        with mock.patch.object(
                Planner, "_refresh_stale_planning_snapshot",
                side_effect=AssertionError("start refreshed its snapshot")):
            started = planner.start(
                idea_text="Plan the pinned widget", repo_root=str(canonical),
                engine="stub", planning_snapshot=supplied)

        self.assertEqual(started["mission"]["repository"]["base_commit"],
                         head_a)
        head = self.graph.require(started["conversation_id"]).payload
        self.assertEqual(head["planning_snapshot"], supplied)
        self.assertEqual(transport.workdirs[-1],
                         Path(supplied["snapshot_root"]))

    def test_start_with_refresh_intent_replans_from_the_advanced_head(self):
        remote, canonical, head_a = self._repository()
        supplied = self._snapshot(canonical, remote, head_a)
        head_b = self._advance_origin(remote, canonical)
        self.assertNotEqual(head_a, head_b)
        transport = ScriptedTransport([_proposal("Replan the widget")])
        planner = Planner(self.graph, {"stub": transport}, {"stub"})

        started = planner.start(
            idea_text="Replan the widget against the latest main",
            repo_root=str(canonical), engine="stub",
            planning_snapshot=supplied, refresh_planning_snapshot=True)

        self.assertEqual(started["mission"]["repository"]["base_commit"],
                         head_b)
        head = self.graph.require(started["conversation_id"]).payload
        self.assertEqual(head["planning_snapshot"]["commit"], head_b)
        refreshed_root = Path(head["planning_snapshot"]["snapshot_root"])
        self.assertNotEqual(refreshed_root, Path(supplied["snapshot_root"]))
        self.assertEqual(transport.workdirs[-1], refreshed_root)
        self.assertEqual((refreshed_root / "agentos/widget.py").read_text(),
                         "two\n")

    def test_start_with_refresh_intent_keeps_a_current_pin(self):
        remote, canonical, head_a = self._repository()
        supplied = self._snapshot(canonical, remote, head_a)
        transport = ScriptedTransport([_proposal("Plan the current widget")])
        planner = Planner(self.graph, {"stub": transport}, {"stub"})

        started = planner.start(
            idea_text="Plan the widget", repo_root=str(canonical),
            engine="stub", planning_snapshot=supplied,
            refresh_planning_snapshot=True)

        self.assertEqual(started["mission"]["repository"]["base_commit"],
                         head_a)
        head = self.graph.require(started["conversation_id"]).payload
        self.assertEqual(head["planning_snapshot"], supplied)
        self.assertEqual(transport.workdirs[-1],
                         Path(supplied["snapshot_root"]))

    def test_new_idea_job_recovers_when_origin_moves_during_readiness(self):
        remote, canonical, head_a = self._repository()
        transport = ScriptedTransport([_proposal("Plan the moved widget")])
        jobs, _service = self._jobs_service(canonical, transport)
        job_id = jobs.submit(kind="new_idea", request={
            "idea_text": "Plan the widget", "repo_root": str(canonical),
            "engine": "stub"}, launch=False)
        self._assert_job_recovers_after_move(
            jobs=jobs, job_id=job_id, remote=remote, canonical=canonical,
            old_head=head_a, transport=transport, oracle_turns=1)

    def test_reply_job_recovers_when_origin_moves_during_readiness(self):
        remote, canonical, head_a = self._repository()
        transport = ScriptedTransport([
            _proposal("Plan the widget"),
            _proposal("Correct the widget plan"),
        ])
        jobs, service = self._jobs_service(canonical, transport)
        initial = service.new_idea(
            idea_text="Plan the widget", repo_root=str(canonical),
            engine="stub")
        job_id = jobs.submit(kind="reply", request={
            "conversation_id": initial["conversation_id"],
            "message": "Correct the plan against the latest main."},
            launch=False)
        self._assert_job_recovers_after_move(
            jobs=jobs, job_id=job_id, remote=remote, canonical=canonical,
            old_head=head_a, transport=transport, oracle_turns=2)

    def test_retried_managed_job_replans_against_advanced_origin(self):
        """End-to-end regression: a managed planning job pinned at one
        commit fails readiness because origin/main advanced across one of
        its writable paths; retrying the same job refreshes the pin and the
        emitted proposal names the new head."""
        prev_state_root = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = self.tmp.name
        policy_api.reset_store()

        def restore_env():
            policy_api.reset_store()
            if prev_state_root is None:
                os.environ.pop("AGENTOS_STATE_ROOT", None)
            else:
                os.environ["AGENTOS_STATE_ROOT"] = prev_state_root

        self.addCleanup(restore_env)
        remote, canonical, head_a = self._repository()
        github_url = "https://github.com/btmerr/agent-os-v1.git"
        # The recorded origin URL must yield the btmerr/agent-os-v1 slug so
        # the readiness gate engages, but no git transport may ever leave
        # the local fixture. `git remote get-url` (the slug source) expands
        # insteadOf rewrites, so the rewrite may only live while
        # prepare_planning_snapshot resolves the remote; afterwards a dead
        # loopback proxy makes the retried turn's best-effort refresh fetch
        # fail fast and deterministically, leaving the canonical checkout's
        # own origin/main ref as the only freshness observation.
        git(canonical, "remote", "set-url", "origin", github_url)
        git(canonical, "config", f"url.file://{remote}.insteadOf",
            github_url)
        state_root = Path(self.tmp.name) / "state"
        registry = RepositoryRegistry(state_root)
        registry._save({"btmerr/agent-os-v1": {
            "slug": "btmerr/agent-os-v1",
            "root": str(canonical.resolve()),
            "source": "github", "status": "linked",
        }})
        transport = ScriptedTransport([
            _proposal("Plan the widget"), _proposal("Replan the widget"),
        ])
        # The native service's state root is the fixture's root / "state".
        service = self.make_service(
            oracle_transports={"stub": transport},
            engines={"stub": object()})
        self.assertEqual(service.state_root, state_root)
        idea = service.queue_idea(
            "Plan the widget change", str(canonical), "sam")
        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        job_id = jobs.submit(kind="plan_queued_idea", request={
            "idea_id": idea["id"], "engine": "stub",
            "managed_planning_source": True}, launch=False)
        # Pin the job's snapshot at head_a, then advance origin/main
        # across the proposal's writable path before the first attempt
        # runs its readiness checks.
        pinned = registry.prepare_planning_snapshot(canonical, job_id)
        self.assertEqual(pinned["commit"], head_a)
        git(canonical, "config", "--unset",
            f"url.file://{remote}.insteadOf")
        git(canonical, "config", "http.proxy", "http://127.0.0.1:9")
        head_b = self._advance_origin(remote, canonical)
        self.assertNotEqual(head_a, head_b)
        publisher = Path(self.tmp.name) / "publisher"
        git(publisher, "remote", "set-url", "origin", github_url)
        handoff_pushed_commit(publisher, head_b, state_root=state_root)
        self.assertEqual(git(canonical, "rev-parse", "origin/main"), head_b)
        self.assertEqual(git(canonical, "rev-parse", "HEAD"), head_b)

        jobs.launch(job_id)
        # Composed semantics of the 2026-08-27 throughput wave: a
        # base_freshness readiness block no longer surfaces as a job
        # error awaiting a manual retry — the job auto-retries once
        # against the advanced origin and finishes on its own.
        done = self._wait(jobs, job_id, "done")

        retries = done.get("automatic_retries") or []
        self.assertEqual(
            [entry["retry_class"] for entry in retries],
            ["base_freshness"])
        # The native job store records the trigger as the observed base move.
        self.assertEqual(retries[0]["trigger"], {"observed_base": {
            "check": "base_freshness", "from_base_commit": head_a,
            "observed_origin_main": head_b}})
        self.assertEqual(transport.workdirs[0],
                         Path(pinned["snapshot_root"]))

        self.assertEqual(done["result"]["state"], "SPEC_READY")
        self.assertEqual(
            done["result"]["mission"]["repository"]["base_commit"],
            head_b)
        # The sanctioned freshness remedy re-emits the SAME proposal with
        # only the base pin advanced: the original turn's tree (head_a
        # content) stands, and no second oracle turn is spent on the
        # retry — the base moves, nothing else does.
        self.assertEqual(
            (Path(transport.workdirs[-1]) / "agentos/widget.py").read_text(),
            "one\n")
        # The stored owner request never gained the retry-only intent.
        self.assertNotIn("refresh_planning_snapshot",
                         jobs.get(job_id)["request"])

    @staticmethod
    def _wait(jobs, job_id, status):
        wait_until(
            lambda: jobs.get(job_id)["status"] == status,
            describe=f"planning job {job_id} reaching status {status!r}",
            evidence=lambda: jobs.get(job_id))
        return jobs.get(job_id)


class OriginObservationGitHubStateTest(unittest.TestCase):
    """2026-10-28: the planner's fetch ran with PATH alone, so the gh credential
    helper wrote .local/state/gh/device-id into the canonical checkout and every
    later plan was refused as a dirty checkout."""

    def observe(self, environment):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return mock.Mock(returncode=0, stdout="a" * 40 + "\n")
        with tempfile.TemporaryDirectory() as checkout, mock.patch.dict(os.environ, environment), \
                mock.patch("agentos.oracle.planner.subprocess.run", side_effect=run):
            os.environ.pop("GH_CONFIG_DIR", None)
            self.assertEqual(Planner._observe_origin_main(checkout), "a" * 40)
        return calls

    def test_fetch_keeps_gh_state_under_the_private_home(self):
        with tempfile.TemporaryDirectory() as home:
            calls = self.observe({"HOME": home})
        argv, fetch = calls[0]
        self.assertIn("fetch", argv)
        self.assertEqual(fetch["env"]["HOME"], home)
        self.assertEqual(fetch["env"]["PATH"], "/usr/bin:/bin")
        for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            self.assertTrue(fetch["env"][name].startswith(home + os.sep), name)

    def test_fetch_is_skipped_when_no_private_home_resolves(self):
        calls = self.observe({"HOME": ""})
        self.assertEqual([argv for argv, _ in calls if "fetch" in argv], [])
        self.assertTrue(any("rev-parse" in argv for argv, _ in calls))


if __name__ == "__main__":
    unittest.main()
