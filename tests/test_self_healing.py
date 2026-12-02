"""Integration proof that failed efforts never self-heal or self-repeat."""

import unittest
from unittest import mock

from agentos import policy as policy_mod
from agentos.service import MissionService

try:
    from tests.test_service_loop import (
        APPROVE_REVIEW,
        ServiceLoopFixture,
        StubEngine,
        StubOracle,
        ledgered,
        proposal,
    )
    from tests.support import wait_until
except ModuleNotFoundError:  # unittest discovery adds tests/ to sys.path
    from test_service_loop import (
        APPROVE_REVIEW,
        ServiceLoopFixture,
        StubEngine,
        StubOracle,
        ledgered,
        proposal,
    )
    from support import wait_until


# writes the wrong content, no commit — the harness commits host-side
ALWAYS_WRONG = ledgered("mkdir -p src && echo goodbye > src/out.txt")
BLOCKING_REVIEW = {
    "approve": False,
    "blockers": ["src/out.txt: not the promised content"],
    "notes": "fix it",
}
REVIEWABLE_SCRIPT = ledgered(
    "mkdir -p src && echo hello > src/out.txt && date +%s%N > src/nonce.txt "
    "&& git add -A && git -c user.name=t -c user.email=t@t commit -qm work"
)


class NoSelfHealingIntegrationTest(ServiceLoopFixture):
    def _service(self, script, reviews):
        return MissionService(
            self.graph,
            state_root=self.state_root,
            persistence=self.persistence(),
            oracle_transports={
                "stub": StubOracle("stub", [proposal(fix_budget=20)]),
                "reviewer": StubOracle("reviewer", reviews),
            },
            engines={"stub": StubEngine(script)},
        )

    def _run(self, service):
        # Even an old override that claims automatic work is enabled must be
        # inert. The runtime no longer consults either legacy setting.
        # Every other limit keeps its real value: native admission and the
        # store's database budgets read the same policy getter, and a zero
        # there refuses the launch instead of meaning "no limit".
        real_get_int = policy_mod.get_int
        with mock.patch(
            "agentos.service.policy_mod.get_int",
            side_effect=lambda key: 2 if key == "fix.max_auto_runs" else real_get_int(key),
        ), mock.patch(
            "agentos.service.policy_mod.get_bool",
            return_value=True,
        ), mock.patch(
            "agentos.service.policy_mod.fast_path_enabled",
            return_value=False,
        ):
            view = service.new_idea(
                idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
            mission_id = view["mission_id"]
            service.approve(
                mission_id=mission_id,
                digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
            )
            service.start_run(mission_id=mission_id)
            last = {}

            def settled():
                last["view"] = service.poll(mission_id=mission_id)
                return last["view"] if last["view"]["state"] in {
                    "WAITING", "FAILED", "DRAFT_READY", "RECOVERY_REQUIRED"} else None

            return wait_until(settled, describe=lambda: (
                f"never settled; last: {last['view']['state']} "
                f"({last['view']['blocked_reason']})"))

    def _runs(self, mission_id):
        return [
            node
            for _, node in self.graph.neighbors(
                mission_id, edge_type="executed_as", direction="out"
            )
            if node.type == "Run"
        ]

    def test_verification_failure_never_launches_a_fix_run(self):
        view = self._run(self._service(ALWAYS_WRONG, [APPROVE_REVIEW]))
        self.assertEqual(view["state"], "FAILED")
        self.assertEqual(view["blocked_reason"], "command_failed")
        runs = self._runs(view["mission_id"])
        self.assertEqual(len(runs), 1)
        self.assertNotIn("fix_of", runs[0].payload)
        self.assertNotIn("continuation_of", runs[0].payload)

    def test_reviewer_block_never_launches_a_fix_run(self):
        view = self._run(self._service(REVIEWABLE_SCRIPT, [BLOCKING_REVIEW]))
        self.assertEqual(view["state"], "FAILED")
        self.assertIn("overseer blocked", view["blocked_reason"])
        runs = self._runs(view["mission_id"])
        self.assertEqual(len(runs), 1)
        self.assertNotIn("fix_of", runs[0].payload)
        self.assertNotIn("continuation_of", runs[0].payload)


if __name__ == "__main__":
    unittest.main()
