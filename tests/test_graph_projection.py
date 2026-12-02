"""Focused proof for compact verification receipts and redelivery exhaustion."""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from agentos.runner import verify


class CompactVerificationReceiptTest(unittest.TestCase):
    def _binding(self, expansion: str) -> dict[str, object]:
        identity = {
            "path": "/opt/example/tool",
            "size": len(expansion),
            "sha256": "sha256:" + "a" * 64,
            "expansion": expansion,
        }
        containment = {
            "schema": "verification-containment.v1",
            "provider": "seatbelt",
            "applied": True,
            "candidate_filesystem": "read-only",
            "network": "denied",
            "network_approved": False,
            "profile_digest": "sha256:" + "b" * 64,
            "profile_path": "/evidence/verify.sbpl",
            "python_user_base": None,
            "read_roots": ["/" + expansion],
            "read_literals": [],
            "write_roots": ["/scratch"],
            "git_metadata_roots": ["/git"],
            "worktree_root": "/candidate",
            "scratch_root": "/scratch",
            "git_metadata": "read-only-identity-checked",
            "git_metadata_unchanged": True,
            "candidate_unchanged": True,
            "target_identity": identity,
            "wrapper_identity": identity,
            "launch_policy": {"toolchain": expansion},
        }
        return {
            "cwd": "/candidate", "argv": ["tool", "test"],
            "base_commit": "a" * 40, "head_commit": "b" * 40,
            "tree": "c" * 40, "manifest_digest": "sha256:" + "d" * 64,
            "candidate_before": "sha256:" + "e" * 64,
            "candidate_after": "sha256:" + "e" * 64,
            "git_before": "sha256:" + "f" * 64,
            "git_after": "sha256:" + "f" * 64,
            "git_route": "sha256:" + "1" * 64,
            "clean_before": True, "clean_after": True,
            "platform": {"runtime": expansion},
            "definition": {"runner": expansion},
            "executable": identity,
            "dependencies": [identity],
            "runtime_before": {"toolchain": expansion},
            "runtime_after": {"toolchain": expansion},
            "environment": {"EXPANDED": expansion},
            "network": "denied", "timeout_seconds": 600.0,
            "containment": containment,
        }

    def test_unread_expansions_are_fixed_size_digest_bindings(self):
        small = verify._compact_verification_binding(
            self._binding("x"), uses_xcode=False)
        large = verify._compact_verification_binding(
            self._binding("secret-expansion-" + "x" * 400_000),
            uses_xcode=False)
        serialized = json.dumps(large, sort_keys=True)

        self.assertNotIn("secret-expansion", serialized)
        self.assertLess(abs(len(json.dumps(small)) - len(serialized)), 40)
        for field in (
            "platform", "definition", "runtime_before", "runtime_after",
            "environment",
        ):
            self.assertRegex(large[field]["digest"], r"^sha256:[0-9a-f]{64}$")
            self.assertNotEqual(small[field], large[field])
        self.assertEqual(
            set(large["dependencies"][0]), {"path", "digest"})
        self.assertEqual(
            set(large["executable"]), {"path", "digest"})
        self.assertEqual(
            large["containment"]["uses_xcode"], False)


class RedeliveryExhaustionIdempotencyTest(unittest.TestCase):
    def test_same_exhaustion_event_is_appended_once(self):
        # Reuse the native delivery fixture without inheriting its test suite.
        from tests.test_auto_merge import (
            MechanicalRemote, NativeMechanicalRedeliveryTest,
        )
        from agentos.runner.deliver import PullRequestRecord

        # The fixture's disposable database is class-scoped; own it here.
        NativeMechanicalRedeliveryTest.setUpClass()
        self.addCleanup(NativeMechanicalRedeliveryTest.tearDownClass)
        fixture = NativeMechanicalRedeliveryTest(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        remote = MechanicalRemote(fixture.repo, merge_state="BLOCKED")
        service, view = fixture._mechanical_ready(remote)
        row = service._mission_row(view["mission_id"])
        run = service.graph.require(row["run_id"])
        pr = next(
            node for _, node in service.graph.neighbors(
                run.id, edge_type="delivered_as", direction="out")
            if node.type == "PullRequest"
        )
        record = PullRequestRecord(
            number=int(pr.payload["number"]), url=str(pr.payload["url"]),
            repository=str(pr.payload["repository"]), base_branch="main",
            head_branch=str(pr.payload["head_branch"]),
            head_commit=str(pr.payload["head_commit"]), is_draft=True,
        )
        for attempt in (1, 2):
            service.graph.put_node(
                "Receipt", {
                    "effect": "mechanical_redelivery", "run": run.id,
                    "attempt": attempt, "reviewed_head": record.head_commit,
                    "new_base": remote.base,
                }, {"creator": "test"},
            )
        now = time.time()
        for offset in (600, 900, 1200):
            with mock.patch(
                    "agentos.service.time.time", return_value=now + offset):
                result = service._mechanical_redelivery(
                    view["mission_id"], run, pr, record, remote,
                    delegated_by="brian", trigger={"kind": "test"},
                    automatic=True,
                )
            self.assertEqual(result["reason"], "attempts_exhausted")
        events = list(service.graph.iter_events_matching(
            kind="mechanical_redelivery.exhausted"))
        decisions = [
            decision for decision in service.open_decisions()
            if decision.get("kind") == "auto_merge_blocked"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(len(decisions), 1)
        self.assertTrue(events[0].payload["reviewed_head"])
        self.assertEqual(events[0].payload["new_base"], remote.base)

        original_base = remote.base
        remote.base = "f" * 40
        for attempt in (1, 2):
            service.graph.put_node(
                "Receipt", {
                    "effect": "mechanical_redelivery", "run": run.id,
                    "attempt": attempt, "reviewed_head": record.head_commit,
                    "new_base": remote.base,
                }, {"creator": "test"},
            )
        service._mechanical_redelivery(
            view["mission_id"], run, pr, record, remote,
            delegated_by="brian", trigger={"kind": "new-base"},
            automatic=True,
        )
        events = list(service.graph.iter_events_matching(
            kind="mechanical_redelivery.exhausted"))
        self.assertEqual(
            {event.payload["new_base"] for event in events},
            {original_base, remote.base},
        )
