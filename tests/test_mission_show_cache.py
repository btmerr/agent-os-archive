"""Mutation-token caching for the mission-detail projection."""

import json
import os
import unittest
from unittest import mock

from agentos import policy as policy_mod
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class MissionShowCacheTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "state")}))
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)
        self.service = self.make_service()
        self.mission_id = self._mission("mission-show-cache")
        self.advance(self.mission_id, ("APPROVED", "approve"), ("RUNNING", "launch"))
        # Prove the chain once so the first show reads a warm integrity
        # observation instead of scheduling a cold one mid-test.
        self.graph.verify_integrity()

    def _mission(self, mission_id):
        return self.mission(mission_id, goal="Cache mission detail", payload={
            "engine": "codex",
            "repository": {
                "root": "/repos/example",
                "slug": "acme/example",
                "base_branch": "main",
                "base_commit": "a" * 40,
            },
            "verification_commands": [],
            "writable_paths": [],
        }).id

    def test_spec_ready_detail_is_never_served_from_cache(self):
        # SPEC_READY detail carries live repository observations (origin/main
        # freshness, registry files, preflight findings) that a graph-token
        # cache cannot prove stayed fixed between reads, so #569 bypasses the
        # cache for that state deliberately. Pin the bypass as intended.
        self.mission_id = self._mission("mission-show-cache-spec-ready")
        with mock.patch.object(
            self.service, "_mission_detail",
            wraps=self.service._mission_detail,
        ) as derive:
            self.service.show(self.mission_id)
            self.service.show(self.mission_id)

        self.assertEqual(derive.call_count, 2)

    def test_repeat_show_is_served_without_rederiving_projection(self):
        with mock.patch.object(
            self.service, "_mission_detail",
            wraps=self.service._mission_detail,
        ) as derive:
            first = self.service.show(self.mission_id)
            second = self.service.show(self.mission_id)

        self.assertEqual(derive.call_count, 1)
        self.assertEqual(
            {key: value for key, value in second.items() if key != "evidence_claim"},
            {key: value for key, value in first.items() if key != "evidence_claim"},
        )
        self.assertIn("evidence_claim", first)
        self.assertIn("evidence_claim", second)

    def test_full_detail_exposes_context_bill_but_summary_does_not_compute_it(self):
        detail = self.service.show(self.mission_id)
        self.assertEqual(detail["context_bill"]["mission_id"], self.mission_id)
        with mock.patch("agentos.service.mission_accounting", side_effect=AssertionError("summary read")):
            self.assertNotIn("context_bill", self.service.mission_status(self.mission_id))

    def test_any_graph_write_invalidates_cached_detail(self):
        self.service.show(self.mission_id)
        self.graph.put_node(
            "Event", {"kind": "unrelated.write"}, {"creator": "test"},
        )

        with mock.patch.object(
            self.service, "_mission_detail",
            wraps=self.service._mission_detail,
        ) as derive:
            self.service.show(self.mission_id)

        derive.assert_called_once_with(self.mission_id)

    def test_cached_and_uncached_payloads_are_byte_identical(self):
        uncached = self.service.show(self.mission_id)
        cached = self.service.show(self.mission_id)

        encode = lambda value: json.dumps(
            value, sort_keys=True, separators=(",", ":"),
        ).encode()
        self.assertEqual(encode(cached), encode(uncached))

    def test_cold_native_detail_uses_observation_and_refreshes_without_graph_write(self):
        observation = {'healthy': False, 'available': False, 'stale': True}
        with mock.patch.object(self.graph, 'integrity_observation', create=True,
                               side_effect=lambda: dict(observation)), \
                mock.patch.object(self.graph, 'current_integrity', side_effect=AssertionError('synchronous audit')), \
                mock.patch.object(self.graph, 'last_verified_chain', side_effect=AssertionError('synchronous audit')), \
                mock.patch.object(self.service, '_mission_detail', wraps=self.service._mission_detail) as derive:
            first = self.service.show(self.mission_id)
            self.assertIsNone(first['evidence_claim']['chain_healthy'])
            token = self.graph.mutation_token()
            observation.update(healthy=True, available=True, stale=False)
            fresh = self.service.show(self.mission_id)
            self.assertIs(fresh['evidence_claim']['chain_healthy'], True)
            observation['stale'] = True
            stale = self.service.show(self.mission_id)
            self.assertIsNone(stale['evidence_claim']['chain_healthy'])
            observation['healthy'] = False
            broken = self.service.show(self.mission_id)
            self.assertIs(broken['evidence_claim']['chain_healthy'], False)
            self.assertEqual(self.graph.mutation_token(), token)
            self.assertEqual(derive.call_count, 1)
            self.assertIsNone(first['evidence_claim']['chain_healthy'])


if __name__ == "__main__":
    unittest.main()
