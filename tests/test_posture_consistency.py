"""Mechanical consistency checks for the documented operator posture."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from agentos import cli
from agentos.policy import (
    POSTURE_KEYS,
    REGISTRY,
    parse_engine_slots,
    posture_values,
)
from agentos.runner.adapter import AdapterError


ROOT = Path(__file__).resolve().parents[1]
SKILLS = (
    ".claude/skills/agentos-babysit/SKILL.md",
    ".claude/skills/agentos-spec-authoring/SKILL.md",
)
ENGINE_SLOT_DEFAULT = "claude=2,codex=2,grok=1,kimi=1,opencode=1,muse=1"


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


class PolicyPostureTests(unittest.TestCase):
    def test_canonical_posture_defaults_and_overrides(self) -> None:
        expected_defaults = {
            "workflow.mode": "guarded",
            "github.automerge": True,
        }
        self.assertEqual(tuple(expected_defaults), POSTURE_KEYS)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "policy.json").write_text(json.dumps({
                "version": 1,
                "values": {
                    "workflow.mode": "fast",
                    "github.automerge": False,
                },
            }), encoding="utf-8")
            posture = posture_values(root)

        self.assertEqual(
            {key: values["default"] for key, values in posture.items()},
            expected_defaults,
        )
        self.assertEqual(
            {key: values["override"] for key, values in posture.items()},
            {
                "workflow.mode": "fast",
                "github.automerge": False,
            },
        )
        self.assertEqual(
            {key: values["effective"] for key, values in posture.items()},
            {key: values["override"] for key, values in posture.items()},
        )


class EngineSlotAuthorityTests(unittest.TestCase):
    def _captured_bootstrap_slots(self, value: str | None) -> dict | None:
        adapter_names = (
            "ClaudeAdapter", "CodexAdapter", "GrokAdapter", "HermesAdapter",
            "KimiAdapter", "MuseAdapter", "OpenCodeAdapter",
        )
        environment = {} if value is None else {"AGENTOS_ENGINE_SLOTS": value}
        with ExitStack() as stack:
            environment["AGENTOS_STATE_ROOT"] = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="posture-bootstrap-"))
            stack.enter_context(mock.patch.dict(os.environ, environment, clear=True))
            stack.enter_context(mock.patch.object(cli, "enforce_service_umask"))
            stack.enter_context(mock.patch("agentos.storage.runtime.open_graph"))
            stack.enter_context(mock.patch("agentos.storage.runtime.service_persistence"))
            stack.enter_context(mock.patch.object(cli, "print"))
            constructor = stack.enter_context(
                mock.patch.object(cli, "MissionService"))
            for adapter_name in adapter_names:
                adapter = stack.enter_context(
                    mock.patch.object(cli, adapter_name)).return_value
                adapter.resolve_executable.side_effect = AdapterError("missing")
            cli.build_service()
        return constructor.call_args.kwargs["engine_slots"]

    def test_persisted_native_marker_never_falls_back_to_legacy_graph(self) -> None:
        from agentos.storage.database import StorageError
        with tempfile.TemporaryDirectory(prefix="posture-bootstrap-") as directory:
            marker = Path(directory) / "postgres.json"
            marker.write_text("{}", encoding="utf-8")
            marker.chmod(0o600)
            with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": directory}, clear=True), \
                    mock.patch("agentos.graph.Graph") as legacy_graph:
                with self.assertRaisesRegex(StorageError, "storage.runtime_config_invalid"):
                    cli.build_service()
                legacy_graph.assert_not_called()

    def test_registry_is_routine_engine_slot_authority(self) -> None:
        self.assertEqual(REGISTRY["engine.slots"].default, ENGINE_SLOT_DEFAULT)
        self.assertEqual(
            parse_engine_slots(REGISTRY["engine.slots"].default),
            {
                "claude": 2,
                "codex": 2,
                "grok": 1,
                "kimi": 1,
                "opencode": 1,
                "muse": 1,
            },
        )
        self.assertIsNone(self._captured_bootstrap_slots(None))

    def test_explicit_emergency_bootstrap_override_still_wins(self) -> None:
        self.assertEqual(
            self._captured_bootstrap_slots("codex=4,Claude=3"),
            {"codex": 4, "claude": 3},
        )

    def test_posture_and_operations_pin_registry_authority(self) -> None:
        posture = read("tools/deploy_posture.env")
        active_assignments = [
            line for line in posture.splitlines()
            if re.match(r"^\s*(?:export\s+)?AGENTOS_ENGINE_SLOTS\s*=", line)
        ]
        self.assertEqual(active_assignments, [])

        operations = read("docs/OPERATIONS.md")
        self.assertGreaterEqual(operations.count(ENGINE_SLOT_DEFAULT), 3)
        self.assertIn(
            "must remove any stale live\n`engine.slots` override from "
            "`<state root>/policy.json`",
            operations,
        )
        self.assertIn(
            "record the reconciliation in the deployment completion\nevidence",
            operations,
        )
        self.assertIn(
            "an explicitly exported `AGENTOS_ENGINE_SLOTS` remains an "
            "emergency bootstrap\noverride",
            operations,
        )


class SkillPostureTests(unittest.TestCase):
    def test_operator_skills_describe_both_workflow_modes(self) -> None:
        single_mode_claim = re.compile(
            r"(?:workflow\.mode=fast|fast mode)\s+is\s+the\s+only"
            r"\s+(?:supported|valid|workflow)?\s*mode",
            re.IGNORECASE,
        )
        for relative in SKILLS:
            with self.subTest(skill=relative):
                text = read(relative)
                self.assertIn("workflow.mode=fast", text)
                self.assertIn("workflow.mode=guarded", text)
                self.assertRegex(text, r"(?i)supports both")
                self.assertRegex(
                    text,
                    r"(?is)guarded.{0,240}(?:preflight|verification).{0,160}review",
                )
                self.assertIsNone(single_mode_claim.search(text))


class AgentInstructionContractTests(unittest.TestCase):
    def test_active_contract_is_bounded_and_outcome_focused(self) -> None:
        agents = read("AGENTS.md")
        self.assertLessEqual(len(agents.encode("utf-8")), 8192)
        for claim in (
            "requested observable outcome is the unit of completion",
            "Surface a policy contradiction or deployment blocker before changing code",
            "Do not use subagents",
            "Repair Agent OS directly with your own tools and Git",
            # Owner ruling 2026-10-29 lifted the 2026-10-28 reset.
            "Agent OS works its backlog through its own pipeline",
            "tools/e2e_check.py",
            "Do not bypass a red or wedged gate",
            "Code that is only edited, tested, committed, or pushed is not a live fix",
        ):
            self.assertIn(claim, agents)
        for retired in (
            "## Where truth lives",
            "Fast-lane operating mode",
            "The second occurrence of any PROCESS failure",
            "fresh-context adversarial reviewer",
            # Owner ruling 2026-10-30 removed stale pointers and trial records.
            "corpus/notes/OPERATING_CONTEXT.md",
            "Autonomy trials",
        ):
            self.assertNotIn(retired, agents)

        archive = read("corpus/notes/OPERATING_CONTEXT.md")
        self.assertIn("historical operating context", archive)
        self.assertIn("not an active instruction file", archive)

    def test_runtime_contract_symbols_exist(self) -> None:

        server = read("agentos/server.py")
        deploy = read("agentos/deploy.py")
        self.assertIn('AGENT_API_PREFIX + "/specs"', server)
        self.assertIn("service.submit_spec(", server)
        self.assertIn("class _WorkerSupervisor", server)
        self.assertIn("RESPAWN_BACKOFF_SECONDS", server)
        self.assertIn("while not self._stop_event.wait(", server)
        self.assertIn("gate_receipt = self.gate_candidate(candidate)", deploy)

    def test_deploy_wrapper_delegates_to_one_authority(self) -> None:
        wrapper = read("tools/deploy.sh")
        self.assertEqual(wrapper.count("-m agentos deploy-once"), 1)
        self.assertIn('cd "$DEPLOY_CHECKOUT"', wrapper)
        self.assertIn("exec \"$PYTHON\" -B -m agentos deploy-once", wrapper)


if __name__ == "__main__":
    unittest.main()
