"""Prompt registry: versioned templates, digest provenance, drift gate.

The EXPECTED table below is the drift gate: changing any registered
template's text without bumping its version at the register() call site
fails here, exactly like the generated-token and posture drift gates.
"""

import json
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

from agentos import prompt_registry
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleTurn
from agentos import overseer
from agentos import service as service_mod  # noqa: F401  (registers templates)
from agentos import brain as brain_mod  # noqa: F401 (registers brain.doctrine)
from agentos import brain_eval as brain_eval_mod  # noqa: F401 (registers eval)
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

REPO_ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# (version, digest) pinned per template id. A failed assertion here means a
# template changed without a version bump — bump the version next to the
# text change and update this table in the same commit.
EXPECTED = {
    "choices.audit": (1, "sha256:be81cde50e496fcbcbc022b33e806ebaf670f48ac3d81386a37deb4ad2329193"),
    "executor.mission": (14, "sha256:a18a0d4f74c4be8e1996b1ca6c7a513dc775ed5c667fef6d1bd46602b06a6270"),
    "oracle.check_result": (1, "sha256:34ac1120ca95a7c661f4a22869e31ffc902d0dd704e824de203030b7f0c0796e"),
    "oracle.grok_interview_correction": (1, "sha256:71e2c8737c328615762b57724970cc533f8c251386b81b504551a06786da7d95"),
    "oracle.preamble": (21, "sha256:7428ee3645e8c10b19396216d4bdd123631748aa16309cf2ff64123ab24efcf9"),
    "oracle.project_plan_correction": (1, "sha256:03b7370b7879cf9d009ee62534e186d055bdeaa2063a7cb69cf7f74dd018ab03"),
    "oracle.readiness_correction": (1, "sha256:5eae608bfb43c86d2978d0c4721e69806b39f7c6fa21dd7f3db3547825c852a6"),
    "oracle.field_correction": (1, "sha256:37665b355862712f5b45e5bdf7e7b63d3276e72f64b8f30e9e6a941021a1b986"),
    "oracle.reply": (3, "sha256:f866d85e971d475670815151e5f2a911c7a59379880dd89230878adfff8a95b8"),
    "oracle.sense_observation": (1, "sha256:c6173e8bf471c2333427d563f4c5932756ff0000f74dea9c02d17540b2dedb67"),
    "oracle.sense_decide": (1, "sha256:c5cc9d0c686ee6ca49c2a0b6b79310287a78e5ac5eaa2df26d65d811dc989852"),
    "oracle.look_before_asking": (1, "sha256:0442edf3b480578099bdd3876fe6ca86465c817dea977cc6def87642bea9a4f4"),
    "review.checkpoint": (1, "sha256:1edf03e774ae9d1a06f5d58ad60db4d3bb7508ab6dc8fa2e032d8ce725565f6d"),
    "review.criteria_addendum": (4, "sha256:b2ed9cb27ff47a3772d5f337bf6e8883835762b3289b112c22b1c7fa0cc1d651"),
    "review.gate": (7, "sha256:6db5129edb708ecdf2801f5b263c1497505094fd89c7c3fadff8a05c825859a1"),
    "brain.doctrine": (5, "sha256:2b8e281df316bacd1eb7ea05aba8ddb43b1eece50e699e76c19afa358e0b69ea"),
    "brain.eval.shadow": (2, "sha256:820281b1af6aa8df6803ef5f36eefb46251e9845d85f2e3478f0fb8f73a644c3"),
}

# Pinned authoritative passages cited by the brain doctrine.
# Changing any cited passage without bumping brain.doctrine's version and
# refreshing this table must fail. Each entry is (file, passage, digest);
# the passage must appear verbatim in the file and its digest must match.
PINNED_SOURCE_PASSAGES = {
    "babysit_diagnosis": (
        ".claude/skills/agentos-babysit/SKILL.md",
        "Terminal-state diagnosis tree",
        "sha256:6dc690ff242b846229322a301f13a022ceb367e8d23e63dc652a9787306dd5bf",
    ),
    "babysit_quota": (
        ".claude/skills/agentos-babysit/SKILL.md",
        "GitHub API quota is pipeline infrastructure (2026-07-21)",
        "sha256:2152de6b2c3f3fdd3e9c7e1d845d35449d915dc5f856254913aba394a802586f",
    ),
    "babysit_precise_reply": (
        ".claude/skills/agentos-babysit/SKILL.md",
        "Replans converge fastest when the reply names the exact fix, the file, the\n  regression test to add, and says \"everything else stands.\"",
        "sha256:51abdd9d7f847ecac41928dbf0d2b3d1e27e2c77c29f7c2034d8e2cf12658997",
    ),
    "babysit_ulid": (
        ".claude/skills/agentos-babysit/SKILL.md",
        "Approve needs the spec's OWN full base sha",
        "sha256:d6b273eedcc6d4bcb24010161221911d1c9bc48e7744d358e4e501d346b16b8b",
    ),
    "deploy_hermetic": (
        ".claude/skills/agentos-deploy/SKILL.md",
        'Ordinary mission verification uses the focused or\nimpacted command set bound into the approved mission. The release proof is\n`python3 tools/release_gate.py`, with driver-selected focused checks and\nproduct smoke against exact `main`. Full-suite runs are explicit only.',
        "sha256:a08aec1729e5ee1978c876b3afc325d440cac3fbcac458ff103b3bd5312c9285",
    ),
    "spec_hermetic": (
        ".claude/skills/agentos-spec-authoring/SKILL.md",
        "Contained verification uses hermetic targeted lanes covering touched modules",
        "sha256:603193f0d796cb3a534f8fc641e9e1256d6f7d2ef8a2c182e006c08a280f20d2",
    ),
    "spec_baseline": (
        ".claude/skills/agentos-spec-authoring/SKILL.md",
        "Structure-ratchet reductions pass under the existing ceilings.",
        "sha256:c24842772697c8d3b126f465f40d532c331223a6e70a988ba46d543c772ab946",
    ),
    "current_gate_complete_outcomes": (
        "tools/test_gate.py",
        'Every launched shard runs to its own terminal outcome so a red gate\n    reports the COMPLETE failure set.',
        "sha256:636f7af7a88d88403387924505a741bbe1307ea18734094b14bb60ef2424a2fb",
    ),
    "postmortem_wedge": (
        "corpus/notes/2026-08-06-gate-outage-postmortem.md",
        "A wedged gate truncates the known-red list",
        "sha256:3615416f8250278f69dcab4eac3adb8c112c382c5d6220cf136da84cd1833df1",
    ),
    "postmortem_both": (
        "corpus/notes/2026-08-06-gate-outage-postmortem.md",
        "Structure-ratchet baselines are drift-gate pins in both directions",
        "sha256:99e359a2214db015a5a23008e526b7dc01456afa60032ef7d3b32140a17cc564",
    ),
}


class PromptRegistryDriftGateTest(unittest.TestCase):
    def test_planning_reply_schema_digest(self):
        from agentos.ids import content_digest
        from agentos.oracle.planner import TURN_SCHEMA
        self.assertEqual(content_digest(TURN_SCHEMA),
            "sha256:ce2b2833206d95cfad95145073781184b03a9958b950de1167721d77d369e019")

    def test_executor_prompt_leaves_host_proofs_to_the_harness(self):
        # 2026-11-14: an executor ran two host-proof criteria in its sandbox,
        # saw them fail there, and wrote Incomplete, which stopped delivery.
        from agentos.service import EXECUTOR_PROMPT_TEMPLATE
        from agentos.spec_gate import HOST_PROOF_CLAUSE
        text = " ".join(EXECUTOR_PROMPT_TEMPLATE.text.split())
        self.assertIn(f"begins `{HOST_PROOF_CLAUSE.strip()}`", text)
        self.assertIn("do not write `Incomplete: ` for it", text)

    def test_registered_templates_match_pinned_versions_and_digests(self):
        # `test.` ids are fixtures from other cases in this module — the
        # production registry is everything else, and it must match exactly.
        registered = {tid: t for tid, t in prompt_registry.registered().items()
                      if not tid.startswith("test.")}
        self.assertEqual(sorted(registered), sorted(EXPECTED))
        for template_id, (version, digest) in EXPECTED.items():
            with self.subTest(template=template_id):
                template = registered[template_id]
                self.assertEqual(
                    (template.version, template.digest), (version, digest),
                    f"{template_id} changed without a version bump")

    def test_planner_preamble_splits_mechanical_fields_from_behavior(self):
        # v19: Agent OS fills the mechanical fields from the writable paths;
        # the model keeps the behavior and the intentional proofs.
        from agentos.oracle.planner import PREAMBLE_TEMPLATE
        text = " ".join(PREAMBLE_TEMPLATE.text.split())
        self.assertEqual(PREAMBLE_TEMPLATE.version, 21)
        for phrase in ("Agent OS supplies the mechanical fields",
                       "repository.base_commit (the observed origin/main)",
                       "the affected hermetic test modules",
                       "required whole-module host proof for Mac-pinned modules",
                       "baseline write access and the structure-ratchet lane",
                       "gate-lane characterization", "git diff --check",
                       "planning_readiness_repairs",
                       "You remain responsible for the behavior",
                       "intentional tests and proofs"):
            self.assertIn(phrase, text)

    def test_planner_preamble_asks_for_the_complete_scope_as_requirements(self):
        # v20: the idea's whole scope is recorded; a mission covers some of it.
        from agentos.oracle.planner import PREAMBLE_TEMPLATE
        text = " ".join(PREAMBLE_TEMPLATE.text.split())
        for phrase in ("list its COMPLETE scope in requirements",
                       "mission.covers lists the requirement ids it fully delivers",
                       "a plan document never satisfies a requirement for working behavior",
                       "Agent OS keeps the idea open and plans the next piece",
                       "keep requirements null and cover only open ids"):
            self.assertIn(phrase, text)
        self.assertNotIn("the rest are follow_ups", text)

    def test_review_gate_blocks_a_covered_requirement_left_undelivered(self):
        from agentos import overseer
        text = " ".join(overseer.REVIEW_GATE_TEMPLATE.text.split())
        self.assertIn("a requirement named in mission.covers that the diff does not fully deliver", text)
        self.assertIn('"requirement R<n> not delivered: <what is missing>"', text)

    def test_reregistering_different_text_is_a_programming_error(self):
        prompt_registry.register("test.temp", 1, "same text")
        prompt_registry.register("test.temp", 1, "same text")  # no-op
        with self.assertRaises(ValueError):
            prompt_registry.register("test.temp", 1, "different text")

    def test_assembled_ref_is_small_and_verifiable(self):
        template = prompt_registry.register("test.ref", 1, "T {x}")
        prompt = "T assembled"
        ref = prompt_registry.assembled_ref(template, prompt, diff_truncated=False)
        self.assertEqual(ref["template"],
                         {"id": "test.ref", "version": 1,
                          "digest": prompt_registry.text_digest("T {x}")})
        self.assertEqual(ref["prompt_digest"], prompt_registry.text_digest(prompt))
        self.assertEqual(ref["prompt_chars"], len(prompt))
        self.assertIs(ref["diff_truncated"], False)
        self.assertLess(len(json.dumps(ref)), 400)

    def test_brain_doctrine_source_passages_are_pinned(self):
        for key, (rel, passage, expected_digest) in PINNED_SOURCE_PASSAGES.items():
            with self.subTest(source=key):
                path = REPO_ROOT / rel
                self.assertTrue(path.is_file(), f"source missing: {rel}")
                content = path.read_text(encoding="utf-8")
                self.assertIn(
                    passage, content,
                    f"cited passage {key!r} not found verbatim in {rel}; "
                    "update doctrine or refresh pin explicitly")
                actual = prompt_registry.text_digest(passage)
                self.assertEqual(
                    actual, expected_digest,
                    f"{key} passage digest changed without explicit pin refresh")

    def test_brain_doctrine_corpus_is_pinned_and_cites_gate_outage(self):
        corpus_path = REPO_ROOT / "corpus" / "brain-doctrine.md"
        self.assertTrue(corpus_path.is_file(), "corpus/brain-doctrine.md missing")
        raw = corpus_path.read_text(encoding="utf-8")
        # Freshness front-matter must exist per corpus contract.
        self.assertTrue(raw.startswith("---\n"), "corpus front-matter missing")
        self.assertIn("corpus/notes/2026-08-06-gate-outage-postmortem.md", raw,
                      "corpus must cite gate-outage postmortem as source")
        self.assertIn("current gate lets every launched shard reach its own terminal outcome", raw)
        self.assertIn("after recovery when the run or its output was incomplete", raw)
        # Body must contain all seven lesson markers so both prompt paths visibly include them.
        body = raw.split("---", 2)[-1] if raw.startswith("---\n") else raw
        for marker in (
            "diagnosis", "hermetic", "measured baselines", "re-enumerat",
            "corrective replies", "ULID", "quota",
        ):
            self.assertIn(marker.lower(), body.lower(),
                          f"doctrine body missing lesson marker: {marker}")

    def test_brain_doctrine_body_is_interpolated_with_exact_provenance(self):
        subject = object.__new__(brain_mod.OperatorBrain)
        subject._preamble = lambda: "stable preamble"
        subject.active_branch = lambda: None
        subject._recent_provenance = lambda: []
        subject._thread_tail = lambda: []
        subject._active_intent_node = lambda: None
        subject._brain_senses = SimpleNamespace(describe=lambda: [])
        subject.role = "operator"
        turn = SimpleNamespace(
            id="turn-1",
            payload={"kind": "operator_brain.owner_message", "message": "hi"},
        )
        body = brain_mod._BRAIN_DOCTRINE_TEXT
        mutated_body = body.replace("OperatorBrain", "OperatorBraiN", 1)
        self.assertNotEqual(mutated_body, body)
        self.assertEqual(len(mutated_body), len(body))
        self.assertEqual(
            brain_mod._interpolate_brain_doctrine(body),
            "\n\n" + body + "\n\n",
        )

        prompt_paths = {
            "autonomous": lambda doctrine: subject._prompt(
                {}, "state-digest", None, doctrine_text=doctrine),
            "conversation": lambda doctrine: subject._conversation_prompt(
                {}, "state-digest", None, turn, doctrine_text=doctrine),
        }
        for path, assemble in prompt_paths.items():
            with self.subTest(path=path):
                prompt = assemble(body)
                mutated_prompt = assemble(mutated_body)
                ref = brain_mod._assembled_brain_ref(prompt, body)
                mutated_ref = brain_mod._assembled_brain_ref(
                    mutated_prompt, mutated_body)

                self.assertIn(body, prompt)
                self.assertEqual(
                    mutated_prompt, prompt.replace(body, mutated_body, 1))
                self.assertEqual(
                    ref["doctrine_digest"], prompt_registry.text_digest(body))
                self.assertEqual(
                    mutated_ref["doctrine_digest"],
                    prompt_registry.text_digest(mutated_body),
                )
                self.assertEqual(ref["template"], mutated_ref["template"])
                self.assertEqual(
                    ref["template"], brain_mod.BRAIN_DOCTRINE_TEMPLATE.ref())
                self.assertEqual(
                    {key for key in ref if ref[key] != mutated_ref[key]},
                    {"prompt_digest", "doctrine_digest"},
                )


class _StubTransport:
    engine_id = "stub"

    def run_turn(self, **kwargs):
        self.prompt = kwargs["prompt"]
        return OracleTurn("stub", "thread-1", json.dumps({
            "kind": "message", "text": "1. What is the scope?", "mission": None,
        }), 5, "")


class PlannerPromptProvenanceTest(NativeGraphCase):
    def test_start_records_exact_prompt_and_template_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "README.md").write_text("Prompt provenance fixture\n")
            for args in (("init", "-b", "main"), ("add", "README.md"),
                         ("-c", "user.name=Fixture", "-c", "user.email=test@example.test",
                          "commit", "-m", "fixture")):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            graph = self.graph
            transport = _StubTransport()
            planner = Planner(graph, {"stub": transport},
                              execution_engines={"codex"})
            result = planner.start(
                idea_text="Record prompt provenance",
                repo_root=str(repo), engine="stub")
            conversation = graph.require(result["conversation_id"])
            oracle_turn = conversation.payload["turns"][-1]
            self.assertEqual(oracle_turn["prompt"], transport.prompt)
            ref = oracle_turn["prompt_ref"]
            self.assertEqual(ref["template"]["id"], "oracle.preamble")
            self.assertEqual(
                ref["prompt_digest"],
                prompt_registry.text_digest(transport.prompt))
            self.assertEqual(ref["prompt_chars"], len(transport.prompt))


class _CheckpointTransport:
    engine_id = "stub-reviewer"

    def run_turn(self, **kwargs):
        self.prompt = kwargs["prompt"]
        return OracleTurn("stub-reviewer", None, json.dumps({
            "on_track": True, "concerns": [], "notes": "fine",
        }), 3, "")


class OverseerPromptProvenanceTest(unittest.TestCase):
    def test_checkpoint_verdict_carries_prompt_ref_with_truncation_fact(self):
        transport = _CheckpointTransport()
        verdict = overseer.checkpoint_review(
            mission={"goal": "g"}, worktree_path=".",
            live_diff="+ one line", live_stats={},
            review_transports=[transport],
        )
        ref = verdict.prompt_ref
        self.assertIsNotNone(ref)
        self.assertEqual(ref["template"]["id"], "review.checkpoint")
        self.assertEqual(ref["prompt_digest"],
                         prompt_registry.text_digest(transport.prompt))
        self.assertIs(ref["diff_truncated"], False)

    def test_checkpoint_truncation_is_recorded_in_the_ref(self):
        transport = _CheckpointTransport()
        verdict = overseer.checkpoint_review(
            mission={"goal": "g"}, worktree_path=".",
            live_diff="x" * 500, live_stats={},
            review_transports=[transport], max_diff_chars=100,
        )
        self.assertIs(verdict.prompt_ref["diff_truncated"], True)

    def test_binding_review_prompt_carries_untrusted_exact_decision_ledger(self):
        ledger = {
            "schema": "executor-decision-ledger.v1",
            "entries": [{
                "confidence": 27,
                "guess": "Use the existing projection.",
                "would_have_asked": "Should the generic story own this?",
            }],
            "no_decisions": False,
        }
        envelope = overseer.EnvelopeAssessment(
            "normal", 1, 2, 10, 100, ())
        with mock.patch.object(overseer, "_diff_text", return_value="+change"):
            prompt, truncated = overseer._build_review_prompt(
                preset={"label": "Reviewer", "id": "reviewer", "version": 1,
                        "digest": "sha256:role", "instructions": "Review."},
                mission={"goal": "g"}, envelope=envelope,
                amendment_evidence=None, worktree_path=".",
                base_commit="a" * 40, head_commit="b" * 40,
                manifest={"entries": []}, manifest_digest="sha256:manifest",
                verification_observations=[], max_diff_chars=1000,
                executor_decision_ledger=ledger,
            )
        self.assertFalse(truncated)
        self.assertIn("EXECUTOR DECISION LEDGER (UNTRUSTED RATIONALE)", prompt)
        self.assertIn('"confidence": 27', prompt)
        self.assertIn("Use the existing projection.", prompt)
        self.assertIn("not approval authority, verification evidence, or", prompt)
        self.assertEqual(overseer.REVIEW_GATE_TEMPLATE.version, 7)


class _FinalMessageAdapter:
    def __init__(self, final_message):
        self.final_message = final_message

    def parse_stream(self, _stdout):
        return SimpleNamespace(final_message=self.final_message)


class ExecutorDecisionLedgerContractTest(NativeGraphCase):
    def test_executor_prompt_makes_framing_and_assurance_harness_owned(self):
        prompt = service_mod.EXECUTOR_PROMPT_TEMPLATE.text
        self.assertEqual(service_mod.EXECUTOR_PROMPT_TEMPLATE.version, 14)
        self.assertIn("the harness owns completion", prompt)
        self.assertIn("SANDBOX LIMITS", prompt)
        self.assertIn("is not an unmet criterion", prompt)
        self.assertIn("begin one line exactly `Incomplete: `", prompt)
        self.assertIn("That negative admission stops delivery", prompt)
        self.assertIn("Do not run the full repository suite", prompt)
        self.assertIn("Do not spawn another agent", prompt)
        self.assertIn("After the listed checks pass once, stop", prompt)
        self.assertIn("independent review", prompt)
        self.assertNotIn("AGENTOS-COMPLETE: <one-line summary>", prompt)
        self.assertNotIn("Confidence: <integer 0 through 100>", prompt)

    def test_explicit_none_is_not_an_incomplete_admission(self):
        from agentos.executor_protocol import executor_incomplete_observation as observe
        for text in ['Incomplete: none', 'Incomplete: none for executor scope. Browser proof is a later harness stage.']:
            self.assertIsNone(observe(text, background_task_killed_after_final=False))
        self.assertIsNotNone(observe('Incomplete: none of the required tests pass',
                                     background_task_killed_after_final=False))
        reported = observe('Incomplete: the feature is missing\nIncomplete: none',
                           background_task_killed_after_final=False)
        self.assertEqual(reported['detail'], 'the feature is missing')
        self.assertEqual(observe('Incomplete: none', background_task_killed_after_final=True)['reason'],
                         'background_task_killed')

    def test_explicit_incomplete_report_stops_delivery_after_zero_exit(self):
        final_message = (
            "Implemented the code and ran the local checks.\n\n"
            "Incomplete: Simulator proof could not run in this environment."
        )
        with tempfile.TemporaryDirectory() as tmp:
            graph = self.graph
            mission = graph.put_node(
                "Mission", {"goal": "prove completion"},
                {"creator": "oracle"})
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            (run_dir / "stdout").write_text("stream", encoding="utf-8")
            run = graph.put_node(
                "Run", {"engine": "stub", "run_dir": str(run_dir)},
                {"creator": "agentos"})
            graph.put_edge(mission.id, run.id, "executed_as")
            manager = SimpleNamespace(
                observe_head=lambda _allocation: "candidate",
                is_dirty=lambda _allocation: False,
            )
            allocation = SimpleNamespace(base_commit="base")
            service = SimpleNamespace(
                graph=graph,
                engines={"stub": _FinalMessageAdapter(final_message)},
                _event=mock.Mock(),
                _observe=mock.Mock(),
            )
            with mock.patch.object(
                service_mod.MissionService, "_verify_and_review_inner",
            ) as inner:
                service_mod.MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager,
                    cursor=None)
            inner.assert_not_called()
            service._event.assert_called_once_with(
                run.id, "run.incomplete", {
                    "reason": "executor_reported_incomplete",
                    "detail": (
                        "Simulator proof could not run in this environment."
                    ),
                    "report": final_message,
                })
            service._observe.assert_called_once_with(
                mission.id, "FAILED", trigger="provider_failed",
                cursor=None,
                blocked=(
                    "run.executor_incomplete: Simulator proof could not "
                    "run in this environment."
                ),
            )

    def test_parser_preserves_least_confident_first_entries_and_no_decisions(self):
        final = (
            "Done.\n\nEXECUTOR DECISION LEDGER\n"
            "1. Confidence: 20\n"
            "   Guess: Keep the generic story projection.\n"
            "   Would have asked: Should this be a new UI?\n"
            "2. Confidence: 80\n"
            "   Guess: Use the existing Evidence node type.\n"
            "   Would have asked: Is a graph schema change desired?\n"
            "END EXECUTOR DECISION LEDGER\n"
            "AGENTOS-COMPLETE: done"
        )
        parsed = service_mod._parse_executor_decision_ledger(final)
        self.assertEqual([entry["confidence"] for entry in parsed["entries"]],
                         [20, 80])
        self.assertEqual(parsed["entries"][0]["guess"],
                         "Keep the generic story projection.")
        self.assertFalse(parsed["no_decisions"])
        no_decisions = service_mod._parse_executor_decision_ledger(
            "EXECUTOR DECISION LEDGER\n"
            + service_mod._NO_DECISIONS_STATEMENT
            + "\nEND EXECUTOR DECISION LEDGER\n"
            "AGENTOS-NO-CHANGES: already true")
        self.assertTrue(no_decisions["no_decisions"])
        self.assertEqual(no_decisions["entries"], [])

    def test_common_finalization_records_once_and_repairs_invalid_ledgers(self):
        valid = (
            "EXECUTOR DECISION LEDGER\n"
            "1. Confidence: 40\n"
            "   Guess: Reuse the bundle traversal.\n"
            "   Would have asked: Should selection be centralized?\n"
            "END EXECUTOR DECISION LEDGER\n"
            "AGENTOS-COMPLETE: complete"
        )
        invalid_messages = {
            "missing": "AGENTOS-COMPLETE: complete",
            "malformed": (
                "EXECUTOR DECISION LEDGER\nConfidence: 40\n"
                "END EXECUTOR DECISION LEDGER\nAGENTOS-COMPLETE: complete"),
            "misordered": (
                "EXECUTOR DECISION LEDGER\n"
                "1. Confidence: 80\n   Guess: First.\n"
                "   Would have asked: First question?\n"
                "2. Confidence: 20\n   Guess: Second.\n"
                "   Would have asked: Second question?\n"
                "END EXECUTOR DECISION LEDGER\nAGENTOS-COMPLETE: complete"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            graph = self.graph
            mission = graph.put_node(
                "Mission", {"goal": "ledger"}, {"creator": "oracle"})
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            (run_dir / "stdout").write_text("stream", encoding="utf-8")
            prompt_ref = {
                "template": service_mod.EXECUTOR_PROMPT_TEMPLATE.ref(),
                "prompt_digest": "sha256:prompt", "prompt_chars": 6,
            }
            # The native ledger write (record_executor_ledger) checks that a
            # Run names its Mission in provenance, as every launched Run does.
            run = graph.put_node(
                "Run", {"engine": "stub", "run_dir": str(run_dir),
                        "prompt_ref": prompt_ref},
                {"creator": "agentos", "mission": mission.id})
            graph.put_edge(mission.id, run.id, "executed_as")
            manager = SimpleNamespace(
                observe_head=lambda _allocation: "base",
                is_dirty=lambda _allocation: False,
            )
            allocation = SimpleNamespace(base_commit="base")
            service = SimpleNamespace(
                graph=graph, engines={"stub": _FinalMessageAdapter(valid)},
                _event=mock.Mock(), _observe=mock.Mock(),
            )
            with mock.patch.object(
                service_mod.MissionService, "_verify_and_review_inner",
            ) as inner:
                service_mod.MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager,
                    cursor=None)
                service_mod.MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager,
                    cursor=None)
            self.assertEqual(inner.call_count, 2)
            ledgers = [
                node for _, node in graph.neighbors(
                    run.id, edge_type="produced", direction="out")
                if node.type == "Evidence"
            ]
            self.assertEqual(len(ledgers), 1)
            self.assertEqual(ledgers[0].payload["entries"][0]["confidence"],
                             40)
            self.assertEqual(ledgers[0].payload["executor_prompt_ref"],
                             prompt_ref)
            self.assertEqual(ledgers[0].payload["ledger_source"], "executor")
            self.assertEqual(ledgers[0].payload["framing_source"], "harness")
            self.assertTrue(ledgers[0].payload[
                "source_final_message_digest"].startswith("sha256:"))

            for label, final_message in invalid_messages.items():
                with self.subTest(label=label):
                    refused = graph.put_node(
                        "Run", {"engine": "stub", "run_dir": str(run_dir),
                                "prompt_ref": prompt_ref},
                        {"creator": "agentos", "mission": mission.id})
                    graph.put_edge(mission.id, refused.id, "executed_as")
                    service.engines["stub"] = _FinalMessageAdapter(final_message)
                    service._event.reset_mock()
                    service._observe.reset_mock()
                    with mock.patch.object(
                        service_mod.MissionService,
                        "_verify_and_review_inner",
                    ) as repaired_inner:
                        service_mod.MissionService._verify_and_review(
                            service, mission.id, refused, allocation,
                            manager, cursor=None)
                    repaired_inner.assert_called_once()
                    repaired = [
                        node for _, node in graph.neighbors(
                            refused.id, edge_type="produced", direction="out")
                        if node.type == "Evidence"
                    ]
                    self.assertEqual(len(repaired), 1)
                    self.assertEqual(
                        repaired[0].payload["ledger_source"],
                        "harness_default")
                    self.assertTrue(repaired[0].payload["no_decisions"])
                    service._observe.assert_not_called()

            missing_footer = graph.put_node(
                "Run", {"engine": "stub", "run_dir": str(run_dir),
                        "prompt_ref": prompt_ref},
                {"creator": "agentos", "mission": mission.id})
            graph.put_edge(mission.id, missing_footer.id, "executed_as")
            service.engines["stub"] = _FinalMessageAdapter(
                "EXECUTOR DECISION LEDGER\n"
                "1. Confidence: 40\n"
                "   Guess: Reuse the bundle traversal.\n"
                "   Would have asked: Should selection be centralized?\n"
                "AGENTOS-COMPLETE: complete")
            with mock.patch.object(
                service_mod.MissionService, "_verify_and_review_inner",
            ) as repaired_inner:
                service_mod.MissionService._verify_and_review(
                    service, mission.id, missing_footer, allocation,
                    manager, cursor=None)
            repaired_inner.assert_called_once()
            repaired = [
                node for _, node in graph.neighbors(
                    missing_footer.id, edge_type="produced", direction="out")
                if node.type == "Evidence"
            ][0]
            self.assertEqual(repaired.payload["ledger_source"], "executor")
            self.assertEqual(repaired.payload["framing_repair"],
                             "missing_footer")
            self.assertEqual(repaired.payload["entries"][0]["confidence"],
                             40)


# -- Stable-prefix paired renders -------------------------------------------
# Every prompt family below must place all reusable bytes (role preset, fixed
# contract/doctrine, JSON response contract) before all volatile bytes
# (branch, Mission fields, candidate evidence). Paired renders with distinct
# AAA-/BBB- sentinels in every volatile slot pin the byte floor of the shared
# stable prefix and prove no volatile value leaks above it.

EXECUTOR_STABLE_PREFIX_FLOOR = 3043
REVIEW_GATE_STABLE_PREFIX_FLOOR = 2688
REVIEW_ANALYSIS_STABLE_PREFIX_FLOOR = 2088

_EXECUTOR_BOUNDARY = "MISSION — run-specific assignment"
_REVIEW_BOUNDARY = "REVIEW PACKET —"


def _common_prefix_bytes(a: str, b: str) -> int:
    """UTF-8 byte length of the shared prefix of two rendered prompts."""
    a_bytes, b_bytes = a.encode("utf-8"), b.encode("utf-8")
    limit = min(len(a_bytes), len(b_bytes))
    index = 0
    while index < limit and a_bytes[index] == b_bytes[index]:
        index += 1
    return index


def _utf8_offset(text: str, needle: str) -> int:
    return text.encode("utf-8").index(needle.encode("utf-8"))


class StablePrefixPairTest(unittest.TestCase):
    def _assert_stable_prefix(self, prompt_a, prompt_b, boundary, floor,
                              sentinels, *, boundary_in_prefix=True):
        self.assertNotEqual(prompt_a, prompt_b)
        end = prompt_a.index(boundary)
        if boundary_in_prefix:
            end += len(boundary)
        stable_a = prompt_a[:end]
        self.assertTrue(prompt_b.startswith(stable_a))
        common = _common_prefix_bytes(prompt_a, prompt_b)
        self.assertGreaterEqual(common, floor)
        stable_bytes = len(stable_a.encode("utf-8"))
        for sentinel in sentinels:
            with self.subTest(sentinel=sentinel):
                self.assertGreaterEqual(
                    _utf8_offset(prompt_a, sentinel), stable_bytes)

    def test_executor_prompt_places_mission_fields_after_the_stable_prefix(self):
        class _NoteEngine:
            prompt_note = "do not git commit"

        service = object.__new__(service_mod.MissionService)
        service.engines = {"stub": _NoteEngine()}

        def render(side):
            payload = {
                "engine": "stub",
                "goal": f"{side}-SENTINEL-GOAL",
                "outcome": f"{side}-SENTINEL-OUTCOME",
                "included_scope": [f"{side}-SENTINEL-INCLUDED"],
                "excluded_scope": [f"{side}-SENTINEL-EXCLUDED"],
                "writable_paths": [f"{side}-SENTINEL-WRITABLE"],
                "success_criteria": [f"{side}-SENTINEL-CRITERION"],
                "verification_commands": [["echo", f"{side}-SENTINEL-VERIFY"]],
            }
            return service._executor_prompt_with_ref(
                payload, f"agentos/{side}-SENTINEL-BRANCH")[0]

        prompt_a, prompt_b = render("AAA"), render("BBB")
        # The engine note keeps its override seat inside the stable prefix.
        self.assertIn(
            "ENGINE NOTE (overrides anything above that conflicts)",
            prompt_a[:prompt_a.index(_EXECUTOR_BOUNDARY)])
        self._assert_stable_prefix(
            prompt_a, prompt_b, _EXECUTOR_BOUNDARY, EXECUTOR_STABLE_PREFIX_FLOOR,
            (
                "AAA-SENTINEL-BRANCH", "AAA-SENTINEL-GOAL",
                "AAA-SENTINEL-OUTCOME", "AAA-SENTINEL-INCLUDED",
                "AAA-SENTINEL-EXCLUDED", "AAA-SENTINEL-WRITABLE",
                "AAA-SENTINEL-CRITERION", "AAA-SENTINEL-VERIFY",
            ), boundary_in_prefix=False)

    _REVIEW_PRESET = {"label": "Reviewer", "id": "reviewer", "version": 1,
                      "digest": "sha256:role", "instructions": "Review."}
    _REVIEW_SENTINELS = (
        "AAA-SENTINEL-GOAL", "AAA-C-BASE", "AAA-C-HEAD", "AAA-SENTINEL-DIFF",
        "AAA-SENTINEL-FILE", "AAA-SENTINEL-MANIFEST", "AAA-SENTINEL-VERIFY",
        "AAA-SENTINEL-STDOUT", "AAA-SENTINEL-GUESS",
    )

    def _review_evidence(self, side):
        """The volatile candidate evidence both reviewer variants consume."""
        return {
            "preset": self._REVIEW_PRESET,
            "mission": {"goal": f"{side}-SENTINEL-GOAL",
                        "success_criteria": [f"{side}-SENTINEL-CRITERION"]},
            "envelope": overseer.EnvelopeAssessment("normal", 1, 2, 10, 100, ()),
            "amendment_evidence": None,
            "base_commit": f"{side}-C-BASE", "head_commit": f"{side}-C-HEAD",
            "manifest": {"entries": [{"new_path": f"{side}-SENTINEL-FILE"}]},
            "manifest_digest": f"sha256:{side}-SENTINEL-MANIFEST",
            "verification_observations": [{
                "argv": ["echo", f"{side}-SENTINEL-VERIFY"],
                "exit_code": 0, "timed_out": False, "duration_ms": 1,
                "stdout_tail": f"{side}-SENTINEL-STDOUT", "stderr_tail": ""}],
            "executor_decision_ledger": {
                "entries": [{"guess": f"{side}-SENTINEL-GUESS"}]},
        }

    def _assert_review_pair(self, prompt_a, prompt_b, floor, sentinels):
        # The fixed response contract sits inside the stable prefix.
        self.assertIn(
            "Respond with JSON only matching the schema",
            prompt_a[:prompt_a.index(_REVIEW_BOUNDARY)])
        self._assert_stable_prefix(
            prompt_a, prompt_b, _REVIEW_BOUNDARY, floor, sentinels,
            boundary_in_prefix=False)

    def test_review_gate_prompt_places_evidence_after_the_stable_prefix(self):
        def render(side):
            with mock.patch.object(
                overseer, "_diff_text", return_value=f"+ {side}-SENTINEL-DIFF"
            ):
                prompt, _ = overseer._build_review_prompt(
                    **self._review_evidence(side),
                    worktree_path=".", max_diff_chars=1000,
                )
            return prompt

        prompt_a, prompt_b = render("AAA"), render("BBB")
        self._assert_review_pair(
            prompt_a, prompt_b, REVIEW_GATE_STABLE_PREFIX_FLOOR,
            self._REVIEW_SENTINELS + ("AAA-SENTINEL-CRITERION",))

    def test_review_analysis_prompt_places_evidence_after_the_stable_prefix(self):
        def render(side):
            diff = f"+ {side}-SENTINEL-DIFF"
            prompt, _ = overseer._build_analysis_prompt(
                **self._review_evidence(side),
                diff_info={"diff_excerpt": diff,
                           "observed_diff_chars": len(diff),
                           "included_diff_chars": len(diff),
                           "max_diff_chars": 1000, "diff_truncated": False},
                choices_audit=None,
            )
            return prompt

        prompt_a, prompt_b = render("AAA"), render("BBB")
        self._assert_review_pair(
            prompt_a, prompt_b, REVIEW_ANALYSIS_STABLE_PREFIX_FLOOR,
            self._REVIEW_SENTINELS + ("AAA-SENTINEL-CRITERION",))


if __name__ == "__main__":
    unittest.main()
