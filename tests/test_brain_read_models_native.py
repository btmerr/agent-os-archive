"""Brain read-model proof on a disposable PostgreSQL 18 cluster."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agentos import brain_autopilot, brain_delegation
from agentos.brain import BRAIN_EPOCH, OperatorBrain
from agentos.storage import projections
from agentos.storage.read_batch import batch
from tests.native_case import NativeCase
from tests.test_statement_counts_native import counted


class BrainReadModelsNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.service = SimpleNamespace(graph=self.graph, transports={'claude': object()})
        self.brain = OperatorBrain(self.service, self.root)
        self.goal = self.graph.put_node('Memory', {'statement': 'Work on this repository'}, {'creator': 'operator-brain'})

    def idea(self, *, creator='brian', root=None, status='queued'):
        return self.graph.put_node('Idea', {'text': 'Useful work', 'status': status,
            'repository_root': str(root or self.root)}, {'creator': creator})

    def target(self, idea, **overrides):
        creator = overrides.pop('creator', 'operator-brain')
        return self.graph.put_node('Event', {'kind': 'operator_brain.goal_target_added',
            'goal_id': self.goal.id, 'target_id': idea.id, 'target_type': idea.type,
            'repo_root': str(self.root), 'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator',
            'reason': 'test', **overrides}, {'creator': creator})

    def heads(self, *, history=False):
        decision = SimpleNamespace(id='grant')
        answer = SimpleNamespace(provenance={'creator': 'brian'})
        with mock.patch.object(self.brain, '_active_intent_node', return_value=self.goal), \
             mock.patch.object(brain_autopilot, '_grant_status', return_value=(decision, 'authorized')), \
             mock.patch.object(brain_delegation, '_owner_answer', return_value=answer):
            if history:
                with mock.patch.object(projections, 'idea_families', return_value=None), \
                        mock.patch.object(projections, 'idea_live_families', return_value=None):
                    return brain_autopilot.owner_idea_heads(self.brain)
            return brain_autopilot.owner_idea_heads(self.brain)

    def targets(self, *, history=False):
        with mock.patch.object(brain_delegation, 'goal_cohort_targets', return_value=[]), \
             mock.patch.object(brain_autopilot, 'pinned_scope', return_value=False):
            if history:
                with mock.patch.object(projections, 'goal_target_events',
                        side_effect=lambda graph, goal: graph.iter_events_matching(kind='operator_brain.goal_target_added')):
                    return self.brain._goal_target_nodes(self.goal)
            return self.brain._goal_target_nodes(self.goal)

    def test_forks_match_history_and_keep_owner_rewrite_rejection(self):
        root = self.idea()
        left, right = self.idea(creator='agentos'), self.idea(creator='brian@github')
        for head in (left, right):
            self.graph.put_edge(head.id, root.id, 'supersedes')
        self.assertEqual({n.id for n in self.heads()}, {left.id, right.id})
        self.assertEqual(self.heads(), self.heads(history=True))
        with mock.patch.object(projections, 'idea_families', return_value=None):
            expected = self.brain._idea_family_ids(left)
        self.assertEqual(self.brain._idea_family_ids(left), expected)
        rewritten = self.idea(creator='mallory')
        self.graph.put_edge(rewritten.id, left.id, 'supersedes')
        self.assertEqual(self.heads(), [])
        self.assertEqual(self.heads(), self.heads(history=True))

    def test_live_families_skip_retired_history_and_still_see_a_new_idea(self):
        live = self.idea()
        retired = [self.idea(status='retired') for _ in range(30)]
        self.assertEqual([n.id for n in self.heads()], [live.id])
        self.assertEqual(self.heads(), self.heads(history=True))
        with batch(self.graph):
            families = projections.idea_live_families(self.graph)
        self.assertIn(live.id, families.nodes)
        self.assertFalse({n.id for n in retired} & set(families.nodes), "retired families are not read")
        newer = self.idea()
        self.assertEqual({n.id for n in self.heads()}, {live.id, newer.id})
        self.assertEqual(self.heads(), self.heads(history=True))

    def test_a_forked_family_is_live_while_any_head_is_live(self):
        root = self.idea()
        retired_head, live_head = self.idea(status='retired'), self.idea()
        for head in (retired_head, live_head):
            self.graph.put_edge(head.id, root.id, 'supersedes')
        gone_root, gone_a, gone_b = self.idea(), self.idea(status='retired'), self.idea(status='cancelled')
        for head in (gone_a, gone_b):
            self.graph.put_edge(head.id, gone_root.id, 'supersedes')
        with batch(self.graph):
            families = projections.idea_live_families(self.graph)
        self.assertIn(live_head.id, families.nodes)
        self.assertIn(retired_head.id, families.nodes, "a live fork keeps its whole family")
        self.assertFalse({gone_root.id, gone_a.id, gone_b.id} & set(families.nodes))
        self.assertEqual(self.heads(), self.heads(history=True))

    def test_target_authority_filters_match_history_even_after_untrusted_duplicate(self):
        valid = self.idea()
        self.target(valid)
        self.target(valid, creator='mallory')
        for changed in ({'creator': 'mallory'}, {'brain_epoch': BRAIN_EPOCH - 1},
                        {'repo_root': '/another-repository'}, {'agent_role': 'assistant'}, {'goal_id': 'other-goal'}):
            self.target(self.idea(), **changed)
        self.assertEqual([n.id for n in self.targets()], [valid.id])
        self.assertEqual(self.targets(), self.targets(history=True))
        with mock.patch.object(self.brain, '_event') as event:
            self.brain._record_goal_target(self.goal.id, valid.id, reason='duplicate')
        event.assert_not_called()

    def test_missing_idea_row_and_startup_drift_fall_back_and_record_mismatch(self):
        idea = self.idea()
        self.target(idea)
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.idea_heads SET body=jsonb_set(body,'{heads}','[]'::jsonb) "
                               "WHERE workspace_id=%s", (self.scope.workspace,))
        with self.assertLogs('agentos.storage.projections', level='WARNING'):
            projections.check_brain_startup(self.admin, limit=100)
        with self.assertLogs('agentos.storage.projections', level='WARNING'):
            self.assertEqual([n.id for n in self.heads()], [idea.id])
        with self.admin.transaction():
            self.admin.execute('DELETE FROM agentos.projection_generations WHERE workspace_id=%s AND id=%s',
                               (self.scope.workspace, projections.LIVE))
            self.admin.execute('DELETE FROM agentos.idea_heads WHERE workspace_id=%s', (self.scope.workspace,))
        with self.assertLogs('agentos.storage.projections', level='WARNING'):
            self.assertEqual([n.id for n in self.heads()], [idea.id])

    def test_startup_drift_preserves_other_project_reads_and_accumulates_without_duplicates(self):
        from agentos.storage.project_graph import ProjectGraph
        idea = self.idea()
        self.target(idea)
        other = ProjectGraph(self.database, self.scope, self.private)
        other_idea = other.put_node('Idea', {'text': 'Other project', 'status': 'queued'}, {'creator': 'brian'})
        other.put_node('Event', {'kind': 'operator_brain.goal_target_added',
            'goal_id': self.goal.id, 'target_id': other_idea.id}, {'creator': 'operator-brain'})
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.idea_heads SET body=jsonb_set(body,'{heads}','[]'::jsonb) "
                "WHERE workspace_id=%s AND project_id=%s", (self.scope.workspace, self.project))
        for _ in range(2):
            with self.assertLogs('agentos.storage.projections', level='WARNING'):
                projections.check_brain_startup(self.admin, limit=100)
        error = self.admin.execute('SELECT error FROM agentos.projection_generations WHERE workspace_id=%s AND id=%s',
                                  (self.scope.workspace, projections.LIVE)).fetchone()[0]
        self.assertEqual(error, 'brain_projection_mismatch:' + str(self.project))
        with self.assertLogs('agentos.storage.projections', level='WARNING'):
            self.assertIsNone(projections.idea_families(self.graph))
        self.assertIsNotNone(projections.idea_families(other))  # Verifies the other project first.
        with mock.patch.object(projections, 'compare_brain', side_effect=AssertionError('history rebuild')):
            self.assertEqual(set(projections.idea_families(other).nodes), {other_idea.id})
            self.assertEqual([n.payload['target_id'] for n in projections.goal_target_events(other, self.goal.id)],
                             [other_idea.id])
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.idea_heads SET body=jsonb_set(body,'{heads}','[]'::jsonb) "
                "WHERE workspace_id=%s AND project_id=%s", (self.scope.workspace, self.private))
        with self.assertLogs('agentos.storage.projections', level='WARNING'):
            projections.check_brain_startup(self.admin, limit=100)
        error = self.admin.execute('SELECT error FROM agentos.projection_generations WHERE workspace_id=%s AND id=%s',
                                  (self.scope.workspace, projections.LIVE)).fetchone()[0]
        self.assertEqual(set(error.split(':')[1:]), {str(self.project), str(self.private)})
        with self.assertLogs('agentos.storage.projections', level='WARNING'):
            self.assertIsNone(projections.idea_families(other))

    def test_reads_compare_with_history_once_per_process_only(self):
        idea = self.idea()
        self.target(idea)
        with mock.patch.object(projections, 'compare_brain', wraps=projections.compare_brain) as compare:
            self.assertEqual([n.id for n in self.heads()], [idea.id])
        self.assertEqual(compare.call_count, 2)
        with mock.patch.object(projections, 'compare_brain', side_effect=AssertionError('history rebuild')):
            self.assertEqual([n.id for n in self.heads()], [idea.id])
            self.assertEqual([n.id for n in self.targets()], [idea.id])

    def test_target_event_order_matches_history_and_keeps_newest_sixty(self):
        for _ in range(65):
            self.target(self.idea())
        expected = list(self.graph.iter_events_matching(kind='operator_brain.goal_target_added'))
        self.assertEqual(list(projections.goal_target_events(self.graph, self.goal.id)), expected)
        with mock.patch.object(brain_delegation, 'goal_cohort_targets', return_value=[]), \
             mock.patch.object(brain_autopilot, 'pinned_scope', return_value=False), \
             mock.patch.object(brain_autopilot, 'assignment_cap', return_value=60):
            self.assertEqual([n['id'] for n in self.brain._assignment_targets(self.goal)],
                             [e.payload['target_id'] for e in expected[:60]])

    def window(self, cap, *, repo_scoped=True):
        with mock.patch.object(brain_delegation, 'goal_cohort_targets', return_value=[]), \
             mock.patch.object(brain_autopilot, 'pinned_scope', return_value=False), \
             mock.patch.object(brain_autopilot, 'is_repo_scoped', return_value=repo_scoped), \
             mock.patch.object(brain_autopilot, 'assignment_cap', return_value=cap):
            return [n['id'] for n in self.brain._assignment_targets(self.goal)]

    def test_autopilot_window_puts_plannable_ideas_before_stuck_ones(self):
        # 2026-11-09: all 60 places held project headers, Ideas in planning and
        # Ideas waiting on a first step outside the window; nothing planned.
        prerequisite = self.idea()
        waiting = self.graph.put_node('Idea', {
            'text': f'Useful work\n\n## Dependencies\n{prerequisite.id}', 'status': 'queued',
            'repository_root': str(self.root)}, {'creator': 'brian'})
        planning, project = self.idea(status='planning'), self.idea(status='project')
        for idea in (prerequisite, waiting, planning, project):
            self.target(idea)  # targets read newest first: project, planning, waiting, prerequisite
        self.assertEqual(self.window(3, repo_scoped=False), [project.id, planning.id, waiting.id])

        self.assertEqual(self.window(3), [prerequisite.id, waiting.id, planning.id])
        self.assertEqual(self.window(1), [prerequisite.id])

    def test_seed_rebuild_joins_two_components_without_touching_other_families(self):
        roots = [self.idea() for _ in range(50)]
        head = self.idea(creator='agentos')
        self.graph.put_edge(head.id, roots[0].id, 'supersedes')
        self.graph.put_edge(head.id, roots[1].id, 'supersedes')
        self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project, table='idea_heads'))
        rows = self.admin.execute('SELECT body FROM agentos.brain_expected_ideas(%s,%s,NULL,%s)',
                                 (self.scope.workspace, self.project, roots[0].id)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual({n['id'] for n in rows[0][0]['members']}, {roots[0].id, roots[1].id, head.id})

    def test_full_replay_matches_each_seeded_family_and_keeps_a_cycle(self):
        chain = [self.idea()]
        for _ in range(30):
            newer = self.idea(creator='agentos')
            self.graph.put_edge(newer.id, chain[-1].id, 'supersedes')
            chain.append(newer)
        older, newer = self.idea(), self.idea()
        self.graph.put_edge(newer.id, older.id, 'supersedes')
        # No writer creates a cycle; the full replay must still keep the family.
        self.graph.put_edge(older.id, newer.id, 'supersedes')
        single = self.idea()
        replay = 'SELECT * FROM agentos.brain_expected_ideas(%s,%s,NULL,%s)'
        full = {row[0]: row for row in self.admin.execute(
            replay, (self.scope.workspace, self.project, None)).fetchall()}
        self.assertEqual(len(full), 3)
        for seed in (chain[7].id, newer.id, single.id):
            seeded = self.admin.execute(replay, (self.scope.workspace, self.project, seed)).fetchall()
            self.assertEqual(len(seeded), 1)
            self.assertEqual(full[seeded[0][0]], seeded[0])
        self.assertEqual(len(full[chain[0].id][6]['members']), 31)
        self.assertEqual(full[chain[0].id][1], chain[-1].id)
        self.assertEqual({member['id'] for member in full[min(older.id, newer.id)][6]['members']},
                         {older.id, newer.id})
        self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project, table='idea_heads'))

    def test_replay_skips_non_idea_and_noise_payloads_without_node_queries(self):
        with counted() as count:
            for node_type, kind in (('Memory', None), ('Event', 'noise')):
                projections.replay_brain(self.admin, self.scope.workspace, self.project, projections.LIVE,
                    'graph.node_created', {'type': node_type, 'event_kind': kind}, 0)
        self.assertEqual(count.statements, [])

    def test_rebuild_catchup_and_activation_match_live_rows(self):
        root, head = self.idea(), self.idea(creator='agentos')
        self.graph.put_edge(head.id, root.id, 'supersedes')
        self.target(head)
        generation = projections.start(self.admin, self.scope.workspace)
        while projections.catch_up(self.admin, self.scope.workspace, generation, batch_size=2)['applied']:
            pass
        for table in ('idea_heads', 'goal_targets'):
            self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project,
                                                     generation, table=table))
        projections.activate(self.admin, self.scope.workspace, generation)
        # New writes maintain the live rows and the active generation together.
        self.idea()
        self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project,
                                                 generation, table='idea_heads'))
        self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project, table='idea_heads'))

    def test_migration_backfills_existing_history_once(self):
        from agentos.storage import schema
        idea = self.idea()
        self.target(idea)
        with self.admin.transaction():
            for table in ('idea_heads', 'goal_targets'):
                self.admin.execute('DROP TABLE agentos.' + table)
            for signature in ('brain_expected_ideas(uuid,uuid,bigint,text)',
                              'brain_expected_targets(uuid,uuid,bigint,text,text)',
                              'brain_source_nodes(uuid,uuid,bigint)', 'brain_source_edges(uuid,uuid,bigint)'):
                self.admin.execute('DROP FUNCTION agentos.' + signature)
            self.admin.execute('DELETE FROM agentos.schema_versions WHERE version>=30')
            schema.install(self.admin, runtime_role='aos_runtime')
            for table in ('idea_heads', 'goal_targets'):
                self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project, table=table))
            before = self.admin.execute('SELECT * FROM agentos.idea_heads WHERE workspace_id=%s',
                                        (self.scope.workspace,)).fetchall()
            schema.install(self.admin, runtime_role='aos_runtime')
            self.assertEqual(before, self.admin.execute('SELECT * FROM agentos.idea_heads WHERE workspace_id=%s',
                                                       (self.scope.workspace,)).fetchall())

    def test_cached_model_is_reused_and_invalidated_by_a_write(self):
        idea = self.idea()
        with batch(self.graph):
            first = projections.idea_families(self.graph)
            self.assertIs(projections.idea_families(self.graph), first)
            added = self.idea()
            refreshed = projections.idea_families(self.graph)
            self.assertIsNot(refreshed, first)
            self.assertEqual(set(refreshed.nodes), {idea.id, added.id})

    def test_graph_and_model_rows_roll_back_together(self):
        with self.assertRaisesRegex(RuntimeError, 'rollback fixture'):
            with self.graph.transaction() as graph:
                idea = graph.put_node('Idea', {'repository_root': str(self.root)}, {'creator': 'brian'})
                raise RuntimeError('rollback fixture')
        self.assertIsNone(self.graph.get(idea.id))
        self.assertEqual(projections.idea_families(self.graph).nodes, {})

    def test_activation_rejects_corruption_and_source_movement(self):
        from agentos.storage.database import StorageError
        self.idea()
        generation = projections.start(self.admin, self.scope.workspace)
        while projections.catch_up(self.admin, self.scope.workspace, generation)['applied']:
            pass
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.idea_heads SET status='corrupt' WHERE workspace_id=%s AND generation_id=%s",
                               (self.scope.workspace, generation))
        with self.assertRaisesRegex(StorageError, 'storage.projection_comparison_failed'):
            projections.activate(self.admin, self.scope.workspace, generation)
        with self.admin.transaction():
            projections.rebuild_brain(self.admin, self.scope.workspace, generation)
        self.idea()
        with self.assertRaisesRegex(StorageError, 'storage.projection_comparison_failed'):
            projections.activate(self.admin, self.scope.workspace, generation)

    def test_reader_cannot_write_models_or_see_another_project(self):
        self.idea()
        reader = self.reader_graph()
        self.assertIsNotNone(projections.idea_families(reader))
        with reader.database.transaction(reader.scope) as conn:
            deleted = conn.execute('DELETE FROM agentos.idea_heads WHERE workspace_id=%s', (reader.scope.workspace,))
            self.assertEqual(deleted.rowcount, 0)
        self.assertIsNotNone(projections.idea_families(self.graph))
        with self.assertRaises(Exception):
            projections.idea_families(self.reader_graph(self.private))

    def use_board_service(self):
        from agentos.service import MissionService
        from agentos.storage.service import PostgresServicePersistence
        host = self.identities.host(self.scope.workspace, 'disposable board host')
        service = MissionService(self.graph, state_root=self.root / 'state',
            engines={}, oracle_transports={}, persistence=PostgresServicePersistence(
                self.graph, host=host, notification_channels=[]))
        self.addCleanup(service.notifier.close)
        self.brain.service = service

    def test_full_sense_uses_one_model_read_and_does_not_grow_when_families_double(self):
        self.use_board_service()
        ideas = [self.idea() for _ in range(50)]
        for idea in ideas[:20]:
            self.target(idea)
        # Engine canaries are cached for a few seconds; their reads must not decide this count.
        with mock.patch.object(self.brain, '_active_intent_node', return_value=self.goal), \
             mock.patch.object(self.brain, '_engine_health_summary', return_value={}):
            self.brain.sense()
            with counted() as fifty:
                state, _ = self.brain.sense()
            self.assertEqual(len(state['assignment_targets']), 20)
            for _ in range(50):
                self.idea()
            with counted() as hundred:
                doubled, _ = self.brain.sense()
        self.assertEqual(len(doubled['assignment_targets']), 20)
        self.assertEqual(len(fifty.statements), len(hundred.statements))
        for count in (fifty, hundred):
            self.assertEqual(count.matching('SELECT body FROM agentos.idea_heads'), 1)
            self.assertEqual(count.matching('SELECT body FROM agentos.goal_targets'), 1)
            self.assertFalse(any('brain_expected_' in query for query in count.statements))

    def test_scope_read_statement_count_is_constant_for_fifty_families_and_twenty_targets(self):
        def sense():
            with batch(self.graph):
                heads, targets = self.heads(), self.targets()
                for node in heads + targets:
                    self.brain._idea_family_ids(node)
            return heads, targets
        self.target(self.idea())
        sense()  # The first read in this process also runs the startup comparison.
        with counted() as few:
            sense()
        ideas = [self.idea() for _ in range(49)]
        for idea in ideas[:19]:
            self.target(idea)
        with counted() as many:
            heads, targets = sense()
        self.assertEqual((len(heads), len(targets)), (50, 20))
        self.assertEqual(many.scans, 0)
        self.assertEqual(len(many.statements), len(few.statements))
        self.assertLessEqual(len(many.statements), 26)

    def family(self, graph, number):
        parent = graph.put_node('Idea', {'text': 'Family ' + str(number), 'status': 'queued',
            'repository_root': str(self.root)}, {'creator': 'brian'})
        head = graph.put_node('Idea', dict(parent.payload), {'creator': 'agentos'})
        graph.put_edge(head.id, parent.id, 'supersedes')
        return head

    def test_two_hundred_families_in_one_transaction_cost_constant_statements_per_family(self):
        counts, rebuilds = [], []
        with self.graph.transaction() as graph:
            for number in range(200):
                with counted() as count:
                    self.family(graph, number)
                counts.append(len(count.statements))
                rebuilds.append(count.matching('brain_expected_ideas'))
        self.assertEqual(set(counts), {counts[0]})
        self.assertLessEqual(counts[0], 32)
        self.assertEqual(set(rebuilds), {3})
        self.assertEqual(len(projections.idea_families(self.graph).heads), 200)
        self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project, table='idea_heads'))

    def test_seeded_rebuild_reads_the_same_pages_when_the_project_grows(self):
        def pages():
            with self.graph.transaction() as graph:
                head = self.family(graph, 0)
            with self.admin.transaction():
                for table in ('graph_nodes', 'graph_edges', 'journal', 'idea_heads'):
                    self.admin.execute('ANALYZE agentos.' + table)
            with self.graph.transaction() as graph:
                row = graph.conn.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT * FROM '
                    'agentos.brain_expected_ideas(%s,%s,NULL,%s)', (self.scope.workspace, self.project, head.id)).fetchone()
            plan = (row['QUERY PLAN'] if isinstance(row, dict) else row[0])[0]['Plan']
            return plan['Shared Hit Blocks'] + plan['Shared Read Blocks']
        small = pages()
        with self.graph.transaction() as graph:
            for number in range(300):
                self.family(graph, number)
            for number in range(1500):
                graph.put_node('Event', {'kind': 'test.noise', 'number': number}, {'creator': 'fixture'})
        large = pages()
        # Index depth may add a page per lookup; a project scan adds hundreds.
        self.assertLessEqual(large, small * 1.3)

    def test_deleted_target_row_falls_back_to_the_full_history_answer(self):
        kept, lost = self.idea(), self.idea()
        self.target(kept)
        self.target(lost)
        self.assertEqual({n.id for n in self.targets()}, {kept.id, lost.id})
        with self.admin.transaction():
            self.admin.execute('DELETE FROM agentos.goal_targets WHERE workspace_id=%s AND target_id=%s',
                               (self.scope.workspace, lost.id))
        with self.assertLogs('agentos.storage.projections', level='WARNING') as logs:
            self.assertEqual({n.id for n in self.targets()}, {kept.id, lost.id})
        self.assertIn('reason=missing_target', '\n'.join(logs.output))
        self.assertEqual(self.targets(), self.targets(history=True))

    def family_with_target(self):
        root = self.idea()
        head = self.idea(creator='agentos')
        self.graph.put_edge(head.id, root.id, 'supersedes')
        self.target(head)
        return root, head

    def states(self):
        """This project's verification states in this process."""
        return sorted(state for (_, workspace, project, _), state in projections._VERIFIED.items()
                      if (workspace, project) == (str(self.scope.workspace), str(self.project)))

    def test_changed_rows_found_by_the_first_read_in_a_process_make_reads_use_history(self):
        _, head = self.family_with_target()
        expected = self.heads(history=True)
        self.assertEqual([n.id for n in expected], [head.id])
        # Changed provenance would drop the owner's family from the table answer.
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.idea_heads SET body=jsonb_set(body,'{members,0,provenance,creator}',"
                               "'\"mallory\"'::jsonb) WHERE workspace_id=%s", (self.scope.workspace,))
        with mock.patch.dict(projections._VERIFIED, clear=True):  # A new process.
            with self.assertLogs('agentos.storage.projections', level='WARNING') as logs:
                self.assertEqual(self.heads(), expected)
            output = '\n'.join(logs.output)
            self.assertIn('reason=verify_mismatch', output)
            self.assertIn('reason=unverified', output)

    def test_changed_authority_after_verification_is_read_from_the_graph(self):
        from psycopg.types.json import Jsonb
        _, head = self.family_with_target()
        heads, targets = self.heads(history=True), self.targets(history=True)
        self.assertEqual((len(heads), len(targets)), (1, 1))
        with mock.patch.object(projections, '_idea_family', return_value=None):
            family = self.brain._idea_family_ids(head)
        self.heads()  # Verifies this project in this process.
        verified = dict(projections._VERIFIED)
        self.assertEqual(self.states(), ['equal'])
        changes = [('idea_heads', '{members,0,provenance,creator}', '"mallory"'),
                   ('idea_heads', '{members,1,payload,status}', '"done"'),
                   ('idea_heads', '{members,0,payload,repository_root}', '"/elsewhere"'),
                   ('idea_heads', '{links}', '[]'),
                   ('idea_heads', '{heads}', '[]'),
                   ('goal_targets', '{0,provenance,creator}', '"mallory"'),
                   ('goal_targets', '{0,payload,brain_epoch}', '0'),
                   ('goal_targets', '{0,payload,agent_role}', '"assistant"'),
                   ('goal_targets', '{0,payload,repo_root}', '"/elsewhere"')]
        for table, path, value in changes:
            with self.subTest(table=table, path=path), mock.patch.dict(projections._VERIFIED, verified, clear=True):
                with self.admin.transaction():
                    before = self.admin.execute('SELECT body FROM agentos.' + table + ' WHERE workspace_id=%s',
                                                (self.scope.workspace,)).fetchall()
                    self.assertEqual(len(before), 1)
                    self.admin.execute('UPDATE agentos.' + table + ' SET body=jsonb_set(body,%s,%s::jsonb) '
                                       'WHERE workspace_id=%s', (path, value, self.scope.workspace))
                with self.assertLogs('agentos.storage.projections', level='WARNING') as logs:
                    # The single-family read runs first, so it must find an Idea change itself.
                    self.assertEqual(self.brain._idea_family_ids(head), family)
                    self.assertEqual(self.heads(), heads)
                    self.assertEqual(self.targets(), targets)
                self.assertRegex('\n'.join(logs.output), 'reason=changed_')
                self.assertEqual(self.states(), ['mismatch'])
                with self.admin.transaction():
                    self.admin.execute('UPDATE agentos.' + table + ' SET body=%s WHERE workspace_id=%s',
                                       (Jsonb(before[0][0]), self.scope.workspace))

    def test_the_full_check_runs_under_the_job_budget(self):
        # 2026-11-14: under restart load the check hit the 5 s interactive
        # budget after every restart and the Brain fell back to history reads.
        from agentos import policy
        self.family_with_target()
        real = projections.compare_brain
        seen = []

        def recording(conn, *args, **kwargs):
            seen.append(conn.execute("SELECT current_setting('statement_timeout') AS v").fetchone())
            return real(conn, *args, **kwargs)
        with mock.patch.dict(projections._VERIFIED, clear=True), \
                mock.patch.object(projections, 'compare_brain', side_effect=recording):
            self.heads()
            self.assertEqual(self.states(), ['equal'])
        budget = policy.get_int("database.budget.job_statement_ms")
        values = {row['v'] if isinstance(row, dict) else row[0] for row in seen}
        self.assertEqual(values, {f"{budget // 1000}s" if budget % 1000 == 0 else f"{budget}ms"})

    def test_failed_check_after_an_earlier_equal_one_uses_history(self):
        from psycopg import OperationalError
        _, head = self.family_with_target()
        expected = self.heads(history=True)
        self.assertEqual(self.heads(), expected)  # Verified equal on this database instance.
        real = projections._generation

        def restored(conn, workspace):  # The same IDs on a restored database instance.
            instance, generation, error = real(conn, workspace)
            return instance + ':restored', generation, error

        states = []

        def failing(*args, **kwargs):
            states.append(self.states())
            raise OperationalError('fixture')

        with mock.patch.object(projections, '_generation', side_effect=restored), \
             mock.patch.object(projections, 'compare_brain', side_effect=failing) as compare:
            for _ in range(2):
                with self.assertLogs('agentos.storage.projections', level='WARNING'):
                    self.assertEqual(self.heads(), expected)
                with self.assertLogs('agentos.storage.projections', level='WARNING'):
                    self.assertIsNone(projections.idea_families(self.graph))
        # The new instance was marked before the check ran, and the failure is not retried at once.
        self.assertEqual(states, [['checking', 'equal']])
        self.assertEqual(compare.call_count, 1)
        self.assertEqual(self.states(), ['equal', 'failed'])
        # Once the retry interval passes the check runs again, and an equal
        # result puts reads back on the table (2026-11-14: a startup timeout
        # kept the Brain on history reads for life).
        with mock.patch.object(projections, '_generation', side_effect=restored), \
             mock.patch.object(projections, 'VERIFY_RETRY_SECONDS', 0):
            self.assertEqual(self.heads(), expected)
        self.assertEqual(self.states(), ['equal', 'equal'])

    def test_catch_up_of_an_active_generation_keeps_live_rows(self):
        generation = projections.start(self.admin, self.scope.workspace)
        while projections.catch_up(self.admin, self.scope.workspace, generation)['applied']:
            pass
        projections.activate(self.admin, self.scope.workspace, generation)
        first = self.idea()
        second = self.idea(creator='agentos')
        self.graph.put_edge(second.id, first.id, 'supersedes')
        # Only the two node facts; the edge fact stays unapplied.
        self.assertEqual(projections.catch_up(self.admin, self.scope.workspace, generation, batch_size=2)['applied'], 2)
        self.assertTrue(projections.compare_brain(self.admin, self.scope.workspace, self.project,
                                                 generation, table='idea_heads'))

    def test_one_snapshot_spans_sense_when_another_session_commits_between_phases(self):
        from agentos import brain_tools
        from agentos.storage.database import Database
        from agentos.storage.project_graph import ProjectGraph
        self.use_board_service()
        root = self.idea()
        self.target(root)
        other = Database(self.runtime_dsn)
        self.addCleanup(other.close)
        session = ProjectGraph(other, self.scope, self.project)
        successor, seen = {}, {}
        read_board = brain_tools.read_board

        def board_then_commit(brain, planning):
            board = read_board(brain, planning)
            with session.transaction() as graph:
                successor['node'] = graph.put_node('Idea', dict(root.payload), {'creator': 'agentos'})
                graph.put_edge(successor['node'].id, root.id, 'supersedes')
            return board

        health = self.brain._engine_health_summary

        def later_phase():
            seen['successor'] = self.graph.get(successor['node'].id)
            seen['targets'] = [n.id for n in self.brain._goal_target_nodes(self.goal)]
            return health()

        with mock.patch.object(self.brain, '_active_intent_node', return_value=self.goal), \
             mock.patch.object(brain_tools, 'read_board', side_effect=board_then_commit), \
             mock.patch.object(self.brain, '_engine_health_summary', side_effect=later_phase):
            state, _ = self.brain.sense()
        # Every phase answers from the snapshot taken before the commit.
        self.assertIsNone(seen['successor'])
        self.assertEqual(seen['targets'], [root.id])
        self.assertEqual([t['id'] for t in state['assignment_targets']], [root.id])
        with mock.patch.object(self.brain, '_active_intent_node', return_value=self.goal):
            fresh, _ = self.brain.sense()
        self.assertEqual([t['id'] for t in fresh['assignment_targets']], [successor['node'].id])

    def test_sense_writes_a_settled_owner_question_after_its_read_snapshot(self):
        self.use_board_service()
        conversation = self.graph.put_node('Conversation', {'title': 'Planner thread'}, {'creator': 'agentos'})
        card = self.graph.put_node('Decision', {'kind': brain_autopilot.OWNER_QUESTION_KIND,
            'repo_root': self.brain.repo_root, 'conversation_id': conversation.id,
            'title': 'The planner needs you', 'options': ['dismiss']}, {'creator': self.brain.actor})
        self.assertTrue(brain_autopilot.card_open(self.brain, card))
        with mock.patch.object(self.brain, '_active_intent_node', return_value=self.goal):
            self.brain.sense()
        # The conversation has no open question batch, so the card was withdrawn.
        answers = self.graph.neighbors(card.id, edge_type='answers', direction='in')
        self.assertEqual([node.payload['choice'] for _, node in answers], ['withdrawn'])

    def test_handled_conversation_lookup_does_not_grow_with_replies(self):
        def replies(count):
            pairs = []
            for _ in range(count):
                owner = self.graph.put_node('Event', {'kind': 'operator_brain.owner_follow_up',
                    'repo_root': str(self.root)}, {'creator': 'brian'})
                reply = self.graph.put_node('Event', {'kind': 'operator_brain.chat_reply',
                    'repo_root': str(self.root), 'brain_epoch': BRAIN_EPOCH,
                    'agent_role': self.brain.role}, {'creator': self.brain.actor})
                self.graph.put_edge(reply.id, owner.id, 'derived_from')
                pairs.append((owner, reply))
            return pairs
        few = replies(2)
        with counted() as small:
            handled = self.brain._handled_conversation_ids([reply for _, reply in few])
        self.assertEqual(handled, {owner.id for owner, _ in few})
        many = few + replies(40)
        with counted() as large:
            handled = self.brain._handled_conversation_ids([reply for _, reply in many])
        self.assertEqual(handled, {owner.id for owner, _ in many})
        self.assertEqual(len(large.statements), len(small.statements))

    def test_queued_instruction_counts_do_not_grow_with_unrelated_brain_events(self):
        scope = {'repo_root': str(self.root), 'standing_intent_id': self.goal.id}
        # Two handled instructions leave three queued: two follow-ups and a steer.
        for index, mode in enumerate(('follow_up', 'steer', 'follow_up', 'follow_up', 'steer')):
            instruction = self.brain._event('operator_brain.owner_' + mode, scope)
            if index < 2:
                self.brain._event('operator_brain.chat_reply', scope, instruction.id)

        def unrelated(count):
            for _ in range(count):
                self.brain._event('operator_brain.action', scope)

        with mock.patch.object(self.brain, '_active_intent_node', return_value=self.goal):
            unrelated(5)
            with counted() as few:
                self.assertEqual(self.brain.queued_instruction_counts(), {'follow_up': 2, 'steer': 1})
            unrelated(195)  # Writes invalidate the mutation-token cache before the second read.
            with counted() as many:
                self.assertEqual(self.brain.queued_instruction_counts(), {'follow_up': 2, 'steer': 1})
        self.assertGreater(len(few.statements), 0)
        self.assertEqual(len(many.statements), len(few.statements))

    def test_history_heads_read_newer_revisions_in_one_set(self):
        first = self.idea()
        revised = self.idea()
        self.graph.put_edge(revised.id, first.id, 'supersedes')
        self.heads(history=True)  # The first read in a process also runs the startup comparison.
        with counted() as few:
            heads = self.heads(history=True)
        self.assertNotIn(first.id, {node.id for node in heads})
        self.assertIn(revised.id, {node.id for node in heads})
        for _ in range(30):
            self.idea()
        with counted() as many:
            self.heads(history=True)
        self.assertEqual(many.matching('WITH anchor AS'), few.matching('WITH anchor AS'))
