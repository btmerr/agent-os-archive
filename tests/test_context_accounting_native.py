"""Context Bill on disposable PostgreSQL with real project/principal isolation."""

import json

from agentos.context_assembly import reference
from agentos.context_bill import context_bill
from agentos.service import EXECUTOR_PROMPT_TEMPLATE
from psycopg.errors import InsufficientPrivilege
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import NativeCase


class ContextAccountingNativeTest(NativeCase):
    def recorded(self, graph, text):
        prompt_ref = reference(EXECUTOR_PROMPT_TEMPLATE, text)
        conversation = graph.put_node("Conversation", {"turns": [
            {"role": "oracle", "prompt_ref": prompt_ref}]}, {"creator": "fixture"})
        mission = graph.put_node("Mission", {}, {"creator": "fixture", "conversation": conversation.id})
        run = graph.put_node("Run", {"prompt_ref": prompt_ref}, {"creator": "fixture", "mission": mission.id})
        graph.put_edge(mission.id, run.id, "executed_as")
        usage = graph.put_node("Event", {"kind": "run.usage", "tokens": 71}, {"creator": "fixture"})
        graph.put_edge(run.id, usage.id, "produced")
        return mission

    def test_native_bill_keeps_usage_separate_and_reads_the_recorded_sections(self):
        mission = self.recorded(self.graph, "required ü context")
        bill = context_bill(self.graph, mission=mission)
        self.assertEqual(bill["run_count"], 1)
        self.assertEqual(bill["runs"][0]["context"]["prompt_bytes"], len("required ü context".encode()))
        self.assertEqual(bill["runs"][0]["categories"]["tokens"]["value"], 71)
        self.assertEqual(len(bill["planning"]), 1)

    def test_private_project_prompt_metadata_cannot_enter_another_project_bill(self):
        private_graph = ProjectGraph(self.database, self.scope, self.private)
        private = self.recorded(private_graph, "PRIVATE-CONTEXT-FIXTURE")
        public = self.recorded(self.graph, "public context")
        bill = context_bill(self.reader_graph(), mission=public)
        serialized = json.dumps(bill)
        self.assertNotIn(private.id, serialized)
        self.assertEqual(bill["run_count"], 1)
        self.assertEqual(bill["runs"][0]["context"]["prompt_bytes"], len("public context"))
        with self.assertRaises(InsufficientPrivilege):
            context_bill(self.reader_graph(self.private), mission=private)

    def test_revocation_blocks_a_new_accounting_read(self):
        mission = self.recorded(self.graph, "required context")
        reader = self.reader_graph()
        self.assertEqual(context_bill(reader, mission=mission)["run_count"], 1)
        self.identities.remove_membership(self.scope.workspace, self.project, self.reader)
        with self.assertRaises(InsufficientPrivilege):
            context_bill(reader, mission=mission)
