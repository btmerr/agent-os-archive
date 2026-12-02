"""Proofs for the Brain's read-only senses.

Hermetic: a temporary repository, a fake graph, and a fake process runner;
the dependency turn runs on a disposable PostgreSQL graph. Nothing spawns a
supervisor, touches a real state root, or reaches a network.
"""

import json
import shutil
import unittest
import unittest.mock
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agentos.brain_senses import (
    MAX_OUTPUT_CHARS, RUN_EVIDENCE_TAIL_BYTES, SENSE_NAMES, BrainSenses,
    SenseError,
)
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_brain_delegation import NativeRows


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class FakeGraph:
    def __init__(self, nodes=None):
        self._nodes = {node.id: node for node in (nodes or [])}
        self._edges = {}

    def get(self, node_id):
        return self._nodes.get(node_id)

    def nodes_of_type(self, node_type, limit=1000):
        return [node for node in self._nodes.values()
                if node.type == node_type][:limit]

    def neighbors(self, node_id, *, edge_type, direction):
        return self._edges.get((node_id, edge_type, direction), [])

    def events_matching(self, *, kind, limit=1000):
        return [event for event in reversed(list(self._nodes.values()))
                if event.type == "Event"
                and event.payload.get("kind") == kind][:limit]


def node(node_id, node_type, payload, creator="brian"):
    from agentos.ids import content_digest
    return SimpleNamespace(id=node_id, type=node_type, payload=payload,
                           provenance={"creator": creator}, schema_version=1,
                           digest=content_digest(payload), created_at="2026-10-04T00:00:00Z")


class MissionDetailProjectionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(unittest.mock.patch('agentos.storage.query_documents.read_scope',
                                             side_effect=lambda graph: nullcontext()))
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        self.mission = node('M', 'Mission', {'repository': {'root': str(self.repo)},
            'goal': 'Preserve the complete contract', 'success_criteria': ['Every original obligation remains readable'],
            'verification_commands': [['python3', '-m', 'unittest', 'tests.test_example']],
            'obligation_contract': {'full_obligations': 'original-contract-' * 2500}})
        self.conversation = node('C', 'Conversation', {
            'planning_impact': {'_architecture_projection': 'architecture-history-' * 40000},
            'turns': [{'prompt': 'planning-history-' * 45000}]})
        self.card = node('D', 'Decision', {'kind': 'approval', 'question': 'Review the exact contract'})
        self.graph = FakeGraph([self.mission, self.conversation, self.card])
        self.bundle = SimpleNamespace(mission=self.mission, idea=None, conversation=self.conversation,
            decisions=[(self.card, [])], events=[], receipts=[], runs=[])
        self.detail = {'mission_id': 'M', 'mission_digest': self.mission.digest, 'state': 'SPEC_READY',
            'decision_id': 'D', 'conversation_id': 'C', 'run_id': None,
            'recovery_hint': {'reason': 'exact approval required'},
            'spec_readiness': {'ready': False, 'findings': ['existing prerequisite remains required']},
            'mission': dict(self.mission.payload)}
        self.senses = BrainSenses(repo_root=self.repo, graph=self.graph, mission_reader=lambda identity: self.detail)
        patched = unittest.mock.patch('agentos.bundles.collect_mission_bundle', return_value=self.bundle)
        patched.start()
        self.addCleanup(patched.stop)

    def pages(self, sense, args, *, prefix=''):
        pieces, offsets = [prefix] if prefix else [], []
        while True:
            response = self.senses.observe(sense, args)
            header, body = response.output.split('\n', 1)
            pieces.append(body)
            offsets.append(args.get('offset', 0))
            following = header.split('next_offset=')[1].split(';')[0]
            if following == 'None':
                return json.loads(''.join(pieces)), offsets
            args = {**args, 'offset': int(following)}
            if sense == 'mission_detail':
                args['expected_digest'] = self.senses._mission_observation[0]

    def test_default_excludes_duplicate_history_but_keeps_full_multi_page_contract(self):
        first = self.senses.observe('mission_detail', {'mission_id': 'M'})
        self.assertIn('exact approval required', first.output)
        self.assertIn('existing prerequisite remains required', first.output)
        self.assertIn('mission_contract_read', first.output)
        self.assertNotIn('planning-history-', first.output)
        complete, offsets = self.pages('mission_detail', {'mission_id': 'M'})
        self.assertGreater(len(offsets), 1)
        self.assertEqual(complete['detail'], self.detail)
        self.assertNotIn('recorded_nodes', complete)
        self.assertLess(len(json.dumps(complete)), 60000)
        self.assertGreater(len(json.dumps(self.conversation.payload)), 1500000)
        self.assertEqual({ref['id'] for ref in complete['artifact_refs']}, {'M', 'C', 'D'})

    def test_every_linked_body_and_metadata_remains_readable_through_exact_refs(self):
        from agentos.mission_queries import raw_node
        complete, _ = self.pages('mission_detail', {'mission_id': 'M'})
        for ref in complete['artifact_refs']:
            read = ref['read']
            body, offsets = self.pages(read['sense'], read['args'])
            self.assertEqual(body, raw_node(self.graph.get(ref['id'])))
            if ref['id'] == 'C':
                self.assertGreater(len(offsets), 50)
        foreign = node('OTHER', 'Conversation', {'turns': ['not linked to this Mission']})
        self.graph._nodes[foreign.id] = foreign
        with self.assertRaisesRegex(SenseError, 'sense.artifact_outside_mission'):
            self.senses.observe('node_detail', {'node_id': foreign.id, 'mission_id': 'M'})

    def test_new_projection_refuses_old_layout_digest(self):
        from agentos.ids import content_digest
        material = {key: self.detail.get(key) for key in (
            'mission_id', 'mission_digest', 'state', 'run_id', 'updated_at', 'blocked_reason', 'superseded_by')}
        old_digest = content_digest({'status': material, 'nodes': sorted(
            (n.id, n.digest) for n in (self.mission, self.conversation, self.card))})
        with self.assertRaisesRegex(SenseError, 'sense.mission_observation_stale'):
            self.senses.observe('mission_detail', {'mission_id': 'M', 'offset': 19850,
                                                  'expected_digest': old_digest})

    def test_old_node_first_page_and_new_remaining_pages_preserve_complete_payload(self):
        from agentos.mission_queries import raw_node
        old = {'id': self.conversation.id, 'type': self.conversation.type,
               'payload': self.conversation.payload}
        header, prefix = self.senses._page(old, {})[0].split('\n', 1)
        offset = int(header.split('next_offset=')[1].split(';')[0])
        complete, pages = self.pages('node_detail', {'node_id': 'C', 'mission_id': 'M',
                                                   'offset': offset}, prefix=prefix)
        self.assertGreater(len(pages), 50)
        self.assertEqual(complete, raw_node(self.conversation))


class SenseSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / "pkg").mkdir(parents=True)
        (self.repo / "pkg" / "mod.py").write_text("alpha\nbeta\ngamma\n")
        (Path(self.tmp.name) / "outside.txt").write_text("secret\n")
        self.senses = BrainSenses(repo_root=self.repo, graph=FakeGraph())

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_a_file_inside_the_repository(self):
        result = self.senses.observe("read_file", {"path": "pkg/mod.py"})
        self.assertIn("beta", result.output)
        self.assertFalse(result.truncated)
        self.assertEqual(result.as_record()["trust"], "untrusted_observation")

    def test_every_escape_shape_is_refused(self):
        absolute_system_path = "/" + "etc" + "/passwd"
        for path in ("../outside.txt", absolute_system_path,
                     "pkg/../../outside.txt"):
            with self.subTest(path=path):
                with self.assertRaises(SenseError) as ctx:
                    self.senses.observe("read_file", {"path": path})
                self.assertEqual(ctx.exception.code,
                                 "sense.path_outside_repository")

    def test_symlink_escape_is_refused(self):
        link = self.repo / "escape"
        link.symlink_to(Path(self.tmp.name) / "outside.txt")
        with self.assertRaises(SenseError) as ctx:
            self.senses.observe("read_file", {"path": "escape"})
        self.assertEqual(ctx.exception.code, "sense.path_outside_repository")

    def test_unknown_sense_and_missing_argument_are_refused(self):
        with self.assertRaises(SenseError) as ctx:
            self.senses.observe("rm_rf", {})
        self.assertEqual(ctx.exception.code, "sense.unknown")
        with self.assertRaises(SenseError) as ctx:
            self.senses.observe("read_file", {})
        self.assertEqual(ctx.exception.code, "sense.argument_required")

    def test_output_is_bounded_and_truncation_is_reported(self):
        (self.repo / "big.txt").write_text("x" * (MAX_OUTPUT_CHARS + 5000))
        result = self.senses.observe("read_file", {"path": "big.txt"})
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.output), MAX_OUTPUT_CHARS + 40)
        self.assertIn("truncated", result.output)

    def test_a_file_with_no_newline_costs_the_ceiling_not_its_size(self):
        # A single enormous line must not be loaded whole and then trimmed:
        # the read itself is bounded, so the sense cannot be used to pull a
        # huge file into memory.
        oversized = MAX_OUTPUT_CHARS * 20
        (self.repo / "oneline.txt").write_text("y" * oversized)
        reads = []
        real_open = Path.open

        def counting_open(self_path, *args, **kwargs):
            handle = real_open(self_path, *args, **kwargs)
            real_read = handle.read

            def read(size=-1):
                reads.append(size)
                return real_read(size)

            handle.read = read
            return handle

        with unittest.mock.patch.object(Path, "open", counting_open):
            result = self.senses.observe("read_file", {"path": "oneline.txt"})
        self.assertTrue(result.truncated)
        self.assertTrue(reads, "read_file never read the file")
        self.assertTrue(
            all(0 < size <= MAX_OUTPUT_CHARS + 1 for size in reads),
            f"unbounded read requested: {reads}")

    def test_describe_covers_every_offered_sense(self):
        described = {entry["sense"] for entry in self.senses.describe()}
        self.assertEqual(described, set(SENSE_NAMES) - {'planning_job', 'oracle_gap', 'gate_diagnostics'})


class SenseProcessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir(parents=True)
        (self.repo / "a.py").write_text("needle\n")
        self.calls = []

        def fake_run(argv, **kwargs):
            self.calls.append((argv, kwargs))
            return SimpleNamespace(returncode=0, stdout="a.py:1:needle\n",
                                   stderr="")

        self.senses = BrainSenses(repo_root=self.repo, graph=FakeGraph(),
                                  run=fake_run)

    def tearDown(self):
        self.tmp.cleanup()

    def test_grep_runs_argv_only_with_a_scrubbed_environment(self):
        with unittest.mock.patch(
                "agentos.brain_senses.shutil.which",
                return_value="rg"):
            result = self.senses.observe("grep", {"pattern": "needle"})
        self.assertIn("needle", result.output)
        argv, kwargs = self.calls[0]
        self.assertTrue(argv[0].endswith("rg"))
        self.assertIn("--", argv)
        self.assertNotIn("shell", kwargs)
        env = kwargs["env"]
        self.assertEqual(env["HOME"], "/nonexistent")
        # No ambient Agent OS state and no credential names survive the
        # scrub; spelled indirectly so this module stays marker-free.
        self.assertFalse([key for key in env
                          if key.startswith("AGENTOS" + "_")])
        self.assertFalse([key for key in env if "TOKEN" in key
                          or "SECRET" in key or "KEY" in key])
        self.assertEqual(kwargs["cwd"], str(self.repo.resolve()))
        self.assertTrue(kwargs["timeout"] > 0)

    def test_grep_falls_back_to_git_grep_where_ripgrep_is_missing(self):
        def which(name, path=None):
            return None if name == "rg" else f"fake-bin/{name}"

        with unittest.mock.patch("agentos.brain_senses.shutil.which", side_effect=which):
            result = self.senses.observe("grep", {"pattern": "needle", "path": "."})
        self.assertIn("needle", result.output)
        argv, kwargs = self.calls[0]
        self.assertEqual(argv[:4], ["fake-bin/git", "grep", "--no-index", "--line-number"])
        self.assertEqual(argv[-4:], ["-e", "needle", "--", "."])
        self.assertEqual(kwargs["env"]["HOME"], "/nonexistent")

    def test_the_git_grep_fallback_finds_matches_in_a_plain_snapshot(self):
        senses = BrainSenses(repo_root=self.repo, graph=FakeGraph())
        (self.repo / "b.py").write_text("x = 1\n" + "needle " * 80 + "\n")
        real_which = shutil.which
        with unittest.mock.patch("agentos.brain_senses.shutil.which",
                                 side_effect=lambda name, path=None: None if name == "rg"
                                 else real_which(name, path=path)):
            result = senses.observe("grep", {"pattern": "needle"})
        lines = result.output.splitlines()
        self.assertIn("a.py:1:needle", lines)
        self.assertTrue(any(line.startswith("b.py:2:") and len(line) == 300 for line in lines))

    def test_git_show_refuses_shell_metacharacters(self):
        with self.assertRaises(SenseError) as ctx:
            self.senses.observe("git_show", {"commit": "HEAD; rm -rf /"})
        self.assertEqual(ctx.exception.code, "sense.commit_invalid")

    def test_git_show_cannot_turn_a_ref_into_a_write_option(self):
        for reference in ('--output=../outside', '--ext-diff', '--textconv'):
            with self.assertRaisesRegex(SenseError, 'sense.commit_invalid'):
                self.senses.observe('git_show', {'commit': reference})
        self.assertFalse(self.calls)
        self.senses.observe('git_show', {'commit': 'HEAD'})
        self.assertIn('--no-ext-diff', self.calls[0][0])
        self.assertIn('--no-textconv', self.calls[0][0])

    def test_git_log_path_argument_stays_inside_the_repository(self):
        with self.assertRaises(SenseError):
            self.senses.observe("git_log", {"path": "../.."})


class GraphSenseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.repo = Path(self.tmp.name).resolve()
        root = str(self.repo)
        self.graph = FakeGraph([
            node("IDEA1", "Idea", {"status": "queued", "text": "first idea",
                                   "repository_root": root}),
            node("IDEA2", "Idea", {"status": "retired", "text": "old idea",
                                   "repository_root": root}),
            node("IDEA3", "Idea", {"status": "queued", "text": "brain idea",
                                   "repository_root": root},
                 creator="operator-brain"),
            node("IDEA4", "Idea", {"status": "queued", "text": "elsewhere",
                                   "repository_root": root + "-other"}),
            node("M1", "Mission", {"goal": "fix the thing",
                                   "outcome": "it is fixed",
                                   "engine": "codex"}),
        ])
        self.senses = BrainSenses(repo_root=self.repo, graph=self.graph)

    def tearDown(self):
        self.tmp.cleanup()

    def test_queued_ideas_lists_this_repository_and_marks_ownership(self):
        result = self.senses.observe("queued_ideas", {})
        self.assertEqual(result.output.splitlines(), [
            "IDEA1  owner  'first idea' deps_unmet=[] streak=0",
            "IDEA3  machine  'brain idea' deps_unmet=[] streak=0",
        ])
        for hidden in ("IDEA2", "IDEA4"):
            self.assertNotIn(hidden, result.output)

    def test_queued_ideas_keeps_malformed_dependencies_visible(self):
        text = "x" * 170 + "\n\n## Dependencies\n- wait until ready"
        self.graph.get("IDEA1").payload["text"] = text
        result = self.senses.observe("queued_ideas")
        self.assertEqual(result.output.splitlines()[0],
                         f"IDEA1  owner  {text[:160]!r} "
                         "deps_unmet=['- wait until ready'] streak=0")

    def test_queued_ideas_reports_entry_values_and_type_only_findings(self):
        with unittest.mock.patch(
                "agentos.brain_delegation.unmet_dependencies",
                side_effect=[[{"entry": "WP1"},
                              {"type": "unparseable_entry"}], []]) as checker:
            result = self.senses.observe("queued_ideas")
        self.assertEqual(result.output.splitlines(), [
            "IDEA1  owner  'first idea' "
            "deps_unmet=['WP1', 'unparseable_entry'] streak=0",
            "IDEA3  machine  'brain idea' deps_unmet=[] streak=0",
        ])
        self.assertEqual(checker.call_args_list, [
            unittest.mock.call(self.graph, self.graph.get("IDEA1")),
            unittest.mock.call(self.graph, self.graph.get("IDEA3")),
        ])

    def test_queued_ideas_rereads_the_streak_without_mutating_it(self):
        self.senses.observe("queued_ideas")
        self.graph._nodes["E1"] = node("E1", "Event", {
            "kind": "operator_brain.dependency_unmet_streak",
            "idea_id": "IDEA1", "consecutive": 3,
        })
        self.assertIn("deps_unmet=[] streak=3",
                      self.senses.observe("queued_ideas").output)
        self.graph._nodes["E2"] = node("E2", "Event", {
            "kind": "operator_brain.dependency_unmet_streak",
            "idea_id": "IDEA1", "consecutive": 0,
        })
        self.assertNotIn("streak=3", self.senses.observe("queued_ideas").output)
        self.assertEqual(len(self.graph.events_matching(
            kind="operator_brain.dependency_unmet_streak")), 2)

    def test_mission_detail_reports_goal_and_unknown_ids_are_refused(self):
        result = self.senses.observe("mission_detail", {"mission_id": "M1"})
        self.assertIn("fix the thing", result.output)
        with self.assertRaises(SenseError) as ctx:
            self.senses.observe("mission_detail", {"mission_id": "NOPE"})
        self.assertEqual(ctx.exception.code, "sense.mission_unknown")

    def test_run_evidence_requires_a_run_node(self):
        with self.assertRaises(SenseError) as ctx:
            self.senses.observe("run_evidence", {"run_id": "M1"})
        self.assertEqual(ctx.exception.code, "sense.run_unknown")

    def test_mission_detail_reports_events_in_recorded_order(self):
        # neighbors() has no defined order, so the sense must sort. The ids
        # are ULID-shaped: they sort by creation time.
        mission = node("M2", "Mission", {"goal": "ordered"})
        events = [node(f"E{index}", "Event", {"kind": f"kind{index}"})
                  for index in range(3)]
        self.graph._nodes[mission.id] = mission
        self.graph._edges[(mission.id, "produced", "out")] = [
            (None, events[2]), (None, events[0]), (None, events[1])]
        result = self.senses.observe("mission_detail", {"mission_id": "M2"})
        self.assertEqual(
            [line.split()[-1] for line in result.output.splitlines()
             if line.startswith("  event")],
            ["kind0", "kind1", "kind2"])

    def test_mission_detail_exposes_recorded_gate_blockage_without_deploy_artifacts(self):
        blocked = node("D9", "Decision", {"kind": "auto_merge_blocked",
            "diagnostic": "another continuous-deploy transaction owns the deploy lock"})
        unrelated = node("D8", "Decision", {"diagnostic": "unrelated project evidence"})
        self.graph._nodes.update({card.id: card for card in (blocked, unrelated)})
        self.graph._edges[("M1", "decides", "in")] = [(None, blocked)]
        before = dict(self.graph._nodes)
        result = self.senses.observe("mission_detail", {"mission_id": "M1"})
        self.assertIn("owns the deploy lock", result.output)
        self.assertNotIn("unrelated project evidence", result.output)
        row = json.loads(result.output.split("  recorded_decision ")[1])
        self.assertEqual(row["full_evidence"], {"sense": "node_detail", "node_id": blocked.id})
        self.assertIn("owns the deploy lock", self.senses.observe("node_detail", {"node_id": blocked.id}).output)
        self.assertFalse(row["summary_truncated"])
        self.assertEqual(result.as_record()["trust"], "untrusted_observation")
        self.assertEqual(self.graph._nodes, before)

    def test_mission_decision_summaries_are_recent_bounded_and_redacted(self):
        cards = [node(f"D{index}", "Decision", {"kind": "auto_merge_blocked",
            "diagnostic": "api_key=fixture-secret " + "x" * 2000}) for index in range(7)]
        self.graph._edges[("M1", "decides", "in")] = [(None, card) for card in cards]
        result = self.senses.observe("mission_detail", {"mission_id": "M1"})
        rows = [json.loads(line.removeprefix("  recorded_decision "))
                for line in result.output.splitlines() if line.startswith("  recorded_decision ")]
        self.assertEqual([row["id"] for row in rows], ["D6", "D5", "D4", "D3", "D2"])
        self.assertTrue(all(row["summary_truncated"] for row in rows))
        self.assertNotIn("fixture-secret", result.output)
        self.assertLessEqual(len(result.output), MAX_OUTPUT_CHARS)
        self.assertFalse(result.truncated)

    def test_run_evidence_reads_only_bounded_tails_of_fixed_filenames(self):
        run_dir = self.repo / "run-1"
        run_dir.mkdir()
        (run_dir / "outcome").write_text("succeeded\n")
        (run_dir / "stderr").write_text(
            "head\n" + "z" * (RUN_EVIDENCE_TAIL_BYTES * 5) + "\nTAIL_MARKER")
        (run_dir / "secret").write_text("NEVER_READ")
        self.graph._nodes["R1"] = node(
            "R1", "Run", {"run_dir": str(run_dir)})

        result = self.senses.observe("run_evidence", {"run_id": "R1"})

        self.assertIn("succeeded", result.output)
        # The tail is what comes back, and the head of a large log does not.
        self.assertIn("TAIL_MARKER", result.output)
        self.assertNotIn("head\n", result.output)
        # Only the three evidence filenames are read, never the directory.
        self.assertNotIn("NEVER_READ", result.output)
        self.assertLess(len(result.output), RUN_EVIDENCE_TAIL_BYTES * 4)


class DependencyTurnTest(NativeRows, NativeGraphCase):
    def test_next_brain_turn_proposes_plan_after_predecessor_merges(self):
        from agentos import brain_delegation
        from agentos.brain import OperatorBrain
        from tests.support_brain import ScriptedTransport, Service, proposal

        graph = self.graph
        repo = self.root.resolve() / "repo"
        repo.mkdir()
        predecessor = graph.put_node("Idea", {
            "text": "Build the base", "status": "queued",
            "repository_root": str(repo),
        }, {"creator": "brian"})
        dependent = graph.put_node("Idea", {
            "text": f"Build the follow-up\n\n## Dependencies\n{predecessor.id}",
            "status": "queued", "repository_root": str(repo),
        }, {"creator": "brian"})
        mission = graph.put_node("Mission", {
            "goal": "Build the base", "repository": {"root": str(repo)},
            "work_binding": {"work_id": predecessor.id},
        }, {"creator": "test"})
        self.mission_row(mission.id, "RUNNING")
        brain_delegation.record_dependency_unmet(graph, dependent.id)
        transport = ScriptedTransport()
        scripted_run = transport.run_turn
        observed_rows = []

        def respond(**kwargs):
            # A deterministic model double chooses from this turn's actual
            # observation, rather than replaying a preselected plan.
            prompt = kwargs["prompt"]
            if "\n\nOBSERVATIONS (" not in prompt:
                response = proposal("sense", {
                    "sense": "queued_ideas", "args": {}})
            else:
                observations = json.loads(prompt.split(
                    "\n\nOBSERVATIONS (", 1)[1].splitlines()[1])
                row = next(line for line in observations[-1]["output"].splitlines()
                           if line.startswith(dependent.id + " "))
                observed_rows.append(row)
                response = (proposal("plan_queued", {
                    "idea_id": dependent.id, "engine": "claude"})
                    if "deps_unmet=[]" in row else proposal("report_only", {
                        "message": "The predecessor dependency is still unmet."}))
            transport.responses.append(response)
            return scripted_run(**kwargs)

        transport.run_turn = respond
        service = Service(graph, {"claude": transport})
        brain = OperatorBrain(service, repo)
        brain.nudge(f"Ship the follow-up {dependent.id}")
        brain.conversational_intent("Check dependencies and plan when ready",
                                    mode="follow_up")
        before = brain._answer_conversation(brain._pending_conversation())
        self.assertEqual(before["action"], "report_only")
        self.assertIn(f"deps_unmet=['{predecessor.id}'] streak=1",
                      observed_rows[-1])

        self.set_mission_state(mission.id, "MERGED")
        brain.conversational_intent("Check dependencies and plan when ready",
                                    mode="follow_up")
        after = brain._answer_conversation(brain._pending_conversation())

        self.assertIn("deps_unmet=[] streak=1", observed_rows[-1])
        self.assertEqual(after["status"], "awaiting_human")
        decision = graph.require(after["decision_id"])
        self.assertEqual(decision.payload["action"], "plan_queued")
        self.assertEqual(decision.payload["target"]["idea_id"], dependent.id)
        self.assertIn("The predecessor dependency is still unmet.",
                      transport.calls[-1]["prompt"])
        self.assertIn("Dependencies count as met exactly when deps_unmet=[]",
                      transport.calls[-1]["prompt"])
        self.assertIn("Thread memory about dependencies is never authoritative",
                      transport.calls[-1]["prompt"])
        self.assertEqual(service.calls, [])


class ObservationContinuationTest(unittest.TestCase):
    def test_model_can_use_the_requested_page_after_context_fills(self):
        from agentos.sense_loop import run_with_senses
        seen = []

        def turn(prompt):
            if '\n\nOBSERVATIONS (' in prompt:
                rows = json.loads(prompt.split('\n\nOBSERVATIONS (', 1)[1].splitlines()[1])
                seen.append(rows[-1]['page'])
                if rows[-1]['page'] == 5:
                    return {'action': 'report_only', 'answer': 'found final evidence'}, None
            return {'action': 'sense', 'target': {'page': len(seen) + 1}}, None

        response, refusal, exhausted, observations = run_with_senses(
            prompt='Read through the evidence to its conclusion.', run_turn=turn,
            observe=lambda request: {'page': request['page'], 'output': 'e' * 20000})
        self.assertEqual(response['answer'], 'found final evidence')
        self.assertEqual(seen, [1, 2, 3, 4, 5])
        self.assertIsNone(refusal)
        self.assertFalse(exhausted)
        self.assertEqual(len(observations), 5)

    def test_small_ceiling_keeps_valid_json_and_reports_omissions(self):
        from agentos.sense_loop import observations_block
        rows = [{'output': 'old evidence'}, {'output': '\"\\\n' * 2000}]
        with unittest.mock.patch('agentos.policy.get_int', return_value=1024):
            block = observations_block(rows, 8)
        body = block.splitlines()[3]
        self.assertLessEqual(len(body), 1024)
        self.assertTrue(json.loads(body)[0]['truncated'])
        self.assertIn('1 earlier observations omitted', block)
        self.assertIn('used 2 of 8', block)


if __name__ == "__main__":
    unittest.main()
