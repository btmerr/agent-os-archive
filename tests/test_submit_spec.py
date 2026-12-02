"""Owner-authored specs reach SPEC_READY with unchanged authority rules."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import subprocess
import threading
import unittest
from unittest import mock
from pathlib import Path

from agentos.mission import MissionError, mission_digest
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleError
from agentos.routing_ledger import RoutingPolicyError
from agentos.service import ServiceError
from tests.factories import NativeGraphCase


def _git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True,
        check=True, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                         "HOME": str(cwd),
                         "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    ).stdout.strip()


def _spec(**overrides):
    spec = {
        "goal": "add a bounded widget to the cockpit",
        "outcome": "the widget renders",
        "why": "owner-authored fast-lane spec",
        "included_scope": ["docs/widget.md gains the widget section"],
        "excluded_scope": ["no code changes"],
        # Names no file, so a test that overrides writable_paths still
        # passes the spec lint (spec_gate file_outside_writable_paths).
        "success_criteria": ["the widget section is documented"],
        "writable_paths": ["docs/widget.md"],
        "verification_commands": [["python3", "-c", "print('ok')"]],
        "limits": {"timeout_seconds": 900, "max_files": 2,
                   "max_diff_lines": 100},
    }
    spec.update(overrides)
    return spec


@contextmanager
def _routing_history():
    # A native graph reads routing history from the scoreboard's last report.
    observations = (
        ("agentos.storage.scoreboard_report.ScoreboardObservations.observe",
         ({"routing_ledger": {"rows": []}, "engine_score_rows": []}, {"state": "ready"})),
        ("agentos.oracle.planner.Planner._successor_routing_context", None),
    )
    with ExitStack() as stack:
        yield [stack.enter_context(mock.patch(name, return_value=value))
               for name, value in observations]


def _count_write_transactions(graph):
    """Keep graph._tx_depth as the number of open write transactions on this
    graph, which the borrowing classes' process probes read."""
    transaction, guard = graph.transaction, threading.Lock()
    graph._tx_depth = 0

    @contextmanager
    def counted():
        with guard:
            graph._tx_depth += 1
        try:
            with transaction() as store:
                yield store
        finally:
            with guard:
                graph._tx_depth -= 1
    graph.transaction = counted


def set_up_submit_spec(case):
    """Give an already set-up NativeGraphCase the submit-spec fixture: a seeded
    git repository under case.root, a Planner, and a native MissionService."""
    case.repo = case.root / "repo"
    case.repo.mkdir()
    _git(case.repo, "init", "-b", "main")
    (case.repo / "README.md").write_text("hello\n")
    _git(case.repo, "add", "README.md")
    _git(case.repo, "commit", "-m", "seed")
    case.head = _git(case.repo, "rev-parse", "HEAD")
    case.planner = Planner(
        case.graph, transports={},
        execution_engines={"codex", "claude"})
    case.service = case.make_service()
    _count_write_transactions(case.graph)
    case.service.check_engine_mix = lambda **_kwargs: {}
    case.service._planning_execution_engines = (
        lambda _engine: {"codex", "claude"})


class SubmitSpecTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        set_up_submit_spec(self)

    def submit(self, *, origin_idea=None, spec=None):
        return self.service.submit_spec(
            spec=spec or _spec(), repo_root=str(self.repo),
            origin_idea=origin_idea)

    def graph_counts(self):
        return {
            kind: len(self.graph.nodes_of_type(kind, limit=1000))
            for kind in ("Idea", "Conversation", "Mission", "Decision", "Answer", "Run")
        }

    def test_explicit_roles_do_not_read_routing_history(self):
        for requested, expected in ((None, "gpt-6.1-sol"), ("gpt-5.5", "gpt-5.5")):
            with self.subTest(model=requested), _routing_history() as history:
                spec = _spec(**({"model": requested} if requested else {}))
                view = self.service.submit_spec(
                    spec=spec, repo_root=str(self.repo),
                    execution_engine="codex", review_engine="claude")
                for call in history:
                    call.assert_not_called()
                mission = view["mission"]
                self.assertEqual(view["state"], "SPEC_READY")
                self.assertEqual(mission["engine"], "codex")
                self.assertEqual(mission["model"], expected)
                self.assertEqual(mission["engine_mix"]["review"], "claude")
                self.assertEqual(mission["routing_decision"]["winning_rule"], "owner-directive")
                self.assertEqual(view["mission_digest"], mission_digest(mission))

    def test_unresolved_role_keeps_historical_routing(self):
        for executor, reviewer in ((None, None), ("codex", None), (None, "claude")):
            with self.subTest(executor=executor, reviewer=reviewer), _routing_history() as history:
                view = self.planner.import_spec(
                    spec=_spec(), repo_root=str(self.repo),
                    execution_engine=executor, review_engine=reviewer)
                self.assertEqual(view["state"], "SPEC_READY")
                for call in history:
                    call.assert_called_once()

    def test_explicit_roles_still_reject_ineligible_or_conflicting_choices(self):
        cases = (
            ("grok", "claude", _spec(), MissionError, "routing.owner_engine_unavailable"),
            ("codex", "codex", _spec(), RoutingPolicyError, "engine-ineligible"),
            ("codex", "claude", _spec(model="claude-opus-5"), OracleError,
             "routing.owner_model_incompatible"),
        )
        for executor, reviewer, spec, error, message in cases:
            with self.subTest(executor=executor, reviewer=reviewer), _routing_history() as history:
                with self.assertRaisesRegex(error, message):
                    self.planner.import_spec(
                        spec=spec, repo_root=str(self.repo),
                        execution_engine=executor, review_engine=reviewer)
                for call in history:
                    call.assert_not_called()

    def test_owner_spec_reply_uses_planner_and_preserves_execution_selection(self):
        from tests.factories import ScriptedOracleTransport
        from tests.test_planning_interview import proposal
        parsed = proposal()
        parsed['mission'].update(_spec())
        for engine, model in (('claude', None), ('codex', 'gpt-5.5'),
                              ('claude', 'claude-opus-5.5'), ('claude', 'claude-fable-5.1')):
            with self.subTest(engine=engine):
                view = self.planner.import_spec(spec=_spec(**({'model': model} if model else {})),
                    repo_root=str(self.repo), execution_engine=engine)
                original = self.graph.require(view['conversation_id'])
                planner = Planner(self.graph, transports={'codex': ScriptedOracleTransport([parsed])},
                                  execution_engines={'codex', 'claude'})
                revised = planner.reply(conversation_id=original.id, user_message='Correct the retained candidate.')
                self.assertEqual(revised['state'], 'SPEC_READY')
                self.assertEqual(revised['mission']['engine'], engine)
                self.assertEqual(revised['mission']['engine_mix']['planning'], 'codex')
                self.assertEqual(self.graph.require(original.id).payload['engine'], 'owner_spec')
                if model:
                    self.assertEqual(revised['mission']['model'], model)
                if engine == 'claude':
                    from agentos.runner.claude import ClaudeAdapter
                    selected = revised['mission']['model']
                    self.assertEqual(selected, model or 'claude-opus-5-5')
                    argv = ClaudeAdapter(executable=Path('/usr/bin/true')).build_argv(
                        worktree=self.repo, model=selected)
                    self.assertEqual(argv[argv.index('--model') + 1], selected)

    def test_registrar_edit_preserves_explicit_writable_paths(self):
        # A registered prompt in this file does not prove the proposed
        # change needs a pin edit. Required proof grants no write access.
        from agentos.verification_preflight import PROMPT_REGISTRAR_MARKER
        (self.repo / "agentos").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "agentos" / "prompts.py").write_text(
            f"T = {PROMPT_REGISTRAR_MARKER}'x', 1, 'text')\n")
        (self.repo / "tests" / "test_prompt_registry.py").write_text("PIN = 1\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "registrar")
        spec = _spec(writable_paths=["agentos/prompts.py"],
                     included_scope=["agentos/prompts.py bumps the template"],
                     success_criteria=["agentos/prompts.py carries version 2"])

        view = self.planner.import_spec(spec=spec, repo_root=str(self.repo), actor="brian")

        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(view["mission"]["writable_paths"], ["agentos/prompts.py"])
        explicit = self.planner.import_spec(spec={**spec, "writable_paths": [
            "agentos/prompts.py", "tests/test_prompt_registry.py"]},
            repo_root=str(self.repo), actor="brian")
        self.assertEqual(explicit["mission"]["writable_paths"], [
            "agentos/prompts.py", "tests/test_prompt_registry.py"])
        self.assertNotEqual(view["mission_digest"], explicit["mission_digest"])
        plain = self.planner.import_spec(spec=_spec(), repo_root=str(self.repo), actor="brian")
        self.assertEqual(plain["mission"]["writable_paths"], ["docs/widget.md"])

    def test_missing_writable_paths_is_a_typed_incomplete_spec(self):
        spec = _spec()
        del spec["writable_paths"]
        with self.assertRaises(OracleError) as raised:
            self.planner.import_spec(spec=spec, repo_root=str(self.repo), actor="brian")
        self.assertEqual(raised.exception.code, "oracle.proposal_incomplete")
        self.assertIn("invalid:writable_paths", raised.exception.detail)

    def test_complete_spec_reaches_spec_ready_with_digest(self):
        view = self.planner.import_spec(
            spec=_spec(), repo_root=str(self.repo), actor="brian")
        self.assertEqual(view["state"], "SPEC_READY")
        mission = view["mission"]
        self.assertEqual(view["mission_digest"], mission_digest(mission))
        self.assertTrue(view["decision_id"])
        self.assertEqual(mission["engine_mix"]["planning"], "owner_spec")

    def test_approval_without_its_canonical_decision_refuses_without_answer_or_transition(self):
        view = self.submit()
        mission = self.graph.put_node("Mission", dict(view["mission"]), {"creator": "fixture"})
        # Native planning binds one mission per conversation revision, so a
        # decision-less revision proposes the second mission.
        source = self.graph.require(view["conversation_id"])
        revision = self.graph.put_node("Conversation", dict(source.payload), {"creator": "fixture"})
        self.graph.put_edge(revision.id, source.id, "supersedes")
        self.graph.put_edge(revision.id, mission.id, "proposes")
        self.service._absorb_planner_view({"state": "SPEC_READY", "conversation_id": revision.id,
                                          "mission_id": mission.id})
        before = len(self.graph.nodes_of_type("Answer"))
        with self.assertRaises(ServiceError) as caught:
            self.service.approve(mission_id=mission.id, digest=mission_digest(dict(mission.payload)),
                base_commit=mission.payload["repository"]["base_commit"])
        self.assertEqual(caught.exception.code, "approve.decision_missing")
        self.assertIn(mission.id, str(caught.exception.detail))
        self.assertEqual(self.service._mission_row(mission.id)["state"], "SPEC_READY")
        self.assertEqual(len(self.graph.nodes_of_type("Answer")), before)

    def test_approval_with_its_decision_records_a_launch_bound_answer(self):
        view = self.submit(spec=_spec(verification_commands=[
            ["python3", "-c", "from pathlib import Path; assert Path('README.md').is_file()"]]))
        with mock.patch.object(self.service, "_run_effects"):
            self.service.approve(mission_id=view["mission_id"], digest=view["mission_digest"],
                                 base_commit=view["mission"]["repository"]["base_commit"])
        answer = self.service._delivery_approval(view["mission_id"], dict(view["mission"]))
        self.assertIsNotNone(answer)
        self.assertEqual(answer.payload["choice"], "approve")
        self.assertEqual(self.service._mission_row(view["mission_id"])["state"], "APPROVED")

    def test_failed_decision_append_rolls_back_mission_and_proposal(self):
        put = self.graph.put_node
        before = self.graph_counts()
        def fail_card(kind, *args, **kwargs):
            if kind == "Decision":
                raise RuntimeError("fixture card write failure")
            return put(kind, *args, **kwargs)
        with mock.patch.object(self.graph, "put_node", side_effect=fail_card):
            with self.assertRaisesRegex(RuntimeError, "fixture card write failure"):
                self.submit()
        after = self.graph_counts()
        self.assertEqual((after["Mission"], after["Decision"]), (before["Mission"], before["Decision"]))

    def test_conversation_head_move_during_card_preparation_refuses_publication(self):
        before = self.graph_counts()
        def move_head(payload, findings):
            source = self.graph.nodes_of_type("Conversation")[-1]
            newer = self.graph.put_node("Conversation", dict(source.payload), {"creator": "fixture"})
            self.graph.put_edge(newer.id, source.id, "supersedes")
            return findings
        with mock.patch("agentos.oracle.planner._structure_growth_decision_preflight", side_effect=move_head):
            with self.assertRaises(OracleError) as caught:
                self.submit()
        self.assertEqual(caught.exception.code, "oracle.proposal_conversation_moved")
        after = self.graph_counts()
        self.assertEqual((after["Mission"], after["Decision"]), (before["Mission"], before["Decision"]))

    def test_owner_codex_model_is_bound_and_reaches_adapter(self):
        from agentos.runner.codex import CodexAdapter
        view = self.planner.import_spec(
            spec=_spec(model="gpt-6-astra"), repo_root=str(self.repo),
            execution_engine="codex")
        mission = view["mission"]
        self.assertEqual(mission["model"], "gpt-6-astra")
        self.assertEqual(mission["routing_decision"]["model"], "gpt-6-astra")
        self.assertEqual(mission["routing_decision"]["evidence"]["owner_model"],
                         "gpt-6-astra")
        self.assertEqual(view["mission_digest"], mission_digest(mission))
        self.assertNotEqual(view["mission_digest"],
                            mission_digest({**mission, "model": "gpt-5.6-sol"}))
        argv = CodexAdapter(executable=Path("/usr/bin/true")).build_argv(
            worktree=self.repo, model=mission["model"],
            effort=mission["execution_effort"])
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6-astra")

    def assert_codex_sol_bound(self, view, *, planning):
        from agentos.runner.codex import CodexAdapter
        mission = view["mission"]
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(mission["engine"], "codex")
        self.assertEqual(mission["engine_mix"], {
            "planning": planning, "execution": "codex",
            "execution_mode": "explicit", "execution_fallback_reason": None,
            "review": None, "review_mode": "auto"})
        self.assertEqual(mission["routing_decision"]["selected"]["executor"], "codex")
        self.assertEqual(mission["routing_rationale"]["engine"], "codex")
        self.assertEqual(mission["model"], "gpt-6.1-sol")
        self.assertEqual(mission["routing_decision"]["model"], "gpt-6.1-sol")
        self.assertEqual(mission["routing_rationale"]["model"], "gpt-6.1-sol")
        self.assertNotIn("owner_model", mission["routing_decision"]["evidence"])
        self.assertEqual(view["mission_digest"], mission_digest(mission))
        stored = self.graph.require(view["mission_id"]).payload
        self.assertEqual(mission_digest(stored), view["mission_digest"])
        self.assertNotEqual(view["mission_digest"], mission_digest({**stored, "model": None}))
        with mock.patch.object(self.service, "_run_effects"):
            approved = self.service.approve(mission_id=view["mission_id"],
                                            digest=view["mission_digest"], base_commit=self.head)
        self.assertEqual(approved["state"], "APPROVED")
        self.assertEqual(self.graph.require(view["mission_id"]).payload["model"], "gpt-6.1-sol")
        argv = CodexAdapter(executable=Path("/usr/bin/true")).build_argv(
            worktree=self.repo, model=stored["model"], effort=stored["execution_effort"])
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.1-sol")

    def test_owner_codex_submission_without_model_binds_sol_through_adapter(self):
        spec = _spec(executor="codex")
        self.assertNotIn("model", spec)
        view = self.service.submit_spec(spec=spec, repo_root=str(self.repo))
        self.assert_codex_sol_bound(view, planning="owner_spec")

    def test_owner_codex_revision_without_model_binds_sol_and_keeps_prior(self):
        from tests.factories import ScriptedOracleTransport
        from tests.test_planning_interview import proposal
        prior = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                         execution_engine="codex")
        prior_payload = self.graph.require(prior["mission_id"]).payload
        parsed = proposal()
        parsed["mission"].update(_spec())
        self.assertNotIn("model", parsed["mission"])
        self.service.transports["codex"] = ScriptedOracleTransport([parsed])
        revised = self.service.reply(conversation_id=prior["conversation_id"],
                                     message="Correct the owner spec.")
        self.assertNotEqual(revised["mission_id"], prior["mission_id"])
        self.assert_codex_sol_bound(revised, planning="codex")
        self.assertEqual(self.graph.require(prior["mission_id"]).payload, prior_payload)
        self.assertEqual(mission_digest(prior_payload), prior["mission_digest"])

    def test_owner_model_rejects_invalid_or_implicit_engine_before_writes(self):
        for model, engine, error in (
            (True, "codex", "routing.owner_model_invalid"),
            ("", "codex", "routing.owner_model_invalid"),
            ("gpt-6-astra\n", "codex", "routing.owner_model_invalid"),
            ("gpt-6-astra", None, "routing.owner_model_requires_explicit_codex_or_claude"),
            ("claude-opus-5", "codex", "routing.owner_model_incompatible"),
            *((model, "claude", "routing.claude_coding_model_required:explicit Opus or Fable model ID")
              for model in ("gpt-6-astra", "claude-sonnet-5", "claude-haiku-5",
                            "opus", "claude-opus-latest", "claude-fable-5oops",
                            "anthropic/claude-opus-5", "claude-opus-5/../sonnet")),
        ):
            with self.subTest(model=model, engine=engine):
                before = self.graph_counts()
                with self.assertRaises(OracleError) as caught:
                    self.planner.import_spec(spec=_spec(model=model),
                                              repo_root=str(self.repo),
                                              execution_engine=engine)
                self.assertEqual(caught.exception.code, error)
                self.assertEqual(self.graph_counts(), before)

    def test_model_proposal_cannot_set_owner_execution_model(self):
        view = self.planner.import_spec(spec=_spec(), repo_root=str(self.repo),
                                        execution_engine="codex")
        mission = self.graph.require(view["mission_id"])
        original = self.graph.require(mission.provenance["conversation"])
        conversation = self.graph.put_node("Conversation", {
            **original.payload, "engine": "codex",
            "owner_execution_model": "gpt-6-astra",
        }, {"creator": "oracle"})
        before = self.graph_counts()
        with self.assertRaisesRegex(MissionError, "routing.owner_model_untrusted"):
            self.planner._canonical_mission(conversation, {
                "kind": "proposal", "mission": _spec(model="claude-fable-5"),
            })
        with self.assertRaisesRegex(MissionError, "routing.owner_model_untrusted"):
            self.planner._canonical_mission(original, {
                "kind": "proposal", "mission": _spec(owner_execution_model="claude-fable-5"),
            })
        with self.assertRaisesRegex(OracleError, "routing.owner_model_untrusted"):
            self.planner.import_spec(spec=_spec(owner_execution_model="claude-opus-5"),
                                     repo_root=str(self.repo), execution_engine="claude")
        self.assertEqual(self.graph_counts(), before)

    def test_claude_selection_binds_digest_and_synthetic_unavailability(self):
        from agentos.runner.claude import ClaudeAdapter
        for requested in (None, "claude-opus-5.5", "claude-fable-5.1"):
            with self.subTest(requested=requested):
                view = self.service.submit_spec(
                    spec=_spec(executor="claude", model=requested), repo_root=str(self.repo))
                mission = view["mission"]
                model = requested or "claude-opus-5-5"
                self.assertEqual(mission["model"], model)
                self.assertEqual(mission["routing_decision"]["model"], model)
                self.assertEqual(mission["routing_decision"]["evidence"]["requested_model"], model)
                self.assertEqual(view["mission_digest"], mission_digest(mission))
                with mock.patch.object(self.service, "_run_effects"):
                    approved = self.service.approve(
                        mission_id=view["mission_id"], digest=view["mission_digest"],
                        base_commit=self.head)
                self.assertEqual(approved["state"], "APPROVED")
                cli = Path(self.tmp.name) / "unavailable-claude"
                cli.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$PWD/attempts"\n'
                               'printf \'%s\\n\' \'{"type":"result","is_error":true,'
                               '"subtype":"model_unavailable","result":"Requested model unavailable"}\'\nexit 1\n')
                cli.chmod(0o700)
                adapter = ClaudeAdapter(executable=cli, model="claude-sonnet-5")
                argv = adapter.build_argv(worktree=self.repo, model=mission["model"])
                self.assertEqual(argv[argv.index("--model") + 1], model)
                result = subprocess.run(argv, cwd=self.repo, capture_output=True, text=True,
                                        env={"PATH": "/usr/bin:/bin"})
                self.assertEqual(result.returncode, 1)
                summary = adapter.parse_stream(result.stdout)
                self.assertEqual(summary.errors, ["model_unavailable"])
                self.assertIn("unavailable", summary.final_message)
                attempts = self.repo / "attempts"
                self.assertEqual(attempts.read_text().splitlines().count("--model"), 1)
                self.assertNotIn("claude-sonnet-5", attempts.read_text())
                attempts.unlink()
                self.assertEqual(self.graph.require(view["mission_id"]).payload["model"], model)

    def test_new_approval_rejects_unresolved_or_disallowed_claude_without_writes(self):
        view = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                        execution_engine="claude")
        for model in (None, "claude-sonnet-5", "claude-opus-latest", True, "claude-fable-5"):
            payload = {**view["mission"], "model": model}
            node = self.graph.put_node("Mission", payload, {"creator": "fixture"})
            before = self.graph_counts()
            with mock.patch.object(self.service, "_mission_row", return_value={"state": "SPEC_READY"}):
                with self.assertRaisesRegex(ServiceError, "approve.claude_coding_model_invalid"):
                    self.service.approve(mission_id=node.id, digest=mission_digest(payload),
                                         base_commit=self.head)
            self.assertEqual(self.graph_counts(), before)
            self.assertEqual(self.graph.require(node.id).payload, payload)

    def test_omitted_origin_preserves_synthetic_owner_spec_idea(self):
        before = len(self.graph.nodes_of_type("Idea", limit=100))
        view = self.submit()
        ideas = self.graph.nodes_of_type("Idea", limit=100)
        self.assertEqual(len(ideas), before + 1)
        self.assertEqual(ideas[-1].payload["status"], "owner_spec")
        self.assertNotIn("work_binding", view["mission"])

    def test_origin_binds_canonical_root_and_current_revision(self):
        original = self.service.queue_idea(
            "ship the queued request", str(self.repo), "brian")
        root, revision = self.service.append_idea_revision(
            original["id"], expected_digest=original["digest"],
            payload={**original["payload"], "text": "revised request"})
        idea_count = len(self.graph.nodes_of_type("Idea", limit=100))

        view = self.submit(origin_idea=original["id"])

        self.assertEqual(
            len(self.graph.nodes_of_type("Idea", limit=100)), idea_count)
        self.assertEqual(view["mission"]["work_binding"], {
            "work_id": f"idea-{root.id}",
            "revision_id": revision.id,
            "revision_digest": revision.digest,
        })
        conversation = self.graph.require(view["conversation_id"])
        sources = self.graph.neighbors(
            conversation.id, edge_type="derived_from", direction="out")
        self.assertEqual([node.id for _, node in sources], [revision.id])
        self.assertEqual(self.service.queued_ideas(), [])

    def test_invalid_origins_leave_no_graph_residue(self):
        non_idea = self.graph.put_node(
            "Memory", {"statement": "not an Idea"}, {"creator": "test"})
        retired = self.service.queue_idea(
            "retired request", str(self.repo), "brian")
        self.service.retire_idea(retired["id"], "obsolete")
        # PostgreSQL refuses a missing origin as origin_idea.not_found (the
        # lifecycle read maps a missing anchor to idea.not_found, as SQLite
        # does) and a non-Idea origin as an invalid lifecycle.
        cases = (
            ("missing", ServiceError, "origin_idea.not_found"),
            (non_idea.id, ServiceError, "idea.lifecycle_invalid"),
            (retired["id"], ServiceError, "origin_idea.retired"),
        )
        for reference, error, code in cases:
            with self.subTest(code=code):
                before = self.graph_counts()
                with self.assertRaisesRegex(error, code):
                    self.submit(origin_idea=reference)
                self.assertEqual(self.graph_counts(), before)

    def test_live_claim_rejection_and_failed_import_are_residue_free(self):
        claimed = self.service.queue_idea(
            "claim once", str(self.repo), "brian")
        self.submit(origin_idea=claimed["id"])
        before = self.graph_counts()
        with self.assertRaisesRegex(ServiceError, "origin_idea.already_claimed"):
            self.submit(origin_idea=claimed["id"])
        self.assertEqual(self.graph_counts(), before)

        invalid = self.service.queue_idea(
            "invalid spec rolls back", str(self.repo), "brian")
        before = self.graph_counts()
        with self.assertRaises(OracleError):
            self.submit(origin_idea=invalid["id"], spec={"goal": "x"})
        self.assertEqual(self.graph_counts(), before)
        self.assertEqual(
            self.service.queued_ideas()[0]["idea_id"], invalid["id"])

    def test_malformed_scope_sequences_leave_origin_queued_without_residue(self):
        malformed_values = ("scalar", [1], [""], [" \t"])
        for field in ("included_scope", "excluded_scope", "success_criteria"):
            for value in malformed_values:
                with self.subTest(field=field, value=value):
                    queued = self.service.queue_idea(
                        f"reject malformed {field}", str(self.repo), "brian")
                    before = self.graph_counts()

                    with self.assertRaises(OracleError) as raised:
                        self.submit(
                            origin_idea=queued["id"],
                            spec=_spec(**{field: value}),
                        )

                    self.assertEqual(raised.exception.code,
                                     "oracle.proposal_incomplete")
                    self.assertIn(f"invalid:{field}", raised.exception.detail)
                    self.assertEqual(self.graph_counts(), before)
                    self.assertIn(
                        queued["id"],
                        {item["idea_id"] for item in self.service.queued_ideas()},
                    )

    def test_empty_excluded_scope_is_valid(self):
        view = self.submit(spec=_spec(excluded_scope=[]))

        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(view["mission"]["excluded_scope"], [])

    def test_concurrent_origin_claims_cannot_both_succeed(self):
        queued = self.service.queue_idea(
            "one concurrent owner", str(self.repo), "brian")
        barrier = threading.Barrier(2)
        results, errors = [], []

        def submit_once():
            try:
                barrier.wait(timeout=5)
                results.append(self.submit(origin_idea=queued["id"]))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=submit_once) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ServiceError)
        self.assertEqual(errors[0].code, "origin_idea.already_claimed")
        self.assertEqual(
            len(self.graph.nodes_of_type("Mission", limit=100)), 1)

    def test_merge_memory_retires_and_cites_referenced_idea(self):
        queued = self.service.queue_idea(
            "retire after merge", str(self.repo), "brian")
        view = self.submit(origin_idea=queued["id"])
        for state, trigger in (("APPROVED", "approve"), ("RUNNING", "launch"),
                               ("VERIFYING", "verify_begin"),
                               ("REVIEWING", "review_begin"),
                               ("DRAFT_READY", "delivered")):
            self.transition_event_row(view["mission_id"], state, trigger)

        self.service._observe(
            view["mission_id"], "MERGED", trigger="merge_finalized",
            detail={"sha": "f" * 40})

        _root, head, _ids = self.service.idea_lifecycle(queued["id"])
        memories = [
            node for node in self.graph.nodes_of_type("Memory", limit=100)
            if node.payload.get("kind") == "merge"
        ]
        self.assertEqual(len(memories), 1)
        memory = memories[0]
        self.assertEqual(head.payload["status"], "retired")
        self.assertIn(view["mission_id"], head.payload["retirement_reason"])
        self.assertIn("MERGED", head.payload["retirement_reason"])
        self.assertIn(f"origin_idea_id={queued['id']}", memory.payload["detail"])

    def test_repository_identity_comes_from_observation_not_caller(self):
        spec = _spec()
        spec["repository"] = {
            "root": "/tmp/evil", "base_commit": "f" * 40,
            "slug": "evil/repo",
        }
        view = self.planner.import_spec(
            spec=spec, repo_root=str(self.repo), actor="brian")
        repository = view["mission"]["repository"]
        self.assertEqual(repository["base_commit"], self.head)
        self.assertEqual(Path(repository["root"]).resolve(),
                         self.repo.resolve())
        self.assertNotEqual(repository.get("slug"), "evil/repo")

    def test_incomplete_spec_is_rejected_before_any_mission_exists(self):
        with self.assertRaises(OracleError):
            self.planner.import_spec(
                spec={"goal": ""}, repo_root=str(self.repo), actor="brian")
        with self.assertRaises(OracleError):
            self.planner.import_spec(
                spec={"goal": "x"},  # no paths/limits/verification
                repo_root=str(self.repo), actor="brian")
        missions = list(self.graph.nodes_of_type("Mission", limit=10))
        self.assertEqual(missions, [])

    def test_no_oracle_transport_is_ever_touched(self):
        class Explode:
            def __getattr__(self, name):
                raise AssertionError("transport must not be used")

        planner = Planner(
            self.graph, transports={"codex": Explode()},
            execution_engines={"codex", "claude"})
        view = planner.import_spec(
            spec=_spec(), repo_root=str(self.repo), actor="brian")
        self.assertEqual(view["state"], "SPEC_READY")

    def test_owner_settings_reach_executable_fields_and_routing_record(self):
        from agentos.mission import validate_mission_payload
        for owner_effort in ("low", "high"):
            with self.subTest(execution_effort=owner_effort):
                view = self.planner.import_spec(
                    spec=_spec(
                        execution_effort=owner_effort,
                        execution_host="studio",
                        delivery={"title": "Widget", "integrate_upstream": True},
                    ),
                    repo_root=str(self.repo), execution_engine="codex")
                mission = view["mission"]
                # The owner value replaces the class-policy effort, whatever
                # the policy cell recommended.
                self.assertEqual(mission["execution_effort"], owner_effort)
                decision = mission["routing_decision"]
                self.assertEqual(
                    decision["selected"]["execution_effort"], owner_effort)
                self.assertEqual(
                    decision["reasons"]["execution_effort"], "owner-directive")
                self.assertEqual(mission["execution_host"], "studio")
                self.assertIs(mission["delivery"]["integrate_upstream"], True)
                self.assertEqual(validate_mission_payload(mission), [])
                self.assertEqual(view["mission_digest"], mission_digest(mission))
                changed = dict(mission)
                changed["execution_effort"] = (
                    "high" if owner_effort == "low" else "low")
                self.assertNotEqual(
                    view["mission_digest"], mission_digest(changed))

    def test_omitted_host_and_integration_keep_existing_defaults(self):
        view = self.planner.import_spec(
            spec=_spec(), repo_root=str(self.repo), actor="brian")
        mission = view["mission"]
        # Omission stays omission: no host pin and no upstream permission.
        self.assertNotIn("execution_host", mission)
        self.assertNotIn("integrate_upstream", mission["delivery"])
        self.assertNotIn("owner_execution_effort",
                         self.graph.require(view["conversation_id"]).payload)

    def test_explicit_false_integration_is_distinct_from_omission(self):
        omitted = self.planner.import_spec(
            spec=_spec(), repo_root=str(self.repo), actor="brian")
        explicit_false = self.planner.import_spec(
            spec=_spec(delivery={"title": "Widget", "integrate_upstream": False}),
            repo_root=str(self.repo), actor="brian")
        self.assertNotIn("integrate_upstream",
                         omitted["mission"]["delivery"])
        self.assertIs(
            explicit_false["mission"]["delivery"]["integrate_upstream"], False)
        self.assertNotEqual(omitted["mission_digest"],
                            explicit_false["mission_digest"])

    def test_unsupported_owner_settings_are_typed_errors_before_writes(self):
        cases = (
            ({"execution_effort": "extreme"}, "routing.owner_setting_invalid"),
            ({"execution_effort": 3}, "routing.owner_setting_invalid"),
            ({"execution_host": ""}, "routing.owner_setting_invalid"),
            ({"execution_host": "  "}, "routing.owner_setting_invalid"),
            ({"execution_host": 7}, "routing.owner_setting_invalid"),
            ({"delivery": {"title": "t", "integrate_upstream": None}},
             "routing.owner_setting_invalid"),
            ({"delivery": {"title": "t", "integrate_upstream": "yes"}},
             "routing.owner_setting_invalid"),
            ({"owner_execution_effort": "low"},
             "routing.owner_setting_untrusted"),
            ({"owner_execution_host": "studio"},
             "routing.owner_setting_untrusted"),
            ({"owner_integrate_upstream": True},
             "routing.owner_setting_untrusted"),
        )
        for overrides, code in cases:
            with self.subTest(overrides=overrides):
                before = self.graph_counts()
                with self.assertRaises(OracleError) as caught:
                    self.planner.import_spec(
                        spec=_spec(**overrides), repo_root=str(self.repo))
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.graph_counts(), before)

    def test_trusted_settings_survive_successor_replan_replies(self):
        from tests.factories import ScriptedOracleTransport
        from tests.test_planning_interview import proposal
        parsed = proposal()
        parsed['mission'].update(_spec())
        view = self.planner.import_spec(
            spec=_spec(execution_effort="high", execution_host="studio",
                       delivery={"title": "Widget", "integrate_upstream": False}),
            repo_root=str(self.repo), execution_engine="codex")
        self.assertEqual(view["state"], "SPEC_READY")
        planner = Planner(
            self.graph,
            transports={'codex': ScriptedOracleTransport([parsed])},
            execution_engines={'codex', 'claude'})

        revised = planner.reply(conversation_id=view['conversation_id'],
                                user_message='Replan the same work.')

        self.assertEqual(revised['state'], 'SPEC_READY')
        mission = revised['mission']
        self.assertEqual(mission['execution_effort'], 'high')
        self.assertEqual(mission['routing_decision']['selected']
                         ['execution_effort'], 'high')
        self.assertEqual(mission['routing_decision']['reasons']
                         ['execution_effort'], 'owner-directive')
        self.assertEqual(mission['execution_host'], 'studio')
        self.assertIs(mission['delivery']['integrate_upstream'], False)
        self.assertEqual(revised['mission_digest'], mission_digest(mission))

    def _import_and_replan(self, spec_overrides, oracle_claims):
        """Import an owner spec, then start a reply whose scripted Oracle
        proposal carries the given claims."""
        from tests.factories import ScriptedOracleTransport
        from tests.test_planning_interview import proposal
        parsed = proposal()
        parsed['mission'].update(_spec())
        parsed['mission'].update(oracle_claims)
        view = self.planner.import_spec(
            spec=_spec(**spec_overrides), repo_root=str(self.repo),
            execution_engine="codex")
        planner = Planner(
            self.graph,
            transports={'codex': ScriptedOracleTransport([parsed])},
            execution_engines={'codex', 'claude'})
        return planner, view['conversation_id']

    def test_contradicting_oracle_echo_is_a_typed_field_conflict(self):
        conflicts = (
            ({"execution_effort": "high"}, {"execution_effort": "low"},
             "execution_effort", "low", "high"),
            ({"execution_host": "studio"}, {"execution_host": "buildbot"},
             "execution_host", "buildbot", "studio"),
            ({"delivery": {"title": "Widget", "integrate_upstream": False}},
             {"delivery": {"title": "Widget", "endpoint": "pull_request",
                           "integrate_upstream": True}},
             "delivery.integrate_upstream", True, False),
        )
        for spec_overrides, claim, field, requested, conflicting in conflicts:
            with self.subTest(field=field):
                planner, conversation_id = self._import_and_replan(
                    spec_overrides, claim)
                with self.assertRaises(MissionError) as caught:
                    planner.reply(conversation_id=conversation_id,
                                  user_message='Replan the same work.')
                self.assertEqual(caught.exception.code,
                                 'routing.owner_setting_conflict')
                detail = caught.exception.detail
                self.assertEqual(
                    (detail['field'], detail['requested'],
                     detail['conflicting']),
                    (field, requested, conflicting))
                self.assertTrue(detail['owner_action'])

    def test_oracle_setting_claims_without_provenance_are_rejected(self):
        for field, value in (("execution_effort", "low"),
                             ("execution_host", "studio")):
            with self.subTest(field=field):
                planner, conversation_id = self._import_and_replan(
                    {}, {field: value})
                if field == "execution_effort":
                    result = planner.reply(conversation_id=conversation_id,
                                           user_message='Replan the same work.')
                    self.assertEqual(result['mission']['execution_effort'], value)
                    self.assertNotEqual(result['mission']['routing_decision']['reasons']['execution_effort'],
                                        'owner-directive', "a policy echo creates no owner authority")
                    continue
                with self.assertRaises(MissionError) as caught:
                    planner.reply(conversation_id=conversation_id,
                                  user_message='Replan the same work.')
                self.assertEqual(caught.exception.code,
                                 'routing.owner_setting_untrusted')
                self.assertEqual(caught.exception.detail['field'], field)

    def test_mid_chain_forged_owner_setting_provenance_is_rejected(self):
        view = self.planner.import_spec(
            spec=_spec(), repo_root=str(self.repo), execution_engine="codex")
        mission = self.graph.require(view["mission_id"])
        root_conversation = self.graph.require(
            mission.provenance["conversation"])
        forged = self.graph.put_node("Conversation", {
            **root_conversation.payload, "engine": "codex",
            "owner_execution_effort": "low",
        }, {"creator": "oracle"})
        self.graph.put_edge(forged.id, root_conversation.id, "supersedes")
        with self.assertRaisesRegex(
                MissionError, "routing.owner_setting_untrusted"):
            self.planner._canonical_mission(forged, {
                "kind": "proposal", "mission": _spec(execution_effort="low")})
        for key in ("owner_execution_effort", "owner_execution_host",
                    "owner_integrate_upstream"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(
                        MissionError, "routing.owner_setting_untrusted"):
                    self.planner._canonical_mission(root_conversation, {
                        "kind": "proposal", "mission": _spec(**{key: "low"})})

    def test_execution_host_payload_validation(self):
        from agentos.mission import validate_mission_payload
        view = self.planner.import_spec(
            spec=_spec(execution_host="studio"), repo_root=str(self.repo))
        mission = view["mission"]
        self.assertEqual(validate_mission_payload(mission), [])
        for bad in (None, "", "   ", 7):
            with self.subTest(bad=bad):
                problems = validate_mission_payload(
                    {**mission, "execution_host": bad})
                self.assertIn("invalid:execution_host", problems)

    def test_proposal_claims_match_executable_fields_without_provider_invention(self):
        view = self.planner.import_spec(
            spec=_spec(model="gpt-6-astra"), repo_root=str(self.repo),
            execution_engine="codex")
        mission = view["mission"]
        decision = mission["routing_decision"]
        # Requested (owner spec) and configured (executable selection)
        # agree, and the record is exactly what the digest binds.
        self.assertEqual(decision["model"], "gpt-6-astra")
        self.assertEqual(mission["model"], "gpt-6-astra")
        self.assertEqual(decision["evidence"]["owner_model"], "gpt-6-astra")
        # Configured identity is never dressed up as provider-reported
        # identity: no field claims the provider confirmed anything.
        self.assertNotIn("provider_model", decision["evidence"])
        self.assertNotIn("provider_reported_model", decision["evidence"])
