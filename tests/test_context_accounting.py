"""Disposable proofs for supplied-context accounting and conservative selection."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.context_assembly import Section, assemble, format_sections, percent_sections, projection
from agentos.context_bill import context_bill
from agentos.context_observations import MAX_RECORDS, observe_stream
from agentos.knowledge_analytics import context_accounting
from agentos.planning_context import build
from agentos.context_assembly import reference as assembled_ref
from agentos.prompt_registry import text_digest
from agentos.service import EXECUTOR_PROMPT_TEMPLATE, MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_memory import MemoryFixture, StubTransport
from agentos.oracle.planner import Planner
from agentos.brain_senses import BrainSenses
from tests.test_repository_observation import git as fixture_git


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


def planning_inputs():
    return dict(
        preamble="Follow the instructions.",
        repository={"root": "/disposable", "base_commit": "abc", "slug": None},
        digest={"tree": ["README.md", "test.py"],
                "readme": {"path": "README.md", "head": "Introduction. " * 2000},
                "canonical_verification": ["python3", "test.py"]},
        role={"id": "code", "digest": "role-digest"},
        memory={"text": "Old decision: preserve the existing format.",
                "memory_ids": ["memory-revision-7"], "method": "relevance-recency"},
        prior_art={"text": "This feature already exists.",
                   "mission_ids": ["mission-1"], "method": "text-similarity"},
        verification="Run the required tests.", envelope="Only edit the approved paths.",
        impact="test.py is affected", obligations="Do not skip the gate.",
        dry_run="baseline passed", failure="Prior failure: wrong source revision.",
        competing="Another run owns other.py.", idea="Fix the parser; preserve its format.")


class ContextAssemblyTest(unittest.TestCase):
    def test_observe_preserves_text_and_counts_unicode_bytes_without_tokens(self):
        sections = [Section("instructions", "héllo 🐈\n", "template", "required"),
                    Section("document", "optional", "README.md@abc", "background", False,
                            category="repository_document")]
        text, manifest = assemble(sections, phase="planning", mode="observe", budget=1)
        self.assertEqual(text, "héllo 🐈\noptional")
        self.assertEqual(manifest["prompt_bytes"], len(text.encode()))
        self.assertEqual(sum(r["bytes"] for r in manifest["sections"]), len(text.encode()))
        self.assertEqual(manifest["budget_status"], "required_over_budget")
        for record in manifest["sections"]:
            self.assertEqual(record["tokens"]["status"], "unknown")
            self.assertNotIn("text", record)
        self.assertNotIn("héllo", json.dumps(manifest))

    def test_selective_preserves_required_sections_and_reports_retrieval_reference(self):
        required = "Required decision and acceptance checks.\n"
        text, manifest = assemble([
            Section("decision", required, "memory-1", "settled decision"),
            Section("document", "large " * 5000, "git_show abc:README.md", "background", False,
                    category="repository_document"),
        ], phase="planning", mode="selective", budget=1024)
        self.assertTrue(text.startswith(required))
        self.assertIn("git_show abc:README.md", text)
        self.assertNotIn("large large", text)
        self.assertLessEqual(len(text.encode()), 1024)
        self.assertEqual(manifest["omitted_sections"], 1)
        self.assertEqual(manifest["sections"][1]["selection_reason"], "optional_byte_budget")
        self.assertEqual(manifest["prompt_digest"], text_digest(text))

    def test_required_excess_is_preserved_with_recovery_direction(self):
        required = "must retain " * 1000
        text, manifest = assemble([Section("requirements", required, "owner", "required")],
                                  phase="execution", mode="selective", budget=50)
        self.assertEqual(text, required)
        self.assertEqual(manifest["budget_status"], "required_over_budget")
        self.assertIn("do not truncate", manifest["recovery"])

    def test_format_sections_exactly_match_existing_formatter(self):
        template = "Instructions {{literal}}: {goal}\n{criteria}\n"
        values = {"goal": "Keep {braces} and ü", "criteria": "Do not delete data"}
        text, manifest = assemble(format_sections(template, values, source="template"),
                                  phase="execution", mode="observe", budget=4096)
        self.assertEqual(text, template.format(**values))
        self.assertTrue(all(r["required"] for r in manifest["sections"]))

    def test_invalid_config_is_rejected(self):
        for mode, budget in (("silently-truncate", 50), ("observe", True), ("observe", -1)):
            with self.subTest(mode=mode, budget=budget), self.assertRaises(ValueError):
                assemble([], phase="planning", mode=mode, budget=budget)

    def test_review_field_accounting_preserves_percent_format_and_addenda(self):
        template = "Required instructions: %(mission)s\nDiff: %(diff)s\n100%% required\n"
        values = {"mission": "all criteria", "diff": "ü + changes"}
        prompt = template % values
        sections = percent_sections(template, values, source="review-template")
        text, manifest = assemble(sections, phase="review", mode="selective", budget=1)
        self.assertEqual(text, prompt)
        reference = assembled_ref(EXECUTOR_PROMPT_TEMPLATE, prompt + "Required addendum", sections=sections)
        self.assertEqual(projection(reference)["prompt_bytes"], len((prompt + "Required addendum").encode()))
        self.assertTrue(any(s["name"].startswith("diff.") for s in manifest["sections"]))

    def test_instructions_tasks_memories_and_observations_cannot_be_optional(self):
        for category in ("instructions", "task", "memory", "failure", "prior_art", "tool_results"):
            with self.subTest(category=category), self.assertRaisesRegex(ValueError, "cannot_be_optional"):
                Section("required", "keep this", "source", "required", False, category=category)

    def test_manifest_must_bind_the_prompt_and_have_consistent_measurements(self):
        text, manifest = assemble([Section("x", "abc", "source", "reason")],
                                  phase="planning", mode="observe", budget=50)
        reference = {"prompt_digest": text_digest(text), "context": manifest}
        self.assertEqual(projection(reference)["status"], "observed")
        for change in ("digest", "bytes", "boolean"):
            bad = copy.deepcopy(reference)
            if change == "digest":
                bad["prompt_digest"] = "other"
            else:
                bad["context"]["sections"][0]["bytes"] = True if change == "boolean" else 7
            self.assertEqual(projection(bad)["status"], "unknown")
        self.assertEqual(projection({})["status"], "unknown")


class PlanningContextTest(unittest.TestCase):
    def build(self, mode, budget):
        with mock.patch("agentos.context_assembly.settings", return_value=(mode, budget)), \
                mock.patch("agentos.planning_context.policy.get_globs", return_value=["README.md"]):
            return build(**planning_inputs())

    def test_matched_fixture_preserves_all_acceptance_facts_in_both_modes(self):
        observed, before = self.build("observe", 2048)
        selected, after = self.build("selective", 2048)
        for text in (observed, selected):
            for required in ("preserve the existing format", "feature already exists",
                             "wrong source revision", "Do not skip the gate",
                             "Only edit the approved paths", "Fix the parser"):
                self.assertIn(required, text)
        self.assertLess(after["prompt_bytes"], before["prompt_bytes"])
        self.assertEqual(after["omitted_sections"], 1)
        self.assertIn("git_show abc:README.md", selected)
        self.assertIn('"context_omitted": true', selected)
        self.assertIn('"canonical_verification": ["python3", "test.py"]', selected)
        self.assertEqual(after["budget_status"], "within_budget")

    def test_default_observation_keeps_the_original_repository_digest(self):
        text, manifest = self.build("observe", 131072)
        self.assertIn(json.dumps(planning_inputs()["digest"]), text)
        self.assertEqual(manifest["omitted_sections"], 0)
        memory = next(s for s in manifest["sections"] if s["name"] == "memory")
        self.assertIn("memory-revision-7", memory["source"])

    def test_small_document_stays_inline_in_selective_mode(self):
        text, manifest = self.build("selective", 131072)
        self.assertIn("Introduction.", text)
        self.assertEqual(manifest["omitted_sections"], 0)

    def test_unclassified_documents_remain_required_even_in_selective_mode(self):
        with mock.patch("agentos.context_assembly.settings", return_value=("selective", 1024)), \
                mock.patch("agentos.planning_context.policy.get_globs", return_value=[]):
            text, manifest = build(**planning_inputs())
        self.assertIn("Introduction.", text)
        self.assertEqual(manifest["omitted_sections"], 0)
        self.assertEqual(manifest["budget_status"], "required_over_budget")

    def test_an_omitted_document_can_be_retrieved_at_its_recorded_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture_git(root, "init", "-b", "main")
            (root / "README.md").write_text("PINNED FACT: format=v1\n" + "background\n" * 2000)
            fixture_git(root, "add", "README.md")
            fixture_git(root, "-c", "user.name=fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-qm", "fixture")
            commit = fixture_git(root, "rev-parse", "HEAD")
            inputs = planning_inputs()
            inputs["repository"]["base_commit"] = commit
            with mock.patch("agentos.context_assembly.settings", return_value=("selective", 2048)), \
                    mock.patch("agentos.planning_context.policy.get_globs", return_value=["README.md"]):
                prompt, manifest = build(**inputs)
            self.assertIn(f"git_show {commit}:README.md", prompt)
            self.assertEqual(manifest["omitted_sections"], 1)
            (root / "README.md").write_text("DIRTY FACT: format=v2\n")
            result = BrainSenses(repo_root=root, graph=None).observe("git_show", {"commit": f"{commit}:README.md"})
            self.assertEqual(result.exit_code, 0)
            self.assertIn("PINNED FACT: format=v1", result.output)
            self.assertNotIn("DIRTY FACT", result.output)


class RecordedContextTest(unittest.TestCase):
    def test_executor_records_task_fields_and_preserves_entire_prompt(self):
        service = MissionService.__new__(MissionService)
        service.engines = {}
        payload = {"goal": "Preserve customer data", "outcome": "Format unchanged",
                   "success_criteria": ["All data is retained"], "engine": "codex"}
        with mock.patch("agentos.context_assembly.settings", return_value=("selective", 1)):
            prompt, reference = service._executor_prompt_with_ref(payload, "work")
        self.assertIn("All data is retained", prompt)
        self.assertIn("Preserve customer data", prompt)
        manifest = projection(reference)
        self.assertEqual(manifest["status"], "observed")
        self.assertEqual(manifest["budget_status"], "required_over_budget")
        self.assertTrue(all(s["included"] for s in manifest["sections"]))
        self.assertTrue(any(s["name"].startswith("criteria.") for s in manifest["sections"]))
        self.assertNotIn("Structure growth budget", prompt)

    def test_executor_sees_its_approved_structure_growth_budget(self):
        service = MissionService.__new__(MissionService)
        service.engines = {}
        payload = {"goal": "Grow safely", "outcome": "Within budget",
                   "success_criteria": ["Budget holds"], "engine": "codex",
                   "structure_growth_budget": {
                       "files": [{"path": "agentos/x.py", "loc": 12,
                                  "high_cc_mass": 2.0}],
                       "near_clone_lines": 4}}
        prompt, _ = service._executor_prompt_with_ref(payload, "work")
        for line in ("- agentos/x.py loc: at most +12",
                     "- agentos/x.py high_cc_mass: at most +2.0",
                     "- repo near_clone_lines: at most +4"):
            self.assertIn(line, prompt)
        # 2026-10-30: the executor learns how the measure grows and how to read it.
        self.assertIn("above cyclomatic complexity 10", prompt)
        self.assertIn("slopcheck.measure_ratchet_subject(Path('.'), 'agentos/x.py', 'high_cc_mass'))", prompt)

    def test_mart_counts_legacy_unknowns_and_does_not_duplicate_superseded_turns(self):
        reference = assembled_ref(EXECUTOR_PROMPT_TEMPLATE, "known")
        runs = [{"payload_json": json.dumps({"prompt_ref": reference})},
                {"payload_json": "{}"}, {"prepared_candidate": 1, "payload_json": "{}"}]
        conversation = {"epoch": 1, "node_id": "new", "payload_json": json.dumps({
            "turns": [{"role": "oracle", "prompt_ref": reference}]})}
        old = {**conversation, "node_id": "old"}
        report = context_accounting(runs, [conversation, old], [{
            "epoch": 1, "src": "new", "dst": "old", "edge_type": "supersedes", "edge_kind": "asserted"}])
        self.assertEqual(report["coverage"]["eligible_prompts"], 3)
        self.assertEqual(report["coverage"]["measured_prompts"], 2)
        self.assertEqual(report["coverage"]["unknown_prompts"], 1)
        self.assertEqual(sum(s["bytes"] for s in report["included_bytes"]), 10)

    def test_mart_uses_turn_time_instead_of_copied_conversation_revision_time(self):
        reference = assembled_ref(EXECUTOR_PROMPT_TEMPLATE, "known")
        conversation = {"epoch": 1, "node_id": "new", "payload_json": json.dumps({"turns": [
            {"role": "oracle", "at": "2026-10-13T01:00:00Z", "prompt_ref": reference},
            {"role": "oracle", "at": "2026-09-01T01:00:00Z", "prompt_ref": reference},
            {"role": "oracle", "prompt_ref": reference}]})}
        report = context_accounting([], [conversation], turn_in_window=lambda at: at.startswith("2026-10-13"))
        self.assertEqual(report["coverage"]["measured_prompts"], 1)
        self.assertEqual(report["coverage"]["planning_prompts_with_unknown_time"], 1)


class ContextBillTest(NativeGraphCase):
    def test_context_bill_reuses_graph_refs_and_keeps_provider_usage_separate(self):
        graph = self.graph
        reference = assembled_ref(EXECUTOR_PROMPT_TEMPLATE, "Measured prompt")
        conversation = graph.put_node("Conversation", {"turns": [
            {"role": "oracle", "prompt_ref": reference, "usage": {"tokens": 99}}]}, {"creator": "test"})
        mission = graph.put_node("Mission", {}, {"creator": "test", "conversation": conversation.id})
        run = graph.put_node("Run", {"prompt_ref": reference}, {"creator": "test", "mission": mission.id})
        graph.put_edge(mission.id, run.id, "executed_as")
        usage = graph.put_node("Event", {"kind": "run.usage", "tokens": 2000}, {"creator": "test"})
        graph.put_edge(run.id, usage.id, "produced")
        bill = context_bill(graph, mission=mission)
        self.assertEqual(bill["runs"][0]["categories"]["tokens"]["value"], 2000)
        self.assertEqual(bill["runs"][0]["context"]["prompt_bytes"], len("Measured prompt"))
        self.assertEqual(len(bill["planning"]), 1)
        self.assertEqual(bill["runs"][0]["categories"]["tool_schemas"]["status"], "unknown")


class PlanningRecordIntegrationTest(MemoryFixture):
    def test_real_planner_records_the_selected_prompt_and_required_memory_revision(self):
        memory = self.graph.put_node("Memory", self.memory_payload(
            "Never repeat the failed destructive migration."), {"creator": "agentos"})
        transport = StubTransport()
        planner = Planner(self.graph, {"stub": transport})
        observed = {"root": self.repo_root, "base_branch": "main", "base_commit": "abc", "slug": None}
        with mock.patch("agentos.oracle.planner.observe_repository", return_value=observed), \
                mock.patch("agentos.oracle.planner.repository_digest", return_value=planning_inputs()["digest"]), \
                mock.patch("agentos.context_assembly.settings", return_value=("selective", 1024)), \
                mock.patch("agentos.planning_context.policy.get_globs", return_value=["README.md"]):
            result = planner.start(idea_text="Fix the parser", repo_root=self.repo_root, engine="stub")
        conversation = self.graph.require(result["conversation_id"])
        turn = next(t for t in conversation.payload["turns"] if t["role"] == "oracle")
        manifest = projection(turn["prompt_ref"])
        self.assertEqual(manifest["status"], "observed")
        self.assertEqual(manifest["prompt_digest"], text_digest(transport.prompts[0]))
        self.assertEqual(manifest["omitted_sections"], 1)
        self.assertIn("failed destructive migration", transport.prompts[0])
        self.assertIn(memory.id, next(s["source"] for s in manifest["sections"] if s["name"] == "memory"))


class ToolObservationTest(unittest.TestCase):
    def test_claude_exposed_result_counts_bytes_without_logging_content(self):
        raw = json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tool-1", "content": "secret ü output"}]}})
        report = observe_stream("claude", raw)
        result = report["tool_results"]
        self.assertEqual(result["returned_bytes"]["value"], len("secret ü output".encode()))
        self.assertEqual(result["model_visible_bytes"]["status"], "unknown")
        self.assertNotIn("secret", json.dumps(report))

    def test_codex_completion_frames_do_not_count_partial_updates_twice(self):
        item = {"id": "call", "type": "command_execution", "aggregated_output": "result"}
        raw = "\n".join(json.dumps({"type": kind, "item": item}) for kind in
                        ("item.started", "item.updated", "item.completed"))
        report = observe_stream("codex", raw)["tool_results"]
        self.assertEqual(report["record_count"], 1)
        self.assertEqual(report["returned_bytes"]["value"], 6)

    def test_samples_are_bounded_and_unsupported_or_malformed_streams_are_unknown(self):
        frame = json.dumps({"type": "item.completed", "item": {
            "id": "call", "type": "command_execution", "aggregated_output": "x"}})
        result = observe_stream("codex", (frame + "\n") * 100)["tool_results"]
        self.assertEqual(len(result["sample"]), MAX_RECORDS)
        self.assertEqual(result["record_count"], 100)
        self.assertTrue(result["sample_truncated"])
        for engine, raw in (("grok", frame), ("codex", "bad\n[]\nnull\n")):
            unknown = observe_stream(engine, raw)["tool_results"]["returned_bytes"]
            self.assertEqual(unknown["status"], "unknown")
            self.assertNotIn("value", unknown)

    def test_invalid_unicode_in_a_provider_result_cannot_break_accounting(self):
        raw = json.dumps({"type": "item.completed", "item": {
            "type": "command_execution", "aggregated_output": "\ud800"}})
        result = observe_stream("codex", raw)["tool_results"]
        self.assertEqual(result["unmeasured_results"], 1)
        self.assertEqual(result["returned_bytes"]["status"], "unknown")
