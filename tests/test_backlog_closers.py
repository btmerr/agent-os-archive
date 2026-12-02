"""Automatic backlog Ideas close once their reason is gone, and every creator names its closer."""

import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agentos import backlog_closers as closers
from tests.native_case import NativeCase

ROOT = Path(__file__).resolve().parent.parent
CREATES = re.compile(r"idea_queue\.queue\(|\.queue_idea\(|put_node\(\s*['\"]Idea['\"]"
                     r"|['\"]POST['\"],\s*['\"]/backlog['\"]")


def creators():
    """Every non-fixture source file that writes an Idea node or queues one."""
    found = set()
    for path in sorted([*ROOT.glob('agentos/**/*.py'), *ROOT.glob('tools/*.py')]):
        name = path.name
        if path.parent.name == 'tools' and (name.startswith('postgres_') or name.endswith(('_proof.py', '_checks.py'))
                                            or name == 'mcpcall.py'):
            continue  # disposable-database fixtures and the generic API caller
        if CREATES.search(path.read_text(encoding='utf-8')):
            found.add(path.relative_to(ROOT).as_posix())
    return found


class SourceRegistryTest(unittest.TestCase):
    def test_every_idea_creator_names_what_closes_its_ideas(self):
        found = creators()
        missing = sorted(found - set(closers.SOURCES))
        self.assertEqual(missing, [], 'add each new Idea creator to agentos/backlog_closers.py SOURCES '
                                      'with the closer that removes its Ideas')
        self.assertEqual(sorted(set(closers.SOURCES) - found), [], 'remove SOURCES entries that create nothing')
        self.assertTrue(all(isinstance(text, str) and text.strip() for text in closers.SOURCES.values()))


class BacklogClosersNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        from agentos.idea_queue import IdeaQueue
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(temporary.cleanup)
        self.queue = IdeaQueue(self.graph, mission_row=lambda _: None)
        self.service = SimpleNamespace(graph=self.graph, state_root=Path(temporary.name), idea_queue=self.queue)
        self.now = time.time()

    def idea(self, text, tags=()):
        return self.queue.queue(text, '/fixture', 'fixture', list(tags), prior_art=False)['id']

    def closed(self, now, **options):
        result = closers.close_stale(self.graph, now, **options)
        self.assertGreaterEqual(result.pop('slowest_seconds'), 0)
        return result

    def status(self, idea_id):
        return self.queue.resolve_lifecycle(idea_id)[0].payload.get('status')

    def test_stale_check_ideas_retire_and_nothing_else_does(self):
        check = self.idea('End-to-end check fixture', ['e2e-check'])
        owner = self.idea('Owner work')
        record = self.graph.put_node('Idea', {'text': 'directly planned work'}, {'creator': 'fixture'}).id
        self.assertEqual(self.closed(self.now), dict(checks=0, busy=0, left=0))
        later = self.now + closers.CHECK_IDEA_SECONDS + 60
        self.assertEqual(self.closed(later), dict(checks=1, busy=0, left=0))
        self.assertEqual(self.status(check), 'retired')
        self.assertEqual(self.status(owner), 'queued')
        # A planning record without a status is never touched, however old.
        closers.close_stale(self.graph, self.now + 365 * 86400)
        self.assertIsNone(self.graph.require(record).payload.get('status'))
        self.assertEqual(self.status(owner), 'queued')
        # A retired head is no longer open, so a later pass finds nothing.
        self.assertEqual(self.closed(later), dict(checks=0, busy=0, left=0))

    def test_a_check_idea_held_by_planning_is_left_for_a_later_pass(self):
        from agentos.errors import ServiceError
        check = self.idea('End-to-end check fixture', ['e2e-check'])
        with patch('agentos.storage.ideas.retire', side_effect=ServiceError('idea.planning_active', check)):
            result = self.closed(self.now + closers.CHECK_IDEA_SECONDS + 60)
        self.assertEqual(result, dict(checks=0, busy=1, left=0))
        self.assertEqual(self.status(check), 'queued')

    def test_a_pass_stops_at_its_time_budget_and_the_next_pass_continues(self):
        checks = [self.idea(f'End-to-end check {index}', ['e2e-check']) for index in range(3)]
        ticks = iter([0, 0, 0, closers.PASS_SECONDS, closers.PASS_SECONDS])
        later = self.now + closers.CHECK_IDEA_SECONDS + 60
        self.assertEqual(self.closed(later, clock=lambda: next(ticks)), dict(checks=1, busy=0, left=2))
        self.assertEqual(self.closed(later), dict(checks=2, busy=0, left=0))
        self.assertEqual({self.status(idea_id) for idea_id in checks}, {'retired'})

    def test_growth_pages_on_a_second_pass_once_a_day_and_clears_when_the_source_drains(self):
        ideas = [self.idea(f'slow statement {index}', ['database', 'slowdown'])
                 for index in range(closers.SOURCE_LIMIT + 1)]
        pages = []
        with patch('agentos.system_health.page_condition', side_effect=lambda *a, **k: pages.append((a, k))):
            result = closers.sweep(self.service, now=self.now)
            self.assertEqual(result['open'], {'slowdown': closers.SOURCE_LIMIT + 1})
            self.assertEqual(pages, [], 'one pass may still be draining a backlog')
            self.assertEqual(closers.sweep(self.service, now=self.now + 60), dict(status='waiting'))
            closers.sweep(self.service, now=self.now + 60, force=True)
            self.assertEqual(len(pages), 1)
            self.assertEqual(pages[0][0][1], closers.CONDITION)
            self.assertIn('26 open slowdown Ideas', pages[0][1]['message'])
            closers.sweep(self.service, now=self.now + 90, force=True)
            self.assertEqual(len(pages), 1)  # the same day's episode pages once
            for idea_id in ideas:
                self.queue.retire(idea_id, 'fixture', actor='fixture')
            closers.sweep(self.service, now=self.now + 120, force=True)
        self.assertEqual(len(pages), 2)
        self.assertTrue(pages[1][1]['cleared'])
        self.assertEqual(closers.sweep(self.service, now=self.now + 180, force=True)['problems'], [])

    def test_the_sweep_closes_check_ideas_in_every_writable_project(self):
        from agentos.idea_queue import IdeaQueue
        from agentos.storage.project_graph import ProjectGraph
        # 2026-11-26: the end-to-end check queues its Ideas in its trial repository's project.
        trial = IdeaQueue(ProjectGraph(self.database, self.scope, self.private), mission_row=lambda _: None)
        check = trial.queue('End-to-end check fixture', '/trial', 'fixture', ['e2e-check'], prior_art=False)['id']
        later = self.now + closers.CHECK_IDEA_SECONDS + 60
        result = closers.sweep(self.service, now=later)
        self.assertEqual((result['checks'], result['busy']), (1, 0))
        self.assertEqual(trial.resolve_lifecycle(check)[0].payload['status'], 'retired')
        self.assertEqual(len(closers.project_graphs(self.graph)), 2)
        # A project the principal may only read is not swept.
        self.assertEqual(len(closers.project_graphs(self.reader_graph())), 1)

    def test_an_idea_held_by_live_work_is_not_counted_overdue(self):
        from agentos.errors import ServiceError
        check = self.idea('End-to-end check fixture', ['e2e-check'])
        later = self.now + closers.AUTOMATIC_TAGS['e2e-check'] + 60
        held = set()
        with patch('agentos.storage.ideas.retire', side_effect=ServiceError('idea.mission_active', check)):
            self.assertEqual(self.closed(later, held=held), dict(checks=0, busy=1, left=0))
        self.assertEqual(held, {check})
        self.assertEqual(closers.growth(self.graph, later, held)[1], [])
        self.assertEqual(closers.growth(self.graph, later)[1], ["1 e2e-check Ideas open past their closer's window"])

    def test_a_closer_backed_idea_open_past_its_window_is_a_problem(self):
        self.idea('End-to-end check fixture', ['e2e-check'])
        window = closers.AUTOMATIC_TAGS['e2e-check']
        self.assertEqual(closers.growth(self.graph, self.now)[1], [])
        self.assertEqual(closers.growth(self.graph, self.now + window + 60)[1],
                         ["1 e2e-check Ideas open past their closer's window"])


if __name__ == '__main__':
    unittest.main()
