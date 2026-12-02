"""The approval card's integrity claim is a WHOLE-graph claim.

`evidence_claim(chain_healthy=...)` is the one sentence the approval card
says about the graph the mission is about to be executed against. It was
sourced from the payload chain alone, so a graph whose node envelopes or
asserted edges had been tampered with still presented a green claim. These
proofs pin the native store's background aggregate as the source in both
proposal branches and pin that publishing stays cheap: the card reads the
last completed observation (`integrity_observation()`) and carries its
verified_at, never a synchronous integrity walk per proposal.
"""

from __future__ import annotations

import unittest
from unittest import mock

from agentos.oracle.planner import Planner
from agentos import policy as policy_mod
from agentos.storage import integrity_background
from agentos.storage.integrity import IntegrityReader
from agentos.storage.project_graph import ProjectGraph
from tests.factories import NativeGraphCase


def mission_payload() -> dict:
    """A minimal complete proposal; `_advance` canonicalizes it in place."""
    return {
        "goal": "Prove the approval card reads the whole-graph aggregate",
        "outcome": "chain_healthy answers for every integrity chain",
        "why": "the claim named only one of three chains",
        "included_scope": ["source chain_healthy from verify_integrity"],
        "excluded_scope": ["the compatibility delegates"],
        "writable_paths": ["agentos/oracle/planner.py"],
        "verification_commands": [
            ["python3", "-m", "unittest", "tests.test_planner_graph_integrity"]],
        "network": False,
        "limits": {"timeout_seconds": 1800, "max_files": 2,
                   "max_diff_lines": 300},
        "delivery": {"title": "Whole-graph approval claim"},
        "success_criteria": ["The Decision reports every chain"],
        "risks": [], "size_judgment": "small-code", "executor": None,
        "planning_effort": None, "reviewer_tier": None,
    }


class DecisionChainClaimTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        # No background walk: each observation below completes only when a
        # test asks for it, so a pending observation stays pending.
        self.enterContext(mock.patch.object(
            integrity_background, "background_refresh_enabled",
            return_value=False))
        self.planner = Planner(self.graph, {}, {"codex"})
        self.conversation = self.graph.put_node(
            "Conversation",
            {"turns": [], "engine": "codex",
             "repository": {"root": str(self.root), "base_branch": "main",
                            "base_commit": "abc123", "slug": None},
             "available_execution_engines": ["codex"]},
            {"creator": "test"})
        self.idea = self.graph.put_node(
            "Idea", {"text": "an idea"}, {"creator": "test"})
        self.graph.put_edge(self.idea.id, self.conversation.id, "derived_from")

    def _complete_observation(self) -> dict:
        """Run one background observation to completion, as the verifier
        thread would, and return what the card will be offered."""
        self.graph._integrity.observe(self.graph.database.integrity_observations)
        observation = self.graph.integrity_observation()
        self.assertIs(observation["available"], True, observation)
        self.assertIsNotNone(observation["verified_at"])
        return observation

    def _evidence_pack(self, *, fast_path: bool) -> dict:
        parsed = {"kind": "proposal", "text": "Ready.",
                  "mission": mission_payload()}
        with mock.patch.object(policy_mod, "fast_path_enabled",
                               return_value=fast_path):
            view = self.planner._advance(
                self.conversation, parsed, idea=self.idea)
        self.assertEqual(view["state"], "SPEC_READY")
        return self.graph.require(view["decision_id"]).payload["evidence_pack"]

    def _observed_packs(self, *, fast_path: bool,
                        observation: dict | None = None) -> tuple[dict, list[str], list[dict]]:
        """Publish with every integrity walk refused; return the pack, the
        walks attempted, and each observation integrity_observation() gave."""
        walks: list[str] = []
        observed: list[dict] = []
        original = ProjectGraph.integrity_observation

        def refuse(name):
            def walk(*_args, **_kwargs):
                walks.append(name)
                raise AssertionError(f"{name} ran while publishing")
            return walk

        def observe(graph):
            report = original(graph) if observation is None else dict(observation)
            observed.append(report)
            return report

        refused = [(ProjectGraph, name) for name in (
            "verify_integrity", "last_verified_integrity",
            "last_verified_chain", "current_integrity")]
        refused += [(IntegrityReader, name) for name in (
            "read", "current", "observe", "snapshot")]
        with mock.patch.object(ProjectGraph, "integrity_observation", observe):
            patches = [mock.patch.object(owner, name, refuse(name))
                       for owner, name in refused]
            for patch in patches:
                patch.start()
            try:
                pack = self._evidence_pack(fast_path=fast_path)
            finally:
                for patch in reversed(patches):
                    patch.stop()
        return pack, walks, observed

    def _assert_claims_match(self, pack: dict, observation: dict) -> None:
        for claim in (pack["evidence_claim"],
                      pack["blast_radius"]["evidence_claim"]):
            self.assertIs(claim["chain_healthy"], observation["healthy"])
            self.assertEqual(claim["verified_at"], observation["verified_at"])
            self.assertNotIn("status", claim)

    def test_healthy_graph_claims_the_observed_aggregate_in_both_branches(self) -> None:
        for fast_path in (False, True):
            with self.subTest(fast_path=fast_path):
                expected = self._complete_observation()
                self.assertIs(expected["healthy"], True)
                pack, walks, observed = self._observed_packs(fast_path=fast_path)
                self.assertEqual(walks, [])
                self.assertTrue(observed)
                self._assert_claims_match(pack, observed[-1])
                self.assertEqual(observed[-1]["verified_at"],
                                 expected["verified_at"])

    def test_either_observed_verdict_is_claimed_in_both_branches(self) -> None:
        verified_at = "2026-11-03 09:15:02.123456+00"
        for fast_path in (False, True):
            for healthy in (False, True):
                with self.subTest(fast_path=fast_path, healthy=healthy):
                    observation = {
                        "healthy": healthy, "available": True, "stale": False,
                        "scope": "workspace", "verified_at": verified_at,
                        "verified_token": (1, 2, 3), "current_token": (1, 2, 3),
                        "observation_only": True,
                    }
                    pack, walks, observed = self._observed_packs(
                        fast_path=fast_path, observation=observation)
                    self.assertEqual(walks, [])
                    self.assertTrue(observed)
                    self._assert_claims_match(pack, observation)

    def test_pending_observation_says_not_yet_verified(self) -> None:
        for fast_path in (False, True):
            with self.subTest(fast_path=fast_path):
                pack, walks, observed = self._observed_packs(fast_path=fast_path)
                self.assertEqual(walks, [])
                self.assertTrue(observed)
                self.assertEqual(observed[-1]["reason"],
                                 "integrity_observation_pending")
                for claim in (pack["evidence_claim"],
                              pack["blast_radius"]["evidence_claim"]):
                    self.assertIsNone(claim["chain_healthy"])
                    self.assertEqual(
                        claim["status"], "integrity not yet verified")
                    self.assertIsNone(claim["verified_at"])


if __name__ == "__main__":
    unittest.main()
