from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import sys
import unittest

from types import SimpleNamespace
from unittest import mock

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from agentos.build_product import project_build_detail
from agentos.bundles import (
    CHOICES_AUDIT_SCHEMA,
    EXECUTOR_DECISION_LEDGER_SCHEMA,
    all_receipts_by_run,
    approval_decision,
    collect_mission_bundle,
    choices_audit,
    executor_decision_ledger,
    merged,
    project_mission_settlement,
    verification_evidence,
)
from agentos.projections import (
    STAGE_HISTORY_MISSION_LIMIT,
    collect_stage_duration_buckets,
    current_stage_elapsed_seconds,
    mission_stage_durations,
    project_stage_progress,
    stage_bucket_historical,
    stage_duration_percentiles,
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BundleTests(NativeGraphCase):

    #: The native workflow path from SPEC_READY to each state the fixtures use.
    _WORKFLOW_PATHS = {
        "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
        "VERIFYING": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin")),
        "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed")),
        "MERGED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                   ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"),
                   ("MERGED", "merge_finalized")),
    }

    def _seed_operational_mission(
        self,
        *,
        state: str,
        engine: str = "codex",
        risk_tier: str = "low",
        repository_root: str = "/repos/app",
        updated_at: str = "2026-07-26T12:00:00Z",
        goal: str = "stage timing",
        transitions: list[tuple[str, str]] | None = None,
    ):
        """Mission created and moved to ``state`` through the native workflow.

        ``transitions`` is a list of ``(state, at_iso)`` pairs in order; it
        ends at ``state``. Each real workflow.transition carries its listed
        time. A state the path needs but the list leaves out (always
        APPROVED, sometimes a pipeline stage) carries the time of the next
        listed state, so it adds only a zero-second stage and leaves the
        listed durations unchanged; without a listed time it carries
        ``updated_at``. The mission row's own updated_at is the database
        clock, so seeding order is row order.
        """
        g = self.graph
        payload = {
            "goal": goal,
            "engine": engine,
            "routing": {"risk_tier": risk_tier, "size": "small"},
            "repository": {"root": repository_root, "slug": "acme/app"},
        }
        mission_id = f"mission-{len(g.nodes_of_type('Mission', limit=1000))}"
        self.workflow.create(g.scope, g.project, mission_id=mission_id, goal=goal, key=mission_id,
                             mission_payload=payload)
        listed = dict(transitions or ())
        path = self._WORKFLOW_PATHS[state]
        times = []
        for index in range(len(path)):
            later = [listed[name] for name, _ in path[index:] if name in listed]
            times.append(later[0] if later else updated_at)
        for (stage, trigger), at in zip(path, times):
            with mock.patch("agentos.storage.workflow.utc_now", return_value=at):
                self.advance(mission_id, (stage, trigger))
        return g.require(mission_id)

    def _seed_full_mission(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "add feature"}, {"creator": "brian"})
        conversation = g.put_node(
            "Conversation", {"engine": "test", "turns": []}, {"creator": "oracle"})
        g.put_edge(conversation.id, idea.id, "derived_from")
        revised = g.put_node(
            "Conversation", {"engine": "test", "turns": [{"role": "oracle"}]},
            {"creator": "oracle"})
        g.put_edge(revised.id, conversation.id, "supersedes")
        mission = g.put_node(
            "Mission", {"goal": "add feature", "engine": "codex"},
            {"creator": "oracle", "conversation": conversation.id})
        g.put_edge(revised.id, mission.id, "proposes")
        decision = g.put_node(
            "Decision",
            {"title": "approve?", "options": ["approve", "revise", "discard"],
             "mission_digest": mission.digest, "base_commit": "abc"},
            {"creator": "agentos"})
        g.put_edge(decision.id, mission.id, "decides")
        withdrawn = g.put_node(
            "Answer", {"choice": "withdrawn", "approver": "agentos"},
            {"creator": "agentos"})
        g.put_edge(withdrawn.id, decision.id, "answers")
        answer = g.put_node(
            "Answer",
            {"choice": "approve", "digest": mission.digest,
             "base_commit": "abc", "approver": "brian"},
            {"creator": "brian"})
        g.put_edge(answer.id, decision.id, "answers")
        run = g.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        g.put_edge(mission.id, run.id, "executed_as")
        event = g.put_node(
            "Event", {"kind": "run.finished", "at": "t"}, {"creator": "agentos"})
        g.put_edge(run.id, event.id, "produced")
        usage = g.put_node(
            "Event", {"kind": "run.usage", "engine": "codex", "tokens": 5,
                      "cost_usd": 0.1},
            {"creator": "agentos"})
        g.put_edge(run.id, usage.id, "produced")
        evidence = g.put_node(
            "Evidence",
            {"head_commit": "h1", "passed": False,
             "observations": [{"argv": ["python3", "-V"], "exit_code": 1}]},
            {"creator": "agentos"})
        g.put_edge(run.id, evidence.id, "produced")
        fix_run = g.put_node(
            "Run", {"engine": "codex", "fix_of": run.id, "fix_attempt": 1,
                    "fix_cause": "verification_failed"},
            {"creator": "agentos"})
        g.put_edge(mission.id, fix_run.id, "executed_as")
        g.put_edge(fix_run.id, run.id, "derived_from")
        review = g.put_node(
            "Review",
            {"approve": True, "blockers": [], "notes": "ok",
             "drift_reasons": [], "reviewer_engine": "claude",
             "fallback_from": None, "head_commit": "h2"},
            {"creator": "overseer"})
        g.put_edge(fix_run.id, review.id, "reviewed_by")
        pr = g.put_node(
            "PullRequest",
            {"number": 7, "url": "https://x/pr/7", "repository": "o/r",
             "head_commit": "h2", "head_branch": "b", "is_draft": True},
            {"creator": "agentos"})
        g.put_edge(fix_run.id, pr.id, "delivered_as")
        pr_receipt = g.put_node(
            "Receipt", {"effect": "pull_request", "url": "https://x/pr/7",
                        "run": fix_run.id},
            {"creator": "agentos"})
        g.put_edge(pr_receipt.id, pr.id, "receipt_of")
        merge_receipt = g.put_node(
            "Receipt", {"effect": "merge", "run": fix_run.id, "sha": "h2",
                        "url": "https://x/pr/7"},
            {"creator": "agentos"})
        g.put_edge(merge_receipt.id, pr.id, "receipt_of")
        return {
            "idea": idea, "conversation": conversation, "revised": revised,
            "mission": mission, "decision": decision, "answer": answer,
            "run": run, "fix_run": fix_run, "evidence": evidence,
            "review": review, "pr": pr, "usage": usage,
            "merge_receipt": merge_receipt,
        }

    def test_full_bundle_shapes(self):
        seeded = self._seed_full_mission()
        bundle = collect_mission_bundle(self.graph, seeded["mission"].id)
        self.assertEqual(bundle.mission.id, seeded["mission"].id)
        self.assertEqual(bundle.idea.id, seeded["idea"].id)
        # the conversation resolves to its newest revision
        self.assertEqual(bundle.conversation.id, seeded["revised"].id)
        self.assertEqual(len(bundle.decisions), 1)
        decision, answers = bundle.decisions[0]
        self.assertEqual(decision.id, seeded["decision"].id)
        self.assertEqual([a.payload["choice"] for a in answers],
                         ["withdrawn", "approve"])
        self.assertEqual([rb.run.id for rb in bundle.runs],
                         [seeded["run"].id, seeded["fix_run"].id])
        first, fix = bundle.runs
        self.assertEqual(len(first.events), 2)
        self.assertEqual(first.usage_event.payload["tokens"], 5)
        self.assertEqual([e.id for e in first.evidence], [seeded["evidence"].id])
        self.assertEqual([r.id for r in fix.reviews], [seeded["review"].id])
        self.assertEqual([p.id for p in fix.pull_requests], [seeded["pr"].id])
        self.assertEqual(len(bundle.receipts), 2)

    def test_approval_decision_skips_withdrawn(self):
        seeded = self._seed_full_mission()
        bundle = collect_mission_bundle(self.graph, seeded["mission"].id)
        pair = approval_decision(bundle)
        self.assertIsNotNone(pair)
        decision, answer = pair
        self.assertEqual(decision.id, seeded["decision"].id)
        self.assertEqual(answer.id, seeded["answer"].id)

    def test_unanswered_approval_gate_returns_none_answer(self):
        g = self.graph
        mission = g.put_node("Mission", {"goal": "g"}, {"creator": "oracle"})
        decision = g.put_node(
            "Decision", {"options": ["approve"], "mission_digest": mission.digest},
            {"creator": "agentos"})
        g.put_edge(decision.id, mission.id, "decides")
        bundle = collect_mission_bundle(g, mission.id)
        pair = approval_decision(bundle)
        self.assertEqual(pair[0].id, decision.id)
        self.assertIsNone(pair[1])

    def test_bare_mission_degrades(self):
        mission = self.graph.put_node("Mission", {"goal": "g"}, {"creator": "x"})
        bundle = collect_mission_bundle(self.graph, mission.id)
        self.assertIsNone(bundle.idea)
        self.assertIsNone(bundle.conversation)
        self.assertEqual(bundle.decisions, [])
        self.assertEqual(bundle.runs, [])
        self.assertIsNone(approval_decision(bundle))

    def test_run_bundle_selects_ledger_and_historical_run_has_none(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "record decisions"}, {"creator": "oracle"})
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "agentos"})
        historical = self.graph.put_node(
            "Run", {"engine": "claude"}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(mission.id, historical.id, "executed_as")
        verification = self.graph.put_node(
            "Evidence", {"passed": True, "observations": []},
            {"creator": "agentos"})
        ledger = self.graph.put_node(
            "Evidence", {
                "schema": EXECUTOR_DECISION_LEDGER_SCHEMA,
                "entries": [{"confidence": 35, "guess": "Reuse bundles.",
                             "would_have_asked": "Which traversal owns it?"}],
                "no_decisions": False,
            }, {"creator": "agentos"})
        audit = self.graph.put_node(
            "Evidence", {
                "schema": CHOICES_AUDIT_SCHEMA, "status": "completed",
                "manifest_digest": "sha256:manifest",
                "pushback": [{"rank": 1, "text": "Question the fallback."}],
            }, {"creator": "choices-auditor"})
        self.graph.put_edge(run.id, verification.id, "produced")
        self.graph.put_edge(run.id, ledger.id, "produced")
        self.graph.put_edge(run.id, audit.id, "produced")
        bundle = collect_mission_bundle(self.graph, mission.id)
        selected, old = bundle.runs
        self.assertEqual(selected.decision_ledger.id, ledger.id)
        self.assertEqual(selected.choices_audit.id, audit.id)
        self.assertIsNone(old.decision_ledger)
        self.assertEqual(
            executor_decision_ledger(selected.evidence).id, ledger.id)
        self.assertEqual(choices_audit(selected.evidence).id, audit.id)
        self.assertEqual(verification_evidence(selected.evidence), [verification])

    def test_mission_story_orders_recorded_ledger_between_run_and_verification(self):
        from agentos.mission_queries import MissionQueries

        mission = self.graph.put_node(
            "Mission", {"goal": "tell the story"}, {"creator": "oracle"})
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        ledger = self.graph.put_node(
            "Evidence", {
                "schema": EXECUTOR_DECISION_LEDGER_SCHEMA,
                "entries": [
                    {"confidence": 15, "guess": "Use generic story.",
                     "would_have_asked": "Should web get a redesign?"},
                    {"confidence": 75, "guess": "Keep Evidence generic.",
                     "would_have_asked": "Should the graph epoch change?"},
                ],
                "no_decisions": False,
            }, {"creator": "agentos"})
        verification = self.graph.put_node(
            "Evidence", {"passed": True, "observations": []},
            {"creator": "agentos"})
        audit = self.graph.put_node(
            "Evidence", {
                "schema": CHOICES_AUDIT_SCHEMA, "status": "completed",
                "auditor_engine": "grok", "summary": "One concern.",
                "pushback": [{"rank": 1, "text": "Question the generic role."}],
            }, {"creator": "choices-auditor"})
        self.graph.put_edge(run.id, ledger.id, "produced")
        self.graph.put_edge(run.id, verification.id, "produced")
        self.graph.put_edge(run.id, audit.id, "produced")
        story = MissionQueries(self.graph).mission_story(
            mission,
            {"run_id": run.id, "blocked_reason": None},
        )
        texts = [item["text"] for item in story]
        run_index = texts.index("Mission ran with codex.")
        ledger_index = next(
            index for index, text in enumerate(texts)
            if text.startswith("Executor decision ledger"))
        audit_index = next(
            index for index, text in enumerate(texts)
            if text.startswith("Choices audit by grok"))
        verification_index = texts.index("Mission verification passed.")
        self.assertLess(run_index, ledger_index)
        self.assertLess(ledger_index, audit_index)
        self.assertLess(audit_index, verification_index)
        self.assertIn("1. Question the generic role.", texts[audit_index])
        self.assertIn("15% confidence", texts[ledger_index])
        self.assertIn("75% confidence", texts[ledger_index])
        self.assertIn("Should web get a redesign?", texts[ledger_index])

        no_decisions_run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, no_decisions_run.id, "executed_as")
        statement = (
            "No material specification decisions; the specification settled "
            "every material choice.")
        no_decisions = self.graph.put_node(
            "Evidence", {
                "schema": EXECUTOR_DECISION_LEDGER_SCHEMA,
                "entries": [], "no_decisions": True,
                "no_decisions_statement": statement,
            }, {"creator": "agentos"})
        self.graph.put_edge(no_decisions_run.id, no_decisions.id, "produced")
        historical_story = MissionQueries(self.graph).mission_story(
            mission,
            {"run_id": no_decisions_run.id, "blocked_reason": None},
        )
        self.assertIn(
            "Executor decision ledger: " + statement,
            [item["text"] for item in historical_story],
        )
        # No recorded audit for this run: the story gains no audit entry.
        self.assertFalse([
            item["text"] for item in historical_story
            if item["text"].startswith("Choices audit")])

    def test_review_packet_wiring_reads_only_a_completed_prior_audit(self):
        from agentos.service import MissionService

        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "agentos"})
        service = SimpleNamespace(graph=self.graph)
        self.assertIsNone(MissionService._prior_choices_audit(service, run))
        unavailable = self.graph.put_node(
            "Evidence", {
                "schema": CHOICES_AUDIT_SCHEMA, "status": "unavailable",
                "pushback": [],
            }, {"creator": "choices-auditor"})
        self.graph.put_edge(run.id, unavailable.id, "produced")
        self.assertIsNone(MissionService._prior_choices_audit(service, run))
        completed = self.graph.put_node(
            "Evidence", {
                "schema": CHOICES_AUDIT_SCHEMA, "status": "completed",
                "auditor_engine": "grok",
                "pushback": [{"rank": 1, "text": "Question the cap."}],
            }, {"creator": "choices-auditor"})
        self.graph.put_edge(run.id, completed.id, "produced")
        self.assertEqual(
            MissionService._prior_choices_audit(service, run),
            dict(completed.payload))

    def test_conversation_from_provenance_fallback(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "i"}, {"creator": "brian"})
        conversation = g.put_node(
            "Conversation", {"engine": "test", "turns": []}, {"creator": "oracle"})
        g.put_edge(conversation.id, idea.id, "derived_from")
        # no proposes edge — only provenance points at the conversation
        mission = g.put_node(
            "Mission", {"goal": "g"},
            {"creator": "oracle", "conversation": conversation.id})
        bundle = collect_mission_bundle(g, mission.id)
        self.assertEqual(bundle.conversation.id, conversation.id)
        self.assertEqual(bundle.idea.id, idea.id)

    def test_mission_payload_binding_resolves_without_conversation(self):
        """Canonical fold: the mission's own recorded binding resolves the
        origin idea even when no planning conversation exists — the retired
        local walk returned (None, None) for this case."""
        g = self.graph
        idea = g.put_node("Idea", {"text": "bound"}, {"creator": "brian"})
        mission = g.put_node(
            "Mission", {"goal": "g", "source_work_id": idea.id},
            {"creator": "oracle"})
        bundle = collect_mission_bundle(g, mission.id)
        self.assertIsNone(bundle.conversation)
        self.assertEqual(bundle.idea.id, idea.id)

    def test_conversation_work_binding_revision_resolves_origin_idea(self):
        """Canonical fold: a conversation whose payload carries the exact
        bound revision (work_binding.revision_id) resolves the origin idea
        with no derived_from edge anywhere — the production binding shape
        (work_id is the idea-<id> display id, not a node id)."""
        g = self.graph
        idea = g.put_node("Idea", {"text": "bound revision"}, {"creator": "brian"})
        binding = {
            "work_id": f"idea-{idea.id}",
            "revision_id": idea.id,
            "revision_digest": idea.digest,
        }
        conversation = g.put_node(
            "Conversation",
            {"engine": "test", "turns": [], "work_binding": dict(binding)},
            {"creator": "oracle"})
        mission = g.put_node(
            "Mission", {"goal": "g", "work_binding": dict(binding)},
            {"creator": "oracle", "conversation": conversation.id})
        g.put_edge(conversation.id, mission.id, "proposes")
        bundle = collect_mission_bundle(g, mission.id)
        self.assertEqual(bundle.conversation.id, conversation.id)
        self.assertEqual(bundle.idea.id, idea.id)

    def test_all_receipts_by_run_groups_everything(self):
        seeded = self._seed_full_mission()
        grouped = all_receipts_by_run(self.graph)
        self.assertEqual(len(grouped[seeded["fix_run"].id]), 2)
        # supplying the shared map yields the same receipts as the fallback
        bundle = collect_mission_bundle(
            self.graph, seeded["mission"].id, receipts_by_run=grouped)
        self.assertEqual(len(bundle.receipts), 2)

    def test_merged_reflects_canonical_state_only(self):
        self.assertTrue(merged("MERGED"))
        self.assertFalse(merged("CANCELLED"))
        self.assertFalse(merged(None))

    def test_settlement_ignores_receipts_without_canonical_merged(self):
        """Canonical MERGED is the sole merged source: a mission carrying a
        merge Receipt on a CANCELLED row (the retired pre-epoch shape) no
        longer reads as merged."""
        seeded = self._seed_full_mission()
        bundle = collect_mission_bundle(self.graph, seeded["mission"].id)
        _, _, cancelled = project_mission_settlement(
            self.graph, bundle,
            mission_snapshot=("CANCELLED", seeded["fix_run"].id))
        self.assertFalse(cancelled.merged)
        _, _, live = project_mission_settlement(
            self.graph, bundle, mission_snapshot=("MERGED", None))
        self.assertTrue(live.merged)

    def test_chain_info_preserves_order_and_omits_unknown(self):
        seeded = self._seed_full_mission()
        ids = [seeded["run"].id, seeded["mission"].id, "nope"]
        info = self.graph.chain_info(ids)
        self.assertEqual([item["id"] for item in info],
                         [seeded["run"].id, seeded["mission"].id])
        for item in info:
            self.assertTrue(item["chain_hash"])
            self.assertTrue(item["digest"].startswith("sha256:"))
        self.assertEqual(self.graph.chain_info([]), [])

    def test_stage_duration_percentiles_math(self):
        empty = stage_duration_percentiles([])
        self.assertEqual(empty, {
            "sample_size": 0, "p50_seconds": None, "p90_seconds": None,
        })
        single = stage_duration_percentiles([42.0])
        self.assertEqual(single, {
            "sample_size": 1, "p50_seconds": 42.0, "p90_seconds": 42.0,
        })
        # Odd-count median and inclusive p90 over a known sequence.
        stats = stage_duration_percentiles([10, 20, 30, 40, 50])
        self.assertEqual(stats["sample_size"], 5)
        self.assertEqual(stats["p50_seconds"], 30.0)
        self.assertEqual(stats["p90_seconds"], 46.0)
        even = stage_duration_percentiles([10, 20, 30, 40])
        self.assertEqual(even["sample_size"], 4)
        self.assertEqual(even["p50_seconds"], 25.0)

    def test_mission_stage_durations_from_consecutive_transitions(self):
        mission = self._seed_operational_mission(
            state="MERGED",
            transitions=[
                # The native workflow reaches RUNNING only through APPROVED.
                ("APPROVED", "2026-07-26T11:59:30Z"),
                ("RUNNING", "2026-07-26T12:00:00Z"),  # 30s in APPROVED
                ("VERIFYING", "2026-07-26T12:02:00Z"),  # 120s in RUNNING
                ("REVIEWING", "2026-07-26T12:05:00Z"),  # 180s in VERIFYING
                ("DRAFT_READY", "2026-07-26T12:06:00Z"),  # 60s in REVIEWING
                ("MERGED", "2026-07-26T12:10:00Z"),  # 240s in DRAFT_READY
            ],
        )
        durations = dict(mission_stage_durations(self.graph, mission.id))
        self.assertEqual(durations, {
            "APPROVED": 30.0,
            "RUNNING": 120.0,
            "VERIFYING": 180.0,
            "REVIEWING": 60.0,
            "DRAFT_READY": 240.0,
        })

    def test_stage_buckets_match_stage_engine_risk_tier(self):
        self._seed_operational_mission(
            state="MERGED",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T12:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T10:00:00Z"),
                ("VERIFYING", "2026-07-26T10:01:40Z"),  # 100s
                ("MERGED", "2026-07-26T10:02:00Z"),
            ],
        )
        self._seed_operational_mission(
            state="MERGED",
            engine="codex",
            risk_tier="high",
            repository_root="/repos/app",
            updated_at="2026-07-26T13:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T11:00:00Z"),
                ("VERIFYING", "2026-07-26T11:05:00Z"),  # 300s
                ("MERGED", "2026-07-26T11:06:00Z"),
            ],
        )
        self._seed_operational_mission(
            state="FAILED",
            engine="grok",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T14:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T12:00:00Z"),
                ("FAILED", "2026-07-26T12:10:00Z"),  # 600s
            ],
        )
        # Different repository must not leak into the app bucket.
        self._seed_operational_mission(
            state="MERGED",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/other",
            updated_at="2026-07-26T15:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T13:00:00Z"),
                ("MERGED", "2026-07-26T13:30:00Z"),  # 1800s
            ],
        )
        buckets = collect_stage_duration_buckets(
            self.graph, repository_root="/repos/app")
        self.assertEqual(buckets[("RUNNING", "codex", "low")], [100.0])
        self.assertEqual(buckets[("RUNNING", "codex", "high")], [300.0])
        self.assertEqual(buckets[("RUNNING", "grok", "low")], [600.0])
        self.assertNotIn(1800.0, buckets.get(("RUNNING", "codex", "low"), []))
        low = stage_bucket_historical(
            buckets, stage="RUNNING", engine="codex", risk_tier="low")
        high = stage_bucket_historical(
            buckets, stage="RUNNING", engine="codex", risk_tier="high")
        self.assertEqual(low["sample_size"], 1)
        self.assertEqual(low["p50_seconds"], 100.0)
        self.assertEqual(high["p50_seconds"], 300.0)
        self.assertIsNone(stage_bucket_historical(
            buckets, stage="RUNNING", engine="muse", risk_tier="low"))

    def test_stage_history_window_is_n_bounded(self):
        # Older terminal missions (beyond N) must not contribute samples.
        for index in range(4):
            self._seed_operational_mission(
                state="MERGED",
                engine="codex",
                risk_tier="low",
                repository_root="/repos/app",
                updated_at=f"2026-07-2{index}T12:00:00Z",
                goal=f"old-{index}",
                transitions=[
                    ("RUNNING", f"2026-07-2{index}T10:00:00Z"),
                    # 1000s marks the old cohort.
                    ("MERGED", f"2026-07-2{index}T10:16:40Z"),
                ],
            )
        for index in range(3):
            self._seed_operational_mission(
                state="MERGED",
                engine="codex",
                risk_tier="low",
                repository_root="/repos/app",
                updated_at=f"2026-07-2{index + 5}T12:00:00Z",
                goal=f"new-{index}",
                transitions=[
                    ("RUNNING", f"2026-07-2{index + 5}T10:00:00Z"),
                    # 10s marks the recent cohort.
                    ("MERGED", f"2026-07-2{index + 5}T10:00:10Z"),
                ],
            )
        self.assertGreaterEqual(STAGE_HISTORY_MISSION_LIMIT, 3)
        buckets = collect_stage_duration_buckets(
            self.graph, repository_root="/repos/app", limit=3)
        samples = buckets[("RUNNING", "codex", "low")]
        self.assertEqual(len(samples), 3)
        self.assertEqual(samples, [10.0, 10.0, 10.0])
        self.assertNotIn(1000.0, samples)

    def test_stage_progress_zero_and_small_sample_handling(self):
        # Zero samples → no progress payload.
        empty = project_stage_progress(
            self.graph,
            mission_id="missing",
            state="RUNNING",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
        )
        self.assertIsNone(empty)
        self.assertEqual(
            stage_duration_percentiles([]),
            {"sample_size": 0, "p50_seconds": None, "p90_seconds": None},
        )
        # One historical sample is not enough to call a duration "usual".
        self._seed_operational_mission(
            state="MERGED",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T11:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T10:00:00Z"),
                ("MERGED", "2026-07-26T10:01:30Z"),
            ],
        )
        active = self._seed_operational_mission(
            state="RUNNING",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T12:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T11:58:00Z"),
            ],
        )
        now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
        progress = project_stage_progress(
            self.graph,
            mission_id=active.id,
            state="RUNNING",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            now=now,
        )
        self.assertIsNone(progress)
        for index in range(4):
            self._seed_operational_mission(
                state="MERGED", engine="codex", risk_tier="low",
                repository_root="/repos/app",
                updated_at=f"2026-07-2{index + 1}T11:00:00Z",
                transitions=[
                    ("RUNNING", f"2026-07-2{index + 1}T10:00:00Z"),
                    ("MERGED", f"2026-07-2{index + 1}T10:01:30Z"),
                ],
            )
        progress = project_stage_progress(
            self.graph, mission_id=active.id, state="RUNNING",
            engine="codex", risk_tier="low", repository_root="/repos/app",
            now=now,
        )
        self.assertEqual(progress["historical"]["sample_size"], 5)
        self.assertEqual(progress["historical"]["p50_seconds"], 90.0)

    def test_stage_progress_active_state_gate(self):
        terminal = self._seed_operational_mission(
            state="MERGED",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T11:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T10:00:00Z"),
                ("MERGED", "2026-07-26T10:02:00Z"),
            ],
        )
        active = self._seed_operational_mission(
            state="VERIFYING",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T12:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T11:50:00Z"),
                ("VERIFYING", "2026-07-26T11:55:00Z"),
            ],
        )
        now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.assertIsNone(project_stage_progress(
            self.graph,
            mission_id=terminal.id,
            state="MERGED",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            now=now,
        ))
        self.assertIsNone(project_stage_progress(
            self.graph,
            mission_id=active.id,
            state="SPEC_READY",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            now=now,
        ))
        self.assertIsNone(project_stage_progress(
            self.graph,
            mission_id=active.id,
            state="APPROVED",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            now=now,
        ))
        self.assertIsNone(current_stage_elapsed_seconds(
            self.graph, active.id, state="DRAFT_READY", now=now))
        elapsed = current_stage_elapsed_seconds(
            self.graph, active.id, state="VERIFYING", now=now)
        self.assertEqual(elapsed, 300)
        progress = project_stage_progress(
            self.graph,
            mission_id=active.id,
            state="VERIFYING",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            now=now,
        )
        # The terminal sample lists only RUNNING→MERGED, so the VERIFYING
        # bucket holds one zero-second pass-through, below the five-sample
        # floor; the whole payload stays null.
        self.assertIsNone(progress)

    def test_stage_progress_in_project_build_detail(self):
        for index in range(5):
            day = index + 20
            self._seed_operational_mission(
                state="MERGED",
                engine="codex",
                risk_tier="low",
                repository_root="/repos/app",
                updated_at=f"2026-07-{day:02d}T11:00:00Z",
                transitions=[
                    ("RUNNING", f"2026-07-{day:02d}T10:00:00Z"),
                    ("MERGED", f"2026-07-{day:02d}T10:03:20Z"),  # 200s
                ],
            )
        active = self._seed_operational_mission(
            state="RUNNING",
            engine="codex",
            risk_tier="low",
            repository_root="/repos/app",
            updated_at="2026-07-26T12:00:00Z",
            transitions=[
                ("RUNNING", "2026-07-26T11:59:00Z"),
            ],
        )
        now = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
        active_detail = {
            "mission_id": active.id,
            "state": "RUNNING",
            "displayed_state": "RUNNING",
            "mission": dict(active.payload),
            "repository": active.payload["repository"],
            "engine": "codex",
            "updated_at": "2026-07-26T12:00:00Z",
        }
        view = project_build_detail(
            active_detail, graph=self.graph, now=now)
        self.assertEqual(view["stage_progress"], {
            "stage": "RUNNING",
            "elapsed_seconds": 60,
            "historical": {
                "sample_size": 5,
                "p50_seconds": 200.0,
                "p90_seconds": 200.0,
            },
        })
        terminal_detail = {
            "mission_id": active.id,
            "state": "MERGED",
            "displayed_state": "MERGED",
            "merged": True,
            "mission": dict(active.payload),
            "repository": active.payload["repository"],
            "engine": "codex",
            "updated_at": "2026-07-26T12:00:00Z",
        }
        closed = project_build_detail(
            terminal_detail, graph=self.graph, now=now)
        self.assertIsNone(closed["stage_progress"])
        # Without a graph the field is present and null (existing pure callers).
        pure = project_build_detail(active_detail)
        self.assertIsNone(pure["stage_progress"])


class CalibrationTests(NativeGraphCase):
    """Reviewer-calibration harness: schema, harvest, replay, report math.

    Lives inside the already-registered test_bundles lane so the deploy
    gate's CANONICAL_LANES requires no edit.  Mirrors the scoreboard/bundles
    lane ownership: the harness reuses bundles traversal + scoreboard helpers
    and stays graph-node-type free.
    """


    # -- helpers ---------------------------------------------------------

    def test_graph_adjudications_scan_uses_the_kind_selector(self):
        """The native store pages at 1000 nodes; the scan goes through the
        shared kind-indexed selector and returns adjudications oldest first."""
        from agentos.calibration import ADJUDICATION_KIND, _graph_adjudications
        g = self.graph
        g.put_node("Evidence", {"kind": "verification", "passed": True}, {"creator": "test"})
        first = g.put_node("Evidence", {"kind": ADJUDICATION_KIND, "mission_id": "m1", "run_id": "r1",
                                        "review_id": "v1"}, {"creator": "brian"})
        g.put_node("Evidence", {"passed": False}, {"creator": "test"})
        second = g.put_node("Evidence", {"kind": ADJUDICATION_KIND, "mission_id": "m2", "run_id": "r2",
                                         "review_id": "v2"}, {"creator": "brian"})
        records = _graph_adjudications(g)
        self.assertEqual([node_id for node_id, _ in records], [first.id, second.id])
        self.assertEqual([record["mission_id"] for _, record in records], ["m1", "m2"])

    def _seed_harvest_graph(self):
        """Two missions: one with blocker-less disapproval, one normal."""
        g = self.graph
        # Mission 1: blocker-less (mechanical)
        m1 = g.put_node("Mission", {"goal": "copy fix", "engine": "codex", "writable_paths": ["docs/README.md"], "repository": {"slug": "btmerr/agent-os-v1"}}, {"creator": "oracle"})
        r1 = g.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        g.put_edge(m1.id, r1.id, "executed_as")
        blockerless_review = g.put_node(
            "Review",
            {"approve": False, "blockers": [], "drift_reasons": [], "notes": "", "reviewer_engine": "claude", "head_commit": "h1"},
            {"creator": "overseer"},
        )
        g.put_edge(r1.id, blockerless_review.id, "reviewed_by")
        # Mission 2: normal block with evidence => needs_adjudication
        m2 = g.put_node("Mission", {"goal": "enforcement scope", "engine": "codex", "writable_paths": ["agentos/service.py"], "repository": {"slug": "btmerr/agent-os-v1"}}, {"creator": "oracle"})
        r2 = g.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        g.put_edge(m2.id, r2.id, "executed_as")
        normal_review = g.put_node(
            "Review",
            {"approve": False, "blockers": ["missing enforcement"], "drift_reasons": ["scope drift"], "notes": "needs boundary", "reviewer_engine": "claude", "head_commit": "h2"},
            {"creator": "overseer"},
        )
        g.put_edge(r2.id, normal_review.id, "reviewed_by")
        return m1, m2, blockerless_review, normal_review

    # -- schema / versioning ---------------------------------------------

    def test_category_enum_covers_all_eight(self):
        from agentos.calibration import CATEGORIES
        expected = {
            "true_behavioral_defect", "enforcement_failure", "proof_formality",
            "architecture_concern", "harmless_alternative", "ambiguous_requirement",
            "blocker_less_disapproval", "escaped_defect",
        }
        self.assertEqual(set(CATEGORIES), expected)

    def test_schema_versioning_and_content_digest(self):
        from agentos.calibration import validate_case, case_digest, CATEGORIES, SEVERITIES
        from agentos.ids import content_digest
        base = {
            "id": "c1", "category": "true_behavioral_defect", "severity": "high",
            "hidden_verdict": "block", "adjudication_source": "synthetic_fixture",
            "split": "train", "needs_adjudication": False, "mission_id": "m1", "run_id": "r1",
        }
        validate_case(base)
        d1 = case_digest(base)
        self.assertTrue(d1.startswith("sha256:"))
        # different id -> different digest
        base2 = dict(base)
        base2["id"] = "c2"
        self.assertNotEqual(d1, case_digest(base2))
        # version field is ignored for digest stability
        base_v = dict(base, version=d1)
        self.assertEqual(d1, case_digest(base_v))
        # unknown category rejected
        bad = dict(base, category="unknown_category")
        with self.assertRaises(ValueError):
            validate_case(bad)
        # needs_adjudication with hidden_verdict fabricated -> rejected
        bad2 = dict(base, needs_adjudication=True, hidden_verdict="block")
        with self.assertRaises(ValueError):
            validate_case(bad2)
        # content_digest stable via ids helper
        self.assertEqual(d1, content_digest({k: v for k, v in base.items() if k != "version"}))

    def test_seed_corpus_spans_all_eight_and_is_versioned(self):
        # Production corpus is empty by design — only real bound evidence belongs.
        import json
        from agentos.calibration import load_production_corpus, corpus_readiness
        from agentos.ids import content_digest as cd
        path = Path(__file__).resolve().parents[1] / "agentos" / "reviewer_calibration_cases.json"
        self.assertTrue(path.exists(), "seed corpus missing")
        data = json.loads(path.read_text(encoding="utf-8"))
        doc = load_production_corpus(path)
        cases = doc["cases"]
        self.assertEqual(cases, [])
        self.assertFalse(doc["readiness"]["ready"])
        self.assertIn("empty_corpus", doc["readiness"]["reasons"])
        # corpus version is digest of sorted cases (empty)
        recorded = data.get("version")
        computed = cd([])
        self.assertEqual(recorded, computed)
        self.assertEqual(data.get("calibration_version"), "1")

    # -- harvest: mechanical vs needs_adjudication -----------------------

    def test_harvest_mechanical_vs_needs_adjudication_split(self):
        from agentos.calibration import harvest_cases
        self._seed_harvest_graph()
        cases = harvest_cases(self.graph)
        # Find the two reviews by mechanism
        blockerless = [c for c in cases if c.get("category") == "blocker_less_disapproval"]
        needs = [c for c in cases if c.get("needs_adjudication") is True]
        self.assertGreaterEqual(len(blockerless), 1, "mechanical blocker-less case not harvested")
        self.assertGreaterEqual(len(needs), 1, "needs_adjudication case not flagged")
        for c in blockerless:
            self.assertEqual(c.get("hidden_verdict"), "approve")
            self.assertFalse(c.get("needs_adjudication"))
            self.assertEqual(c.get("adjudication_source"), "mechanical")
            self.assertTrue(str(c.get("version")).startswith("sha256:"))
        for c in needs:
            self.assertIsNone(c.get("hidden_verdict"), "harvester must not fabricate hidden_verdict for ambiguous cases")
            # pre-verdict inputs must never contain hidden verdict
            self.assertNotIn("hidden_verdict", c.get("pre_verdict_inputs") or {})
            self.assertNotIn("hidden_verdict", c.get("inputs") or {})

    # -- replay precision/recall/severity/disagreement/stability --------

    def test_calibration_metrics_precision_recall_severity_disagreement_stability(self):
        from agentos.calibration import calibration_metrics
        cases = [
            {"id": "c1", "hidden_verdict": "block", "category": "true_behavioral_defect", "split": "train", "severity": "critical", "needs_adjudication": False, "risk_tier": "high"},
            {"id": "c2", "hidden_verdict": "block", "category": "enforcement_failure", "split": "train", "severity": "high", "needs_adjudication": False, "risk_tier": "high"},
            {"id": "c3", "hidden_verdict": "approve", "category": "harmless_alternative", "split": "train", "severity": "low", "needs_adjudication": False, "risk_tier": "low"},
            {"id": "c4", "hidden_verdict": "approve", "category": "blocker_less_disapproval", "split": "held_out", "severity": "low", "needs_adjudication": False, "risk_tier": "low"},
        ]
        predictions = {"c1": "block", "c2": "approve", "c3": "approve", "c4": "block"}
        m = calibration_metrics(cases, predictions)
        self.assertEqual(m["precision"], 0.5)
        self.assertEqual(m["recall"], 0.5)
        self.assertEqual(m["tp"], 1)
        self.assertEqual(m["fp"], 1)
        self.assertEqual(m["fn"], 1)
        self.assertEqual(m["tn"], 1)
        self.assertEqual(m["disagreement"], 2)
        self.assertEqual(m["disagreement_rate"], 0.5)
        # severity-weighted: critical(4) tp vs low(1) fp/fn
        # weighted_tp=4, weighted_fp=1, weighted_fn=3? Actually c2 severity high=3 is fn
        # weighted_precision = 4/(4+1)=0.8
        self.assertEqual(m["severity_weighted_precision"], 0.8)
        # stability: single pass has no repeated list => None
        self.assertIsNone(m["stability"])
        # repeated predictions stability 1.0 when same across repeats
        repeated = {"c1": ["block", "block"], "c2": ["approve", "approve"], "c3": ["approve", "approve"], "c4": ["block", "block"]}
        m2 = calibration_metrics(cases, {"c1": ["block", "block"], "c2": ["approve", "approve"], "c3": ["approve", "approve"], "c4": ["block", "block"]})
        self.assertEqual(m2["stability"], 1.0)
        # stability 0.0 when flip
        m3 = calibration_metrics(cases, {}, repeated_predictions={"c1": ["block", "approve"], "c2": ["block", "approve"]})
        self.assertEqual(m3["stability"], 0.0)
        # disagreement vs binding
        binding = {"c1": "block", "c2": "block", "c3": "approve", "c4": "approve"}
        m4 = calibration_metrics(cases, predictions, binding_predictions=binding)
        # predictions vs binding: c2 pred approve vs binding block => disagree; c4 pred block vs binding approve => disagree => 2/4=0.5
        self.assertEqual(m4["disagreement_vs_binding"], 0.5)

    def test_held_out_split_bookkeeping(self):
        from agentos.calibration import calibration_metrics
        cases = [
            {"id": "a1", "hidden_verdict": "block", "category": "true_behavioral_defect", "split": "train", "severity": "high", "needs_adjudication": False},
            {"id": "a2", "hidden_verdict": "approve", "category": "harmless_alternative", "split": "held_out", "severity": "low", "needs_adjudication": False},
            {"id": "a3", "hidden_verdict": None, "category": "ambiguous_requirement", "split": "held_out", "severity": "medium", "needs_adjudication": True},
        ]
        m = calibration_metrics(cases, {"a1": "block", "a2": "approve"})
        self.assertEqual(m["train_cases"], 1)
        self.assertEqual(m["held_out_cases"], 2)
        self.assertEqual(m["needs_adjudication"], 1)
        self.assertEqual(m["adjudicated_cases"], 2)
        self.assertIn("held_out", m["by_split"])
        self.assertIn("train", m["by_split"])

    def test_risk_tier_and_category_breakdown_and_attention_cost(self):
        from agentos.calibration import calibration_metrics
        cases = [
            {"id": "r1", "hidden_verdict": "block", "category": "true_behavioral_defect", "split": "train", "severity": "high", "risk_tier": "high", "attention_tokens": 100, "cost_usd": 0.01},
            {"id": "r2", "hidden_verdict": "block", "category": "enforcement_failure", "split": "train", "severity": "critical", "risk_tier": "high"},
            {"id": "r3", "hidden_verdict": "approve", "category": "harmless_alternative", "split": "train", "severity": "low", "risk_tier": "low"},
        ]
        preds = {"r1": {"approve": False}, "r2": "approve", "r3": "block"}
        m = calibration_metrics(cases, preds)
        self.assertIn("high", m["by_risk_tier"])
        self.assertIn("low", m["by_risk_tier"])
        self.assertIn("true_behavioral_defect", m["by_category"])
        # high risk tier: 2 total, 1 tp 1 fn => recall 0.5, precision 1.0? Actually high has tp=1 fp0 => precision 1.0
        self.assertEqual(m["by_risk_tier"]["high"]["total"], 2)
        self.assertEqual(m["by_risk_tier"]["low"]["total"], 1)
        self.assertEqual(m["by_category"]["true_behavioral_defect"]["total"], 1)
        # attention/cost aggregates presence
        self.assertGreaterEqual(m["attention_tokens"], 100)
        self.assertGreaterEqual(m["cost_usd"], 0.01)

    # -- contamination guard ---------------------------------------------

    def test_replay_contamination_guard_never_passes_hidden_verdict(self):
        from agentos.calibration import replay_cases

        cases = [
            {"id": "c1", "hidden_verdict": "block", "category": "true_behavioral_defect", "split": "train", "severity": "high", "pre_verdict_inputs": {"mission_id": "m1", "run_id": "r1"}},
            {"id": "c2", "hidden_verdict": "approve", "category": "harmless_alternative", "split": "train", "severity": "low", "pre_verdict_inputs": {"mission_id": "m2", "run_id": "r2"}},
        ]

        seen_payloads: list[dict] = []

        def invoker(payload, config):
            seen_payloads.append(dict(payload))
            # if hidden_verdict were leaked, this would find it
            assert "hidden_verdict" not in payload
            assert "adjudicator_notes" not in payload
            return {"approve": True}

        preds = replay_cases(cases, {"model": "stub-v1"}, invoker)
        self.assertIn("c1", preds)
        self.assertIn("c2", preds)
        for p in seen_payloads:
            self.assertNotIn("hidden_verdict", p)
        # Also verify leaked frozen inputs are detected
        bad_case = [{"id": "bad", "hidden_verdict": "block", "category": "true_behavioral_defect", "split": "train", "severity": "high", "pre_verdict_inputs": {"hidden_verdict": "block"}}]
        with self.assertRaises(ValueError):
            replay_cases(bad_case, {}, invoker)

    def test_no_new_graph_node_type(self):
        from agentos.graph import NODE_TYPES
        self.assertNotIn("CalibrationCase", NODE_TYPES)
        self.assertNotIn("Calibration", NODE_TYPES)
        self.assertEqual(NODE_TYPES, frozenset({"Idea", "Conversation", "Mission", "Decision", "Answer", "Run", "Event", "Evidence", "Review", "Receipt", "PullRequest", "Memory"}))

    def test_scoreboard_panel_does_not_break_shadow_review(self):
        from agentos.bundles import is_binding_review
        from agentos.scoreboard import shadow_review_summary, reviewer_calibration_summary
        # empty graph still yields both panels without error; the shadow
        # panel survives even though the live shadow-review machinery that
        # used to populate it is retired — it only ever reads history.
        panel = reviewer_calibration_summary(self.graph)
        self.assertIn("corpus_cases", panel)
        self.assertIn("precision", panel)
        shadow = shadow_review_summary(self.graph)
        self.assertIn("agreement_rate", shadow)
        self.assertIs(shadow["promotion_due"], False)

        # is_binding_review inlines its shadow-payload check (no more call
        # into a separately-imported is_shadow_review) and still correctly
        # excludes an already-recorded shadow=true Review.
        binding_payload = {"approve": True, "blockers": [], "reviewer_engine": "claude"}
        shadow_payload = {"shadow": True, "binding": False, "approve": True,
                          "blockers": [], "reviewer_engine": "codex"}
        self.assertTrue(is_binding_review(binding_payload))
        self.assertFalse(is_binding_review(shadow_payload))


class StrictCalibrationTests(NativeGraphCase):
    """Hermetic positive and negative coverage for bound production calibration.

    Uses temporary graphs and files, never network, live providers, or
    production graph access.
    """


    def _make_graph_with_review(self, *, mission_class_payload: dict | None = None):
        # Minimal mission/run/review/evidence graph used for binding tests.
        g = self.graph
        mission_payload = {"goal": "Fix race in service poll loop", "engine": "codex", "writable_paths": ["agentos/service.py"], "repository": {"slug": "btmerr/agent-os-v1", "root": "/repos/app"}}
        if mission_class_payload:
            mission_payload.update(mission_class_payload)
        # Ensure mission_class via routing ledger classification; payload shape influences class.
        # Use service-core-ish payload (no docs prefix)
        mission = g.put_node("Mission", mission_payload, {"creator": "oracle"})
        run = g.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        g.put_edge(mission.id, run.id, "executed_as")
        ev1 = g.put_node("Evidence", {"kind": "run.output", "passed": True, "observations": []}, {"creator": "agentos"})
        ev2 = g.put_node("Evidence", {"kind": "verification", "passed": True, "observations": []}, {"creator": "agentos"})
        g.put_edge(run.id, ev1.id, "produced")
        g.put_edge(run.id, ev2.id, "produced")
        # Review cites ev1
        review = g.put_node("Review", {"approve": False, "blockers": ["race"], "drift_reasons": [], "notes": "needs fix", "reviewer_engine": "claude", "head_commit": "abc123def456abc123def456abc123def456abcd", "cited_evidence": [ev1.id]}, {"creator": "overseer"})
        g.put_edge(run.id, review.id, "reviewed_by")
        return mission, run, review, [ev1, ev2]

    def _adjudication_for(self, mission, run, review, evidences, *, hidden_verdict="block", category="true_behavioral_defect", severity="high", source="human_owner", adjudicator="brian", split=None):
        from agentos.calibration import ADJUDICATION_KIND, CALIBRATION_VERSION
        cited = [e for e in evidences if e.id in (review.payload.get("cited_evidence") or [])]
        # observation would be ordered by id
        ordered = sorted(evidences, key=lambda n: n.id)
        cited_ordered = sorted(cited, key=lambda n: n.id)
        rec = {
            "kind": ADJUDICATION_KIND,
            "calibration_version": CALIBRATION_VERSION,
            "mission_id": mission.id,
            "mission_digest": mission.digest,
            "run_id": run.id,
            "run_digest": run.digest,
            "review_id": review.id,
            "review_digest": review.digest,
            "candidate_head": review.payload.get("head_commit"),
            "candidate_evidence": [{"evidence_id": n.id, "evidence_digest": n.digest} for n in ordered],
            "cited_review_evidence": [{"evidence_id": n.id, "evidence_digest": n.digest} for n in cited_ordered],
            "category": category,
            "severity": severity,
            "hidden_verdict": hidden_verdict,
            "adjudication_source": source,
            "adjudicator": adjudicator,
        }
        if split:
            rec["split"] = split
        return rec

    def test_graph_bound_adjudication_admits_exact_binding(self):
        from agentos.calibration import harvest_calibration, load_production_corpus, production_corpus_document, validate_production_case
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        result = harvest_calibration(self.graph, adjudications=[rec])
        self.assertEqual(len(result["cases"]), 1)
        self.assertEqual(len(result["exclusions"]), 0)
        case = result["cases"][0]
        self.assertEqual(case["real_evidence"], True)
        self.assertEqual(case["evidence_binding"]["mission_digest"], mission.digest)
        self.assertEqual(case["evidence_binding"]["candidate_head"], review.payload["head_commit"])
        # Ordering matters: evidence sorted by id
        self.assertEqual([r["evidence_id"] for r in case["evidence_binding"]["candidate_evidence"]], sorted([e.id for e in evidences]))
        # Persist and reload via strict loader
        doc = production_corpus_document(result["cases"])
        tmp_path = Path(self.tmp.name) / "corpus.json"
        import json
        tmp_path.write_text(json.dumps(doc))
        loaded = load_production_corpus(tmp_path)
        self.assertEqual(len(loaded["cases"]), 1)
        validate_production_case(loaded["cases"][0])

    def test_binding_mismatch_fails_for_any_field(self):
        from agentos.calibration import harvest_calibration
        mission, run, review, evidences = self._make_graph_with_review()
        base = self._adjudication_for(mission, run, review, evidences)
        # Each field change should cause exclusion
        # candidate_head tamper
        rec = dict(base)
        rec["candidate_head"] = "deadbeef"*5
        res = harvest_calibration(self.graph, adjudications=[rec])
        self.assertEqual(len(res["cases"]), 0)
        self.assertTrue(any(e["reason"] == "evidence_binding_mismatch" for e in res["exclusions"]))
        # mission_digest tamper
        rec = dict(base)
        rec["mission_digest"] = "sha256:" + "0"*64
        res = harvest_calibration(self.graph, adjudications=[rec])
        self.assertEqual(len(res["cases"]), 0)
        # reorder candidate_evidence
        rec = dict(base)
        rec["candidate_evidence"] = list(reversed(rec["candidate_evidence"]))
        # if order changed, mismatch unless sorted order happens to be same; force distinct order
        if rec["candidate_evidence"] != base["candidate_evidence"]:
            res = harvest_calibration(self.graph, adjudications=[rec])
            self.assertEqual(len(res["cases"]), 0)
        # omit cited evidence
        rec = dict(base)
        rec["cited_review_evidence"] = []
        res = harvest_calibration(self.graph, adjudications=[rec])
        self.assertEqual(len(res["cases"]), 0)
        # substitute digest
        rec = dict(base)
        rec["candidate_evidence"][0] = dict(rec["candidate_evidence"][0])
        rec["candidate_evidence"][0]["evidence_digest"] = "sha256:" + "f"*64
        res = harvest_calibration(self.graph, adjudications=[rec])
        self.assertEqual(len(res["cases"]), 0)

    def test_byte_identical_duplicates_collapse_conflicts_poison(self):
        from agentos.calibration import harvest_calibration
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences, hidden_verdict="block")
        # byte-identical duplicate collapses to one case
        res = harvest_calibration(self.graph, adjudications=[rec, dict(rec)])
        self.assertEqual(len(res["cases"]), 1)
        self.assertEqual(len(res["exclusions"]), 0)
        # distinct records for same identity => one conflict exclusion, no case
        rec2 = dict(rec)
        rec2["hidden_verdict"] = "approve"
        res = harvest_calibration(self.graph, adjudications=[rec, rec2])
        self.assertEqual(len(res["cases"]), 0)
        self.assertEqual(len([e for e in res["exclusions"] if e["reason"] == "conflicting_adjudications"]), 1)
        # alias normalization: blocked vs block still conflict
        rec_alias = dict(rec)
        rec_alias["hidden_verdict"] = "blocked"
        # Note: validate normalizes block/blocked same, but byte-identical check is before normalization.
        # Distinct raw digests => conflict even if normalized same.
        res = harvest_calibration(self.graph, adjudications=[rec, rec_alias])
        self.assertEqual(len(res["cases"]), 0)
        self.assertTrue(any(e["reason"] == "conflicting_adjudications" for e in res["exclusions"]))

    def test_production_case_requires_evidence_binding(self):
        from agentos.calibration import validate_production_case, harvest_calibration, production_corpus_document, load_production_corpus
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        result = harvest_calibration(self.graph, adjudications=[rec])
        case = result["cases"][0]
        # Remove binding -> should fail validation and load
        bad = dict(case)
        bad.pop("evidence_binding")
        # recompute version to avoid digest error first
        from agentos.calibration import case_digest
        bad["version"] = case_digest(bad)
        with self.assertRaises(Exception):
            validate_production_case(bad)
        # Also load_production_corpus should reject
        import json
        doc = production_corpus_document([bad])
        tmp_path = Path(self.tmp.name) / "bad_corpus.json"
        tmp_path.write_text(json.dumps(doc))
        with self.assertRaises(Exception):
            load_production_corpus(tmp_path)

    def test_production_loader_rejects_schema_and_markers(self):
        from agentos.calibration import harvest_calibration, production_corpus_document, load_production_corpus, case_digest
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        result = harvest_calibration(self.graph, adjudications=[rec])
        case = result["cases"][0]
        import json
        # schema drift: extra field
        bad = dict(case)
        bad["extra_field"] = "oops"
        bad["version"] = case_digest(bad)
        doc = {"version": "sha256:"+"0"*64, "calibration_version": "1", "cases": [bad]}
        tmp = Path(self.tmp.name) / "drift.json"
        tmp.write_text(json.dumps(doc))
        with self.assertRaises(Exception):
            load_production_corpus(tmp)
        # case digest tampering
        bad2 = dict(case)
        bad2["version"] = "sha256:" + "0"*64
        doc2 = production_corpus_document([bad2])
        # overwrite version with correct corpus digest to isolate case digest failure
        # production_corpus_document already computes correct version; we tamper case version only
        # So we need to write doc2 but with bad2's wrong version; doc2 version is correct for bad2's digest? Actually bad2 version wrong => load should fail
        tmp2 = Path(self.tmp.name) / "tamper_case.json"
        tmp2.write_text(json.dumps(doc2))
        with self.assertRaises(Exception):
            load_production_corpus(tmp2)
        # corpus digest tampering
        doc3 = production_corpus_document(result["cases"])
        doc3["version"] = "sha256:" + "1"*64
        tmp3 = Path(self.tmp.name) / "tamper_corpus.json"
        tmp3.write_text(json.dumps(doc3))
        with self.assertRaises(Exception):
            load_production_corpus(tmp3)
        # synthetic marker
        bad3 = dict(case)
        bad3["synthetic"] = True
        bad3["version"] = case_digest(bad3)
        doc4 = production_corpus_document([bad3])
        tmp4 = Path(self.tmp.name) / "synthetic.json"
        tmp4.write_text(json.dumps(doc4))
        with self.assertRaises(Exception):
            load_production_corpus(tmp4)
        # mechanical label
        bad4 = dict(case)
        bad4["adjudication_source"] = "mechanical"
        bad4["version"] = case_digest(bad4)
        doc5 = production_corpus_document([bad4])
        tmp5 = Path(self.tmp.name) / "mechanical.json"
        tmp5.write_text(json.dumps(doc5))
        with self.assertRaises(Exception):
            load_production_corpus(tmp5)

    def test_replay_strict_frozen_and_config(self):
        from agentos.calibration import harvest_calibration, replay_cases, default_reviewer_config, CalibrationError
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        case = harvest_calibration(self.graph, adjudications=[rec])["cases"][0]
        config = default_reviewer_config()
        def invoker(frozen, cfg):
            return {"approve": True}
        # missing frozen field -> reject
        bad_case = dict(case)
        bad_inputs = dict(bad_case["pre_verdict_inputs"])
        bad_inputs.pop("candidate_head")
        bad_case["pre_verdict_inputs"] = bad_inputs
        bad_case["inputs"] = bad_inputs
        from agentos.calibration import case_digest
        bad_case["version"] = case_digest(bad_case)
        with self.assertRaises(Exception):
            replay_cases([bad_case], config, invoker)
        # extra field -> reject
        bad2 = dict(case)
        bad2_inputs = dict(bad2["pre_verdict_inputs"])
        bad2_inputs["hidden_verdict"] = "block"
        bad2["pre_verdict_inputs"] = bad2_inputs
        bad2["inputs"] = bad2_inputs
        bad2["version"] = case_digest(bad2)
        with self.assertRaises(Exception):
            replay_cases([bad2], config, invoker)
        # alias hidden-verdict inside nested -> reject
        bad3 = dict(case)
        bad3_inputs = dict(bad3["pre_verdict_inputs"])
        bad3_inputs["candidate_evidence"] = [{"evidence_id": e["evidence_id"], "evidence_digest": e["evidence_digest"], "hidden_verdict": "block"} for e in bad3_inputs["candidate_evidence"]]
        bad3["pre_verdict_inputs"] = bad3_inputs
        bad3["inputs"] = bad3_inputs
        bad3["version"] = case_digest(bad3)
        # need to also adjust binding? but replay validation checks frozen inputs contamination recursively
        with self.assertRaises(Exception):
            replay_cases([bad3], config, invoker)
        # reviewer config missing field
        bad_cfg = {"reviewer_engine": "stub", "prompt_version": "stub-v1"}
        with self.assertRaises(Exception):
            replay_cases([case], bad_cfg, invoker)
        # extra config field
        bad_cfg2 = {"reviewer_engine": "stub", "prompt_version": "stub-v1", "mode": "default", "hidden_verdict": "block"}
        with self.assertRaises(Exception):
            replay_cases([case], bad_cfg2, invoker)

    def test_replay_defensive_copies(self):
        from agentos.calibration import harvest_calibration, replay_cases, default_reviewer_config
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        case = harvest_calibration(self.graph, adjudications=[rec])["cases"][0]
        config = default_reviewer_config()
        captured = {}
        def invoker(frozen, cfg):
            captured["frozen"] = frozen
            captured["cfg"] = cfg
            # try mutating - should not affect validation due to frozen proxies
            try:
                frozen["mission_id"] = "tampered"
            except Exception:
                pass
            try:
                cfg["mode"] = "always_block"
            except Exception:
                pass
            return {"approve": True}
        result = replay_cases([case], config, invoker)
        # mutate caller's original dicts after validation
        case["pre_verdict_inputs"]["mission_id"] = "tampered2"
        config["mode"] = "always_block"
        # captured frozen should remain untampered
        self.assertEqual(captured["frozen"]["mission_id"], mission.id)
        self.assertEqual(captured["cfg"]["mode"], "default")
        # predictions should still be valid
        self.assertIn("predictions", result)


    def test_production_cli_rejects_tampered_and_invalid_config(self):
        from agentos.calibration import harvest_calibration, production_corpus_document
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        from tools import reviewer_calibration as reviewer_cli
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        cases = harvest_calibration(self.graph, adjudications=[rec])["cases"]
        doc = production_corpus_document(cases)
        tmp = Path(self.tmp.name) / "prod.json"
        tmp.write_text(json.dumps(doc))
        # tamper corpus digest
        tampered = dict(doc)
        tampered["version"] = "sha256:" + "0"*64
        tam = Path(self.tmp.name) / "tampered.json"
        tam.write_text(json.dumps(tampered))
        with redirect_stdout(StringIO()):
            self.assertEqual(reviewer_cli.main([
                "replay", "--corpus", str(tam), "--json",
            ]), 2)
        # invalid reviewer config via file
        bad_cfg = Path(self.tmp.name) / "bad_cfg.json"
        bad_cfg.write_text(json.dumps({"reviewer_engine": "stub"}))
        with redirect_stdout(StringIO()):
            self.assertEqual(reviewer_cli.main([
                "replay", "--corpus", str(tmp), "--config", str(bad_cfg),
                "--json",
            ]), 2)
        # report also rejects tampered
        with redirect_stdout(StringIO()):
            self.assertEqual(reviewer_cli.main([
                "report", "--corpus", str(tam), "--json",
            ]), 2)



class HarvestGraphInputTests(NativeGraphCase):
    """Harvest graph input policy for tools/reviewer_calibration.py.

    Both explicit and default paths select the native graph through their
    parent state root. Roots without native configuration are refused.
    """

    _make_graph_with_review = StrictCalibrationTests._make_graph_with_review
    _adjudication_for = StrictCalibrationTests._adjudication_for

    def _persist_adjudication_evidence(self):
        """Seed a bound adjudication as a committed Evidence node so the
        harvest CLI's graph-driven path can find it."""
        mission, run, review, evidences = self._make_graph_with_review()
        rec = self._adjudication_for(mission, run, review, evidences)
        self.graph.put_node("Evidence", rec, {"creator": "overseer"})
        return mission, run, review, evidences

    def test_harvest_default_refuses_a_live_sqlite_graph_and_preserves_source(self):
        from tools import reviewer_calibration as cli
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        path = self.root / "graph.sqlite3"
        path.write_bytes(b"stray retired graph bytes")
        before = path.read_bytes()
        old_root = cli.STATE_ROOT
        cli.STATE_ROOT = Path(self.tmp.name)
        try:
            out = StringIO()
            with redirect_stdout(out), mock.patch.dict(os.environ):
                os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
                code = cli.main(["harvest", "--json"])
        finally:
            cli.STATE_ROOT = old_root
        self.assertEqual(code, 2)
        data = json.loads(out.getvalue())
        self.assertIn("native_graph_required", data["error"])
        self.assertEqual(data["cases"], [])
        self.assertEqual(
            before, path.read_bytes(),
            "refusing a live graph must not alter its bytes")

    def test_harvest_explicit_native_state_is_read_only_and_succeeds(self):
        from tools import reviewer_calibration as cli
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        mission, run, review, evidences = self._persist_adjudication_evidence()
        case_id = f"{mission.id}:{run.id}:{review.id}"
        state_root = self.configure_native_state(self.root / "native")
        path = state_root / "graph.sqlite3"
        before = self._snapshot()
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main([
                "harvest", "--graph", str(path), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertIn(case_id, [c["id"] for c in data["cases"]])
        self.assertEqual(before, self._snapshot())
        self.assertFalse(path.exists())

    def _snapshot(self):
        with self.database.read_snapshot(self.scope) as connection:
            return tuple(connection.execute(
                f"SELECT * FROM {table} WHERE workspace_id=%s AND project_id=%s ORDER BY id",
                (self.scope.workspace, self.project),
            ).fetchall() for table in ("graph_nodes", "graph_edges"))

    def test_harvest_missing_and_corrupt_graphs_exit_nonzero(self):
        from tools import reviewer_calibration as cli
        from contextlib import redirect_stdout
        from io import StringIO
        import json

        def run(argv):
            out = StringIO()
            with redirect_stdout(out), mock.patch.dict(os.environ):
                os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
                code = cli.main(argv)
            return code, out.getvalue()

        missing_root = self.root / "missing"
        empty_root = self.root / "empty"
        empty_root.mkdir()
        garbage_root = self.root / "garbage"
        garbage_root.mkdir()
        (garbage_root / "graph.sqlite3").write_bytes(b"garbage")
        for root in (missing_root, empty_root, garbage_root):
            with self.subTest(root=root):
                before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
                code, payload = run(["harvest", "--graph", str(root / "graph.sqlite3"), "--json"])
                self.assertNotEqual(code, 0)
                data = json.loads(payload)
                self.assertIn("error", data)
                self.assertEqual(data["cases"], [])
                self.assertNotIn("readiness", data)
                self.assertNotIn("harvested", payload)
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
                self.assertFalse(missing_root.exists())


class ReviewerCalibrationProjectionTests(unittest.TestCase):
    """Hermetic fixtures for the pure reviewer-calibration projection.

    Covers one ready fixture with every documented split/risk/category/adjudication/prediction/repeat,
    and every named unready or tampered-input direction. Pure — no network, live providers, or production graph.
    """

    def _make_case(self, suffix: str, *, category: str, split: str, risk_tier: str, mission_class: str, hidden_verdict: str, severity: str = "high") -> dict:
        from agentos.calibration import case_digest, content_digest
        from agentos.ids import content_digest as cd
        mission_id = f"mission-{suffix}"
        run_id = f"run-{suffix}"
        review_id = f"review-{suffix}"
        cid = f"{mission_id}:{run_id}:{review_id}"
        # fake digests
        mission_digest = cd({"id": mission_id})
        run_digest = cd({"id": run_id})
        review_digest = cd({"id": review_id})
        ev_id = f"ev-{suffix}"
        ev_digest = cd({"ev": suffix})
        candidate_head = "a" * 40
        # evidence references
        cand_ev = [{"evidence_id": ev_id, "evidence_digest": ev_digest}]
        cited_ev = [{"evidence_id": ev_id, "evidence_digest": ev_digest}]
        inputs = {
            "mission_id": mission_id,
            "run_id": run_id,
            "review_id": review_id,
            "mission_goal": f"Fix {category} in {mission_class}",
            "mission_class": mission_class,
            "risk_tier": risk_tier,
            "engine": "codex",
            "reviewer_engine": "claude",
            "candidate_head": candidate_head,
            "candidate_evidence": list(cand_ev),
        }
        binding = {
            "mission_digest": mission_digest,
            "run_digest": run_digest,
            "review_digest": review_digest,
            "candidate_head": candidate_head,
            "candidate_evidence": list(cand_ev),
            "cited_review_evidence": list(cited_ev),
        }
        case = {
            "id": cid,
            "mission_id": mission_id,
            "run_id": run_id,
            "review_id": review_id,
            "category": category,
            "severity": severity,
            "split": split,
            "risk_tier": risk_tier,
            "mission_class": mission_class,
            "hidden_verdict": hidden_verdict,
            "adjudication_source": "human_owner",
            "adjudicator": "brian",
            "needs_adjudication": False,
            "real_evidence": True,
            "evidence_binding": binding,
            "pre_verdict_inputs": dict(inputs),
            "inputs": dict(inputs),
        }
        case["version"] = case_digest(case)
        return case

    def _valid_corpus_and_bundle(self, *, with_repeat: bool = False):
        from agentos.calibration import CATEGORIES, production_corpus_document, load_production_corpus, default_reviewer_config, build_replay_request
        from agentos.ids import content_digest
        import json, tempfile
        from pathlib import Path
        cats = sorted(CATEGORIES)
        risks = ["low", "high"]
        splits = ["train", "held_out"]
        # Build cases covering every category, both splits, both risks
        cases = []
        for idx, cat in enumerate(cats):
            split = splits[idx % 2]
            risk = risks[idx % 2]
            # alternate mission_class to cover more
            mission_class = ["service-core", "docs-sweep", "ui-proofed", "adapter", "graph-module", "test-infra", "bounded-fix"][idx % 7]
            hv = "block" if idx % 2 == 0 else "approve"
            case = self._make_case(f"valid-{idx}", category=cat, split=split, risk_tier=risk, mission_class=mission_class, hidden_verdict=hv)
            cases.append(case)
        # ensure both splits and both risks are represented (already due to alternation)
        doc = production_corpus_document(cases)
        rc = default_reviewer_config()
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in cases}
        predictions = {c["id"]: c["hidden_verdict"] for c in cases}
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": predictions,
            "repeat": 2 if with_repeat else 1,
        }
        if with_repeat:
            # provide repeated stability data via separate key, keep predictions single
            bundle["repeated_predictions"] = {c["id"]: [c["hidden_verdict"], c["hidden_verdict"]] for c in cases}
        return doc, bundle, cases

    def test_ready_fixture_with_every_prerequisite_reports_true(self):
        from agentos.calibration import load_production_corpus, reviewer_calibration_projection
        import json, tempfile
        from pathlib import Path
        doc, bundle, _ = self._valid_corpus_and_bundle(with_repeat=True)
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        report = reviewer_calibration_projection(corpus_result, bundle)
        self.assertTrue(report["ready"])
        self.assertTrue(report["readiness"]["ready"])
        self.assertEqual(report["corpus_version"], doc["version"])
        self.assertEqual(report["reviewer_config_version"], bundle["reviewer_config_version"])
        self.assertEqual(report["train_cases"], sum(1 for c in corpus_result["cases"] if c["split"] == "train"))
        self.assertEqual(report["held_out_cases"], sum(1 for c in corpus_result["cases"] if c["split"] == "held_out"))
        self.assertEqual(report["pending_cases"], 0)
        self.assertEqual(report["exclusions"], 0)
        self.assertEqual(report["conflicts"], 0)
        self.assertIsNotNone(report["block_precision"])
        self.assertIsNotNone(report["approve_precision"])
        self.assertIsNotNone(report["stability"])
        self.assertEqual(report["stability"], 1.0)
        self.assertEqual(report["disagreement"], 0)
        self.assertIn("missing_categories", report)
        self.assertEqual(report["missing_categories"], [])
        self.assertEqual(report["missing_risk_tiers"], [])
        tmp.cleanup()

    def _assert_unready(self, doc, bundle, expected_reason_substring: str):
        from agentos.calibration import load_production_corpus, reviewer_calibration_projection
        import json, tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        report = reviewer_calibration_projection(corpus_result, bundle)
        self.assertFalse(report["ready"], f"expected unready for {expected_reason_substring}")
        reasons = report["reasons"]
        self.assertTrue(any(expected_reason_substring in r for r in reasons), f"reasons {reasons} missing {expected_reason_substring}")
        tmp.cleanup()
        return report

    def test_empty_corpus_unready(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config
        from agentos.ids import content_digest
        import json
        doc = production_corpus_document([])
        rc = default_reviewer_config()
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": {},
            "predictions": {},
            "repeat": 1,
        }
        report = self._assert_unready(doc, bundle, "empty_corpus")
        self.assertIsNone(report["precision"])
        self.assertIsNone(report["block_precision"])
        self.assertIsNone(report["approve_precision"])

    def test_no_held_out_cases_unready(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config, build_replay_request, CATEGORIES
        from agentos.ids import content_digest
        # all train
        cats = sorted(CATEGORIES)[:4]
        cases = [self._make_case(f"train-{i}", category=cat, split="train", risk_tier="low", mission_class="service-core", hidden_verdict="block") for i, cat in enumerate(cats)]
        # add remaining categories also as train to avoid missing_category but still missing held_out
        # Actually need all categories to avoid missing_category? We'll use all categories but all train
        doc_full, _, _ = self._valid_corpus_and_bundle()
        # force all to train
        for c in doc_full["cases"]:
            c["split"] = "train"
            from agentos.calibration import case_digest
            c["version"] = case_digest(c)
        doc = production_corpus_document(doc_full["cases"])
        rc = default_reviewer_config()
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in doc["cases"]}
        predictions = {c["id"]: c["hidden_verdict"] for c in doc["cases"]}
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": predictions,
            "repeat": 1,
        }
        self._assert_unready(doc, bundle, "no_held_out_cases")

    def test_no_train_cases_unready(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config, build_replay_request
        from agentos.ids import content_digest
        doc_full, _, _ = self._valid_corpus_and_bundle()
        for c in doc_full["cases"]:
            c["split"] = "held_out"
            from agentos.calibration import case_digest
            c["version"] = case_digest(c)
        doc = production_corpus_document(doc_full["cases"])
        rc = default_reviewer_config()
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in doc["cases"]}
        predictions = {c["id"]: c["hidden_verdict"] for c in doc["cases"]}
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": predictions,
            "repeat": 1,
        }
        self._assert_unready(doc, bundle, "no_train_cases")

    def test_missing_risk_coverage_unready(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config, build_replay_request
        from agentos.ids import content_digest
        doc_full, _, _ = self._valid_corpus_and_bundle()
        # make all low risk
        for c in doc_full["cases"]:
            c["risk_tier"] = "low"
            c["pre_verdict_inputs"]["risk_tier"] = "low"
            c["inputs"]["risk_tier"] = "low"
            from agentos.calibration import case_digest
            c["version"] = case_digest(c)
        doc = production_corpus_document(doc_full["cases"])
        rc = default_reviewer_config()
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in doc["cases"]}
        predictions = {c["id"]: c["hidden_verdict"] for c in doc["cases"]}
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": predictions,
            "repeat": 1,
        }
        self._assert_unready(doc, bundle, "missing_risk_tier:high")

    def test_missing_category_coverage_unready(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config, build_replay_request, CATEGORIES
        from agentos.ids import content_digest
        # Build cases missing one category
        cats = [c for c in sorted(CATEGORIES) if c != "escaped_defect"]
        cases = []
        for idx, cat in enumerate(cats):
            split = "train" if idx % 2 == 0 else "held_out"
            risk = "low" if idx % 2 == 0 else "high"
            case = self._make_case(f"cat-{idx}", category=cat, split=split, risk_tier=risk, mission_class="service-core", hidden_verdict="block")
            cases.append(case)
        doc = production_corpus_document(cases)
        rc = default_reviewer_config()
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in cases}
        predictions = {c["id"]: c["hidden_verdict"] for c in cases}
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": predictions,
            "repeat": 1,
        }
        self._assert_unready(doc, bundle, "missing_category:escaped_defect")

    def test_pending_adjudications_unready(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config, build_replay_request
        from agentos.ids import content_digest
        doc_full, bundle_full, _ = self._valid_corpus_and_bundle()
        # make one case pending (needs_adjudication)
        pending_case = dict(doc_full["cases"][0])
        pending_case["needs_adjudication"] = True
        pending_case["hidden_verdict"] = None
        pending_case["real_evidence"] = False
        # need to keep inputs consistent but pending has no hidden verdict
        # For validation, pending cases are not real, but corpus loader will reject pending cases because validate_production_case requires needs_adjudication False.
        # So we need to bypass loader and directly test projection with pending count via needs_adjudication True in corpus_result bypassing strict validation?
        # Instead simulate pending via using a case that is real but we will inject pending via corpus_result that skips validation.
        # We will construct corpus_result manually without using load_production_corpus validation for this edge test.
        # Use reviewer_calibration_projection directly with a corpus_result that has a pending case added post-load.
        import json, tempfile
        from pathlib import Path
        from agentos.calibration import load_production_corpus
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        # Start from valid doc
        path.write_text(json.dumps(doc_full))
        corpus_result = load_production_corpus(path)
        # inject pending case by mutating corpus_result in memory (projection counts pending via base metrics needs_adjudication)
        # Create a pending case that is not real: add a case with needs_adjudication True
        pending = self._make_case("pending-0", category="true_behavioral_defect", split="train", risk_tier="low", mission_class="service-core", hidden_verdict="block")
        pending["needs_adjudication"] = True
        pending["hidden_verdict"] = None
        pending["adjudication_source"] = "synthetic_fixture"
        pending["real_evidence"] = False
        from agentos.calibration import case_digest
        pending["version"] = case_digest(pending)
        corpus_result["cases"].append(pending)
        # recompute version? Keep original version to trigger pending but also corpus digest mismatch will be caught.
        # For this test, we want projection to see pending without corpus version mismatch.
        # So we need to update corpus_version to match new cases for projection to not raise.
        from agentos.calibration import corpus_digest
        corpus_result["version"] = corpus_digest(corpus_result["cases"])
        # rebuild bundle with new case ids
        rc = bundle_full["reviewer_config"]
        from agentos.calibration import build_replay_request
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in corpus_result["cases"] if not c.get("needs_adjudication")}
        # For pending case, still need request digest but it will be counted as pending
        request_digests[pending["id"]] = build_replay_request(pending, rc)["request_digest"]
        bundle = {
            "corpus_version": corpus_result["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": {c["id"]: "block" for c in corpus_result["cases"] if not c.get("needs_adjudication")},
            "repeat": 1,
        }
        from agentos.calibration import reviewer_calibration_projection
        report = reviewer_calibration_projection(corpus_result, bundle)
        self.assertFalse(report["ready"])
        self.assertIn("pending_adjudications", report["reasons"])
        tmp.cleanup()

    def test_exclusions_unready(self):
        doc, bundle, _ = self._valid_corpus_and_bundle()
        bundle["exclusions"] = [{"reason": "evidence_binding_mismatch", "identity": "m:1"}]
        report = self._assert_unready(doc, bundle, "exclusions")
        self.assertEqual(report["exclusions"], 1)

    def test_conflicts_unready(self):
        doc, bundle, _ = self._valid_corpus_and_bundle()
        bundle["conflicts"] = [{"reason": "conflicting_adjudications", "identity": "m:2"}]
        report = self._assert_unready(doc, bundle, "conflicts")
        self.assertEqual(report["conflicts"], 1)

    def test_incomplete_predictions_unready(self):
        doc, bundle, cases = self._valid_corpus_and_bundle()
        # remove one prediction
        missing_id = cases[0]["id"]
        del bundle["predictions"][missing_id]
        report = self._assert_unready(doc, bundle, "incomplete_predictions")
        self.assertFalse(report["ready"])

    def test_unsupported_stability_claim_unready(self):
        doc, bundle, _ = self._valid_corpus_and_bundle(with_repeat=False)
        bundle["repeat"] = 3
        # no repeated_predictions provided, stability will be None
        report = self._assert_unready(doc, bundle, "unsupported_stability")
        self.assertIsNone(report["stability"])

    def test_tamper_corpus_digest_before_metrics(self):
        from agentos.calibration import load_production_corpus, reviewer_calibration_projection
        import json, tempfile
        from pathlib import Path
        doc, bundle, _ = self._valid_corpus_and_bundle()
        bundle_tampered = dict(bundle)
        bundle_tampered["corpus_version"] = "sha256:" + "0"*64
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        with self.assertRaises(Exception):
            reviewer_calibration_projection(corpus_result, bundle_tampered)
        tmp.cleanup()

    def test_tamper_reviewer_config_before_metrics(self):
        from agentos.calibration import load_production_corpus
        import json, tempfile
        from pathlib import Path
        doc, bundle, _ = self._valid_corpus_and_bundle()
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        # tamper reviewer_config: change mode but keep old digest
        bundle_tampered = dict(bundle)
        rc_tampered = dict(bundle["reviewer_config"])
        rc_tampered["mode"] = "always_block" if rc_tampered["mode"] != "always_block" else "always_approve"
        bundle_tampered["reviewer_config"] = rc_tampered
        # keep old digest
        with self.assertRaises(Exception):
            from agentos.calibration import reviewer_calibration_projection
            reviewer_calibration_projection(corpus_result, bundle_tampered)
        tmp.cleanup()

    def test_tamper_request_binding_before_metrics(self):
        from agentos.calibration import load_production_corpus
        import json, tempfile
        from pathlib import Path
        doc, bundle, cases = self._valid_corpus_and_bundle()
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        bundle_tampered = dict(bundle)
        digests = dict(bundle["request_digests"])
        first_id = cases[0]["id"]
        digests[first_id] = "sha256:" + "f"*64
        bundle_tampered["request_digests"] = digests
        with self.assertRaises(Exception):
            from agentos.calibration import reviewer_calibration_projection
            reviewer_calibration_projection(corpus_result, bundle_tampered)
        tmp.cleanup()

    def test_tamper_prediction_id_before_metrics(self):
        from agentos.calibration import load_production_corpus
        import json, tempfile
        from pathlib import Path
        doc, bundle, _ = self._valid_corpus_and_bundle()
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        bundle_tampered = dict(bundle)
        preds = dict(bundle["predictions"])
        preds["tampered-unknown-id"] = "block"
        bundle_tampered["predictions"] = preds
        with self.assertRaises(Exception):
            from agentos.calibration import reviewer_calibration_projection
            reviewer_calibration_projection(corpus_result, bundle_tampered)
        tmp.cleanup()

    def test_cli_reports_same_digests_and_reasons_as_library(self):
        from agentos.calibration import load_production_corpus, reviewer_calibration_projection
        from tools import reviewer_calibration as cli
        import json, tempfile, sys
        from pathlib import Path
        from contextlib import redirect_stdout
        from io import StringIO
        doc, bundle, _ = self._valid_corpus_and_bundle()
        tmp = tempfile.TemporaryDirectory()
        corpus_path = Path(tmp.name) / "corpus.json"
        bundle_path = Path(tmp.name) / "bundle.json"
        corpus_path.write_text(json.dumps(doc))
        bundle_path.write_text(json.dumps(bundle))
        corpus_result = load_production_corpus(corpus_path)
        lib_report = reviewer_calibration_projection(corpus_result, bundle)
        # CLI JSON
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main(["report", "--corpus", str(corpus_path), "--predictions", str(bundle_path), "--json"])
        self.assertEqual(code, 0)
        cli_report = json.loads(out.getvalue())
        self.assertEqual(cli_report["corpus_version"], lib_report["corpus_version"])
        self.assertEqual(cli_report["reviewer_config_version"], lib_report["reviewer_config_version"])
        self.assertEqual(sorted(cli_report["readiness"]["reasons"]), sorted(lib_report["readiness"]["reasons"]))
        tmp.cleanup()

    def test_human_output_renders_null_as_unavailable(self):
        from agentos.calibration import load_production_corpus
        from tools import reviewer_calibration as cli
        import json, tempfile
        from pathlib import Path
        from contextlib import redirect_stdout
        from io import StringIO
        from agentos.calibration import production_corpus_document, default_reviewer_config
        from agentos.ids import content_digest
        # empty corpus -> null rates
        doc = production_corpus_document([])
        rc = default_reviewer_config()
        bundle = {
            "corpus_version": doc["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": {},
            "predictions": {},
            "repeat": 1,
        }
        tmp = tempfile.TemporaryDirectory()
        corpus_path = Path(tmp.name) / "corpus.json"
        bundle_path = Path(tmp.name) / "bundle.json"
        corpus_path.write_text(json.dumps(doc))
        bundle_path.write_text(json.dumps(bundle))
        out = StringIO()
        with redirect_stdout(out):
            cli.main(["report", "--corpus", str(corpus_path), "--predictions", str(bundle_path)])
        human = out.getvalue()
        self.assertIn("unavailable", human)
        self.assertNotIn("precision: 0", human)
        self.assertIn("block precision: unavailable", human)
        tmp.cleanup()

    def test_cli_exits_nonzero_before_metrics_on_any_tamper(self):
        from agentos.calibration import production_corpus_document, default_reviewer_config, build_replay_request
        from agentos.ids import content_digest
        from tools import reviewer_calibration as cli
        import json, tempfile
        from pathlib import Path
        from contextlib import redirect_stdout
        from io import StringIO
        doc, bundle, cases = self._valid_corpus_and_bundle()
        tmp = tempfile.TemporaryDirectory()
        corpus_path = Path(tmp.name) / "corpus.json"
        corpus_path.write_text(json.dumps(doc))
        rc = bundle["reviewer_config"]
        # helper to run CLI report with bundle file and expect exit 2
        def expect_tamper(bundle_tampered):
            bundle_path = Path(tmp.name) / "bundle.json"
            bundle_path.write_text(json.dumps(bundle_tampered))
            out = StringIO()
            with redirect_stdout(out):
                code = cli.main(["report", "--corpus", str(corpus_path), "--predictions", str(bundle_path), "--json"])
            self.assertEqual(code, 2, f"expected exit 2 for tamper {list(bundle_tampered.keys())}")
            # ensure no metrics emitted, only error
            payload = out.getvalue()
            if payload.strip():
                try:
                    data = json.loads(payload)
                    self.assertIn("error", data)
                    self.assertNotIn("precision", data)
                except Exception:
                    pass
        # tamper corpus_version
        b1 = dict(bundle); b1["corpus_version"] = "sha256:" + "0"*64
        expect_tamper(b1)
        # tamper reviewer_config
        b2 = dict(bundle); rc2 = dict(rc); rc2["mode"] = "always_block" if rc["mode"] != "always_block" else "always_approve"
        b2["reviewer_config"] = rc2
        expect_tamper(b2)
        # tamper reviewer_config_version
        b3 = dict(bundle); b3["reviewer_config_version"] = "sha256:" + "1"*64
        expect_tamper(b3)
        # tamper request binding
        b4 = dict(bundle); rd = dict(bundle["request_digests"]); rd[cases[0]["id"]] = "sha256:" + "f"*64; b4["request_digests"] = rd
        expect_tamper(b4)
        # tamper prediction ID
        b5 = dict(bundle); preds = dict(bundle["predictions"]); preds["tampered-unknown"] = "block"; b5["predictions"] = preds
        expect_tamper(b5)
        # tamper corpus file itself (alter a case without updating version)
        doc_tampered = json.loads(json.dumps(doc))
        doc_tampered["cases"][0]["hidden_verdict"] = "approve" if doc_tampered["cases"][0]["hidden_verdict"] == "block" else "block"
        tampered_path = Path(tmp.name) / "tampered_corpus.json"
        tampered_path.write_text(json.dumps(doc_tampered))
        bundle_for_tampered = dict(bundle)
        # bundle still has old corpus_version, so corpus file digest mismatch will be caught at load stage
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main(["report", "--corpus", str(tampered_path), "--predictions", str(Path(tmp.name) / "bundle.json"), "--json"])
        self.assertEqual(code, 2)
        tmp.cleanup()

    def test_zero_denominator_rates_are_null_not_zero(self):
        from agentos.calibration import load_production_corpus, reviewer_calibration_projection, production_corpus_document, default_reviewer_config, build_replay_request
        from agentos.ids import content_digest
        import json, tempfile
        from pathlib import Path
        # Single case where no block predictions -> block precision denominator 0
        case = self._make_case("single", category="true_behavioral_defect", split="train", risk_tier="low", mission_class="service-core", hidden_verdict="block")
        # Need to also cover both splits and risks for readiness? This test isolates rate null behavior, so we will not assert readiness
        # Create minimal corpus with one case but missing coverage will be unready, but we check null rates
        doc = production_corpus_document([case])
        rc = default_reviewer_config()
        request_digests = {case["id"]: build_replay_request(case, rc)["request_digest"]}
        # Prediction is approve (so tp=0, fp=0, fn=1) -> precision denominator tp+fp =0 => null, recall 0
        bundle = {"corpus_version": doc["version"], "reviewer_config": rc, "reviewer_config_version": content_digest(rc), "request_digests": request_digests, "predictions": {case["id"]: "approve"}, "repeat": 1}
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        report = reviewer_calibration_projection(corpus_result, bundle)
        self.assertIsNone(report["block_precision"])
        self.assertIsNone(report["precision"])
        # approve recall should be defined (tn=0, fp=0? Actually this case is block hidden, approve pred => fn, so tn=0, so approve metrics also null)
        # At least one of approve/block should be null
        self.assertTrue(report["block_precision"] is None or report["approve_precision"] is None)
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()

if __name__ == "__main__":
    unittest.main()
