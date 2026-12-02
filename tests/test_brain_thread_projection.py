"""Independent Brain thread projection tests."""

from unittest import mock

from tests.factories import NativeGraphCase
from agentos.brain import BRAIN_EPOCH, thread_view


class BrainThreadProjectionTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root

    def authorization(self, **fields):
        return self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization", "question": "Approve?",
            "repo_root": str(self.repo), "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator", "action": "approve", **fields,
        }, {"creator": "operator-brain"})

    def test_thread_does_not_decode_unrelated_decisions(self):
        from agentos.storage import project_graph as graph_module

        current = self.authorization()
        unrelated = {
            self.graph.put_node("Decision", {
                "kind": "mission.review", "detail": ["large payload"] * 100,
            }, {"creator": "test"}).id for _ in range(20)
        }
        self.authorization(repo_root=str(self.repo / "other"))
        self.authorization(agent_role="assistant")
        previous = self.authorization(brain_epoch=BRAIN_EPOCH - 1)
        decoded = []
        decode = graph_module._node

        def record_decode(row):
            decoded.append(row["id"])
            return decode(row)

        with mock.patch.object(graph_module, "_node", side_effect=record_decode):
            entries = thread_view(self.graph, self.repo,
                                  brain_epoch=BRAIN_EPOCH, agent_role="operator")
        self.assertEqual([entry["id"] for entry in entries], [current.id])
        self.assertTrue(unrelated.isdisjoint(decoded))
        history = thread_view(self.graph, self.repo, previous_only=True)
        self.assertEqual([entry["id"] for entry in history], [previous.id])

    def test_new_answer_is_visible_on_next_thread_read(self):
        decision = self.authorization()
        first = thread_view(self.graph, self.repo)
        self.assertFalse(first[0]["answered"])
        answer = self.graph.put_node("Answer", {"choice": "authorize"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        latest = self.authorization()
        entries = thread_view(self.graph, self.repo)
        self.assertEqual([entry["id"] for entry in entries],
                         [decision.id, latest.id])
        self.assertTrue(entries[0]["answered"])
        self.assertEqual(entries[0]["choice"], "authorize")
        self.assertEqual(thread_view(self.graph, self.repo, limit=1), entries[-1:])

    def test_repository_paths_resolve_once_per_view_and_refresh_next_time(self):
        seen, allowed = [], [True]
        root = self.repo.resolve()

        def compare(value, expected):
            seen.append(value)
            return allowed[0] and value == expected

        for index in range(20):
            self.graph.put_node('Event', {
                'kind': 'operator_brain.owner_chat', 'message': str(index),
                'repo_root': str(root if index % 2 else root / 'other'),
                'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator',
            }, {'creator': 'fixture'})
        # Malformed historical values must not become unhashable cache keys.
        self.graph.put_node('Event', {'kind': 'operator_brain.owner_chat',
            'repo_root': {'unexpected': 'object'}, 'brain_epoch': BRAIN_EPOCH,
            'agent_role': 'operator'}, {'creator': 'fixture'})
        first = thread_view(self.graph, self.repo, same_repository=compare)
        self.assertEqual(len(first), 10)
        self.assertEqual(seen.count(str(root)), 1)
        self.assertEqual(seen.count(str(root / 'other')), 1)
        seen.clear()
        allowed[0] = False
        self.assertEqual(thread_view(self.graph, self.repo, same_repository=compare), [])
        self.assertEqual(seen.count(str(root)), 1)
