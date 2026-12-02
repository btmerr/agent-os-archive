"""Auto-merge under an explicit recorded delegation: exact-head bound,
conflict-safe, receipt-idempotent, Decision on any blockage."""

import contextlib
import json
from contextlib import contextmanager
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import slopcheck  # noqa: E402

from agentos import delivery as delivery_mod
from agentos import policy as policy_mod
from agentos import transitions
from agentos.build_product import BuildProduct
from agentos.runner import verify
from agentos.runner.deliver import (
    DeliveryError, GitHubDraftRemote, PullRequestObservation,
    PullRequestOutcome, PullRequestRecord,
    RATCHET_BASELINES_PATH, reconcile_ratchet_conflict,
    regenerate_ratchet_baselines,
)
from agentos.runner.worktrees import WorktreeManager
from agentos.server import Driver, DRAFT_OBSERVE_FAILURE_THRESHOLD
from agentos.service import MissionService, ServiceError
from agentos.storage import delivery_request
from agentos.storage.database import StorageError
from agentos.workflow import ObservedEvent, WorkflowCommand
from agentos.workflow_profiles import HIGH_ASSURANCE, profile

from test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, _git, ledgered, proposal,
)
from support import copy_repository_fixture, use_fly_verification_boundary, wait_until
from support_scorer import FakeGradeScorer
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


@contextmanager
def recorded_blockages(service):
    """The blockage results the service records while the block runs.

    On the native store merge_delivered reports only that the one attempt
    was recorded; the blocker and reason it settled on are the result the
    service records as the Build's blockage (a recompose park or an
    auto-merge-blocked card)."""
    recorded = []
    recompose = service._record_recompose_blockage
    blockage = service._record_merge_blockage

    def on_recompose(*args, **kwargs):
        result = recompose(*args, **kwargs)
        recorded.append(result)
        return result

    def on_blockage(mission_id, run, pr, record, result, *args, **kwargs):
        recorded.append(result)
        return blockage(mission_id, run, pr, record, result, *args, **kwargs)

    with patch.object(service, "_record_recompose_blockage", side_effect=on_recompose), \
            patch.object(service, "_record_merge_blockage", side_effect=on_blockage):
        yield recorded


def _canonical_ratchet(*, near_clone_lines=0, hotspots=None,
                       update_rule="shrink-and-record, never grow"):
    values = {
        "hotspots": hotspots or {},
        "mission_service_forwarding_methods": 0,
        "near_clone_lines": near_clone_lines,
        "required_dependency_getattr_fallbacks": 0,
        "unknown_architecture_module_fields": 0,
    }
    return {
        "ceilings": json.loads(json.dumps(values)),
        "observations": json.loads(json.dumps(values)),
        "slopcheck_version": slopcheck.SLOPCHECK_VERSION,
        "update_rule": update_rule,
    }


class StubRemote:
    def __init__(self, root, *, conflicting=False, conflicts=None,
                 red_gate=False, live_state="OPEN", merge_commit=None,
                 live_head=None, pr_url="https://example.test/pr/7"):
        self.root = Path(root)
        self.conflicting = conflicting
        self.conflicts = list(conflicts or [])
        self.red_gate = red_gate
        self.live_state = live_state
        self.merge_commit = merge_commit
        self.live_head = live_head
        self.pr_url = pr_url
        self.merge_calls = 0
        self.reconcile_calls = 0
        self.push_calls = 0
        self.close_calls = 0
        self.close_comments = []
        self.retry_heads = []

    def create_or_recover(self, plan):
        return PullRequestRecord(
            number=7, url=self.pr_url,
            repository=plan.repository, base_branch=plan.base_branch,
            head_branch=plan.head_branch, head_commit=plan.head_commit,
            is_draft=True,
        )

    def _gh(self, args):
        return ""

    def resolve_merge_inputs(self, record):
        return {"base": record.head_commit, "candidate": record.head_commit,
                "head": record.head_commit}

    def prospective_merge_gate(self, record, *, base, candidate,
                               canonical_argv=None, verification_commands=None, **_options):
        disposition = ("verification_failed" if self.red_gate else
                       "textual_conflicts" if self.conflicts else "green")
        return {"disposition": disposition, "base": base, "candidate": candidate,
                "prospective": candidate, "exit_code": 1 if self.red_gate else 0,
                "command": " ".join(canonical_argv or []),
                "verification_command": canonical_argv,
                "verification_exit_code": 1 if self.red_gate else 0,
                "verification_stderr_tail": "red gate" if self.red_gate else "",
                "conflicts": self.conflicts,
                "output": "red gate" if self.red_gate else "",
                "verification_observations": []}

    def merge_exact_head(self, record, *, expected_base=None):
        self.merge_calls += 1
        if self.conflicting and not self.retry_heads:
            return {"merged": False, "reason": "conflicting", "sha": None}
        self.retry_heads.append(record.head_commit)
        return {"merged": True, "reason": "ok", "sha": "f" * 40}

    def merge_origin_main(self, expected_head):
        self.reconcile_calls += 1
        if self.conflicts:
            return {"merged": False, "conflicts": self.conflicts,
                    "head": expected_head}
        if self.red_gate:
            tests = self.repository_root / "tests"
            tests.mkdir(exist_ok=True)
            (tests / "test_red.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                " def test_red(self): self.fail('red')\n")
        return {"merged": True, "conflicts": [], "head": "a" * 40}

    def push_delivery_head(self, record, expected_head):
        self.push_calls += 1
        self.retry_heads.append(expected_head)

    def observe_pull_request(self, record):
        return {"state": self.live_state,
                "head_commit": self.live_head or record.head_commit,
                "merge_commit": self.merge_commit}

    def close_superseded_pull_request(self, record, *, comment, marker):
        self.close_calls += 1
        self.close_comments.append((comment, marker))
        self.live_state = "CLOSED"

    # The native merge lane binds the catalog repository identity and merges
    # through the single-attempt exact-head call.
    def observe_repository_identity(self, record):
        return {"provider": "github", "provider_repository_id": "123",
                "repository": record.repository}

    def merge_exact_head_once(self, record, *, expected_base):
        return self.merge_exact_head(record, expected_base=expected_base)

    def observe_pull_request_completion(self, record):
        """The exact completion read the native merge lane takes, classified
        from this double's live state the way GitHubDraftRemote classifies
        the provider's answer."""
        live = self.observe_pull_request(record)
        state = str(live.get("state") or "").upper() or None
        head = live.get("head_commit")
        exact = head == record.head_commit
        stamp = "2026-08-13T12:00:00Z"
        outcome = {
            "OPEN": PullRequestOutcome.OPEN,
            "CLOSED": PullRequestOutcome.CLOSED_UNMERGED,
            "MERGED": PullRequestOutcome.MERGED,
        }.get(state) if exact else None
        return PullRequestObservation(
            repository=record.repository, number=record.number,
            reviewed_head=record.head_commit,
            outcome=outcome or PullRequestOutcome.AMBIGUOUS,
            state=state, head_commit=head,
            closed_at=stamp if state in ("CLOSED", "MERGED") else None,
            merged_at=stamp if state == "MERGED" else None,
            mergeable=live.get("mergeable"),
            merge_state_status=live.get("merge_state_status"),
            merge_commit=live.get("merge_commit") if state == "MERGED" else None,
            base_branch=record.base_branch,
        )


class ScriptedReadRemote(StubRemote):
    """GitHub PR reads replay a script: a dict answers, an exception fails."""

    def __init__(self, root, **kwargs):
        super().__init__(root, pr_url="https://github.com/t/t/pull/7", **kwargs)
        self.script = []

    def observe_pull_request(self, record):
        if not self.script:
            return super().observe_pull_request(record)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return {"head_commit": record.head_commit, **step}


class MechanicalRemote(StubRemote):
    """Stateful remote double for the service's lease-bound redelivery path."""

    def __init__(self, root, *, mergeable="MERGEABLE", merge_state="CLEAN"):
        super().__init__(root)
        self.mergeable = mergeable
        self.merge_state = merge_state
        self.base = None
        self.push_error = None
        self.merge_error = None
        self.pushed = False
        self.rollback_calls = 0

    def observe_pull_request(self, record):
        return {"state": self.live_state, "head_commit": record.head_commit,
                "mergeable": self.mergeable,
                "merge_state_status": self.merge_state}

    def resolve_merge_inputs(self, record):
        return {"base": self.base, "head": record.head_commit,
                "candidate": record.head_commit}

    def push_mechanical_descendant(self, record, new_head, *, expected_base):
        self.push_calls += 1
        if self.push_error:
            raise self.push_error
        self.pushed = True
        return {"pushed": True, "old_head": record.head_commit,
                "new_head": new_head, "base": expected_base}

    def restore_mechanical_head(self, record, pushed_head, *, expected_base):
        self.rollback_calls += 1
        self.pushed = False
        return {"restored": True, "head": record.head_commit}

    def merge_exact_head(self, record, *, expected_base=None):
        self.merge_calls += 1
        if self.merge_error:
            raise self.merge_error
        return {"merged": True, "reason": "ok", "sha": record.head_commit}


class ProofManager:
    def __init__(self, disposition="ready_to_push"):
        self.disposition = disposition
        self.restore_calls = 0

    def mechanical_redelivery(self, allocation, **kwargs):
        result = {
            "disposition": self.disposition,
            "old_head": kwargs["expected_head"], "new_head": "d" * 40,
            "old_base": kwargs["old_base"], "new_base": kwargs["new_base"],
            "diff_of_diffs": {"equivalent": self.disposition == "ready_to_push",
                              "before_hash": "1" * 64,
                              "after_hash": "1" * 64,
                              "changed_paths": [], "added": 0, "removed": 0},
            "canonical_command": kwargs["canonical_argv"],
            "canonical_result": {"exit_code": 0, "timed_out": False},
        }
        if self.disposition != "ready_to_push":
            result["rollback"] = {"ok": True}
        return result

    def restore_redelivery_head(self, allocation, *, expected_head):
        self.restore_calls += 1
        return {"ok": True, "head": expected_head}


class InstantVerificationRunner:
    """Unit-test proof seam; containment and command execution are tested elsewhere."""

    def __init__(self, *, output_root):
        self.output_root = output_root

    def run(self, **kwargs):
        class Observation:
            ok = True

            def to_dict(self):
                return {
                    "argv": list(kwargs["argv"]),
                    "exit_code": 0,
                    "timed_out": False,
                    "base_commit": kwargs["base_commit"],
                    "head_commit": kwargs["head_commit"],
                    "manifest_digest": kwargs["manifest_digest"],
                    "manifest": kwargs["manifest"],
                    "containment": {
                        "provider": "unit-test-seam",
                        "applied": False,
                        "test_only": True,
                    },
                }

        return Observation()


class GatedMergeRemote(StubRemote):
    """Prospective-gate-capable remote double for recompose-and-reverify
    tests: unlike plain StubRemote/MechanicalRemote, this implements BOTH
    resolve_merge_inputs and prospective_merge_gate, so it takes the same
    branch of _merge_delivered_locked the real GitHubDraftRemote does."""

    def __init__(self, root, *, dispositions=("green",), **kwargs):
        super().__init__(root, **kwargs)
        self.dispositions = list(dispositions)
        self.gate_calls = 0
        self.verification_commands_calls = []

    def resolve_merge_inputs(self, record):
        return {"base": "b" * 40, "candidate": record.head_commit}

    def prospective_merge_gate(self, record, *, base, candidate,
                               canonical_argv=None, verification_commands=None, **_options):
        self.verification_commands_calls.append(verification_commands)
        index = min(self.gate_calls, len(self.dispositions) - 1)
        disposition = self.dispositions[index]
        self.gate_calls += 1
        result = {
            "command": "prospective merge conflict and stale-input check",
            "base": base, "candidate": candidate, "prospective": "c" * 40,
            "exit_code": 0 if disposition == "green" else 1,
            "output": "gate diagnostic", "disposition": disposition,
        }
        if disposition == "verification_failed":
            result["verification_command"] = ["python3", "-m", "unittest"]
            result["verification_exit_code"] = 1
        return result

    def merge_exact_head(self, record, *, expected_base=None):
        self.merge_calls += 1
        return {"merged": True, "reason": "ok", "sha": "f" * 40}


class BaselinesConflictRemote(StubRemote):
    """CONFLICTING-PR remote double exposing the prospective-gate seam the
    observation-path baselines resolution reuses. The gate's real
    classification/regeneration machinery is covered where the gate itself
    is tested; here its evidence is canned per test, mirroring
    GatedMergeRemote."""

    def __init__(self, root, *, gate_evidence):
        super().__init__(root)
        self.gate_evidence = dict(gate_evidence)
        self.gate_calls = 0
        self.verification_commands_calls = []
        self.pushed_heads = []

    def observe_pull_request(self, record):
        return {"state": self.live_state, "head_commit": record.head_commit,
                "mergeable": "CONFLICTING", "merge_state_status": "DIRTY"}

    def resolve_merge_inputs(self, record):
        return {"base": "b" * 40, "candidate": record.head_commit}

    def prospective_merge_gate(self, record, *, base, candidate,
                               canonical_argv=None,
                               verification_commands=None, **_options):
        self.gate_calls += 1
        self.verification_commands_calls.append(verification_commands)
        return {"command": "prospective merge conflict and stale-input check",
                "base": base, "candidate": candidate, **self.gate_evidence}

    def push_delivery_head(self, record, expected_head):
        self.push_calls += 1
        self.pushed_heads.append(expected_head)


class AutoMergeTest(NativeGraphCase):
    def setUp(self):
        # Named, not super(): CeremonyAutoAnswerTest and RecomposeReverifyTest
        # borrow this setUp without subclassing AutoMergeTest.
        NativeGraphCase.setUp(self)
        AutoMergeTest._patch_seams(self)
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        root = self.root.resolve()
        self.repo = root / "repo"
        copy_repository_fixture(self.repo, green_test=True, origin=True)
        self.state_root = root / "state"

    def _patch_seams(self):
        use_fly_verification_boundary(self)
        self.automerge_enabled = True
        # Registry default is ON; the fixture pins it OFF so the existing
        # cases keep proving the raise-once door mechanics and the operator
        # answer path. CeremonyAutoAnswerTest flips this to prove the
        # policy-on sweep behavior.
        self.ceremony_auto_answers = False
        real_get_bool = policy_mod.get_bool

        def test_get_bool(key):
            if key == "github.automerge":
                return self.automerge_enabled
            if key == "autonomy.ceremony_auto_answers":
                return self.ceremony_auto_answers
            return real_get_bool(key)

        policy = patch("agentos.service.policy_mod.get_bool",
                       side_effect=test_get_bool)
        policy.start()
        self.addCleanup(policy.stop)
        guarded = patch(
            "agentos.service.policy_mod.fast_path_enabled",
            return_value=False,
        )
        guarded.start()
        self.addCleanup(guarded.stop)
        verification = patch(
            "agentos.runner.verify.VerificationRunner", InstantVerificationRunner,
        )
        verification.start()
        self.addCleanup(verification.stop)
        # These tests exercise delivery/merge behavior, not verification
        # receipt construction.  The real receipt runner and its fail-closed
        # consumer are covered by test_prospective_merge_gate; keep this
        # explicit test seam paired with its mocked command runner.
        receipt_validation = patch.object(
            MissionService, "_verification_receipts_valid", return_value=True,
        )
        receipt_validation.start()
        self.addCleanup(receipt_validation.stop)

    def _service(self, remote, script=GOOD_SCRIPT):
        def remote_factory(root):
            # A real gh remote runs with cwd=root; handing it a path that no
            # longer exists fails rather than reading as "not merged".
            if not Path(root).exists():
                raise FileNotFoundError(str(root))
            remote.repository_root = Path(root)
            return remote
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [proposal()]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": StubEngine(script)},
            remote_factory=remote_factory,
        )
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host,
            self.repo.as_posix(), self.project)
        # Delivery binds the PR to the project's catalog repository identity;
        # set it on this disposable project only.
        self.admin.execute(
            "UPDATE agentos.projects SET provider=%s,provider_repository_id=%s"
            " WHERE workspace_id=%s AND id=%s",
            ("github", "123", self.scope.workspace, self.project))
        # No review_scorer.json under the test state root -> ScorerUnavailable
        # (fail-closed by design); inject the shared fake so the real scored
        # gate path runs.
        service.review_scorer = FakeGradeScorer()
        return service

    def _to_draft_ready(self, service):
        view = service.new_idea(idea_text="x", repo_root=self.repo.as_posix(),
                                engine="stub")
        mission_id = view["mission_id"]
        service.approve(mission_id=mission_id, digest=view["mission_digest"],
                        base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=mission_id)
        # Condition-driven wait with a generous hang-guard: delivery (including
        # any auto-merge reconciliation) runs inside poll(), so a slow runner
        # must be waited out rather than raced against a fixed budget.
        # MERGED: a grant-covered inline auto-merge closes the mission out in
        # the same poll. CANCELLED still settles genuine closed-PR outcomes.
        settled = ("DRAFT_READY", "FAILED", "WAITING", "RECOVERY_REQUIRED",
                   "CANCELLED", "MERGED", "RECOMPOSE_BLOCKED")
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            return last["view"] if last["view"]["state"] in settled else None

        return wait_until(reached,
                          describe=lambda: last["view"]["state"])

    def _to_fast_draft_ready(self, service):
        with patch(
            "agentos.service.policy_mod.fast_path_enabled",
            return_value=True,
        ):
            return self._to_draft_ready(service)

    def _mechanical_ready(self, remote):
        """Deliver without a grant, then enable observation of the stale PR."""
        service = self._service(remote)
        service.merge_grants.set(active=False, scope="test setup",
                                granted_by="brian", repos=[])
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        remote.base = _git(self.repo, "rev-parse", "HEAD")
        service.merge_grants.set(active=True, scope="redelivery test",
                                granted_by="brian", repos=["t/t"])
        return service, view

    @staticmethod
    def _redelivery_receipts(service, effect):
        return [n for n in service.graph.nodes_of_type("Receipt", limit=1000)
                if n.payload.get("effect") == effect]

    @staticmethod
    def _answer_observed_delivery(service, mission_id, *, choice="resume"):
        observed = service.observe_draft_ready(mission_id)
        decision_id = observed["decision_id"]
        return observed, service.answer_decision(
            decision_id=decision_id, choice=choice, approver="brian")

    def test_close_out_records_merged_detail_and_reclaims_worktree(self):
        """The close-out is a recorded merge_finalized transition with
        close_out="merged", the worktree is reclaimed, and a repeat
        finalize is a no-op."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "MERGED")
        events = [n for n in service.graph.nodes_of_type("Event", limit=500)
                  if n.payload.get("kind") == "workflow.transition"
                  and n.payload.get("mission") == view["mission_id"]
                  and n.payload.get("trigger") == "merge_finalized"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["detail"]["close_out"], "merged")
        runs = [n for n in service.graph.nodes_of_type("Run", limit=10)]
        worktree = Path(runs[-1].payload["allocation"]["worktree_path"])
        self.assertFalse(worktree.exists(),
                         "close-out reclaims the merged worktree")
        self.assertFalse(service._finalize_merged(view["mission_id"]))

    def test_close_out_records_exactly_one_merge_memory(self):
        """A mission that auto-merges to MERGED leaves one bounded merge
        memory carrying the goal and PR/commit identity."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "MERGED")
        merges = [
            node for node in service.graph.nodes_of_type("Memory", limit=100)
            if node.payload.get("kind") == "merge"
            and node.payload.get("source", {}).get("mission_id")
            == view["mission_id"]
        ]
        self.assertEqual(len(merges), 1)
        memory = merges[0]
        statement = memory.payload["statement"]
        goal = view["mission"]["goal"]
        self.assertIn(goal[:80], statement)
        # StubRemote ships PR #7 and a 40-char merge sha.
        self.assertIn("PR #7", statement)
        self.assertIn("commit ffffffffffff", statement)
        self.assertLessEqual(len(statement), 400)
        # Scope matches the mission's observed repo root (may be the
        # /private/tmp form on macOS; compare to the mission, not the
        # fixture path).
        self.assertEqual(
            memory.payload["scope"]["repo_root"],
            view["mission"]["repository"]["root"])
        self.assertIn("merge", memory.payload["tags"])
        # A second finalize must not append another memory.
        self.assertFalse(service._finalize_merged(view["mission_id"]))
        still = [
            node for node in service.graph.nodes_of_type("Memory", limit=100)
            if node.payload.get("kind") == "merge"
            and node.payload.get("source", {}).get("mission_id")
            == view["mission_id"]
        ]
        self.assertEqual(len(still), 1)

    def test_close_out_survives_merge_memory_write_failure(self):
        """Memory is best-effort: a writer boom must leave the mission MERGED."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])

        def boom(*args, **kwargs):
            raise RuntimeError("memory backend down")

        service._record_merge_memory = boom
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "MERGED")
        self.assertEqual(
            [node for node in service.graph.nodes_of_type("Memory", limit=100)
             if node.payload.get("kind") == "merge"],
            [])

    def test_repeated_draft_observation_failure_leaves_durable_record_and_continues(self):
        """A draft whose observation keeps failing across fast-cleanup ticks
        must leave a findable draft.observe.degraded Event instead of only
        a printed traceback, and the loop keeps retrying afterward — the
        AR-1 class remedy from the 2026-08-03 silent-except inventory."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_fast_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        mission_id = view["mission_id"]

        real_observe = service.observe_draft_ready
        calls = {"n": 0}

        def flaky_observe(mission_id_arg, **kwargs):
            calls["n"] += 1
            if calls["n"] <= DRAFT_OBSERVE_FAILURE_THRESHOLD:
                raise RuntimeError("stub observation failure")
            return real_observe(mission_id_arg, **kwargs)

        service.observe_draft_ready = flaky_observe

        driver = Driver(service, interval=0)
        driver._next_fast_cleanup_at = 0
        ticks = 0

        def tick(_timeout):
            nonlocal ticks
            ticks += 1
            driver._next_fast_cleanup_at = 0
            if ticks > DRAFT_OBSERVE_FAILURE_THRESHOLD:
                driver.stop()

        driver._stop_event.wait = tick
        with patch("agentos.server.policy_api.fast_path_enabled",
                   return_value=True), \
                patch("agentos.server.traceback.print_exc"):
            driver.run()

        # The loop kept retrying every tick, past the threshold, without
        # ever raising out of the Driver.
        self.assertGreater(calls["n"], DRAFT_OBSERVE_FAILURE_THRESHOLD)
        markers = [
            node for node in service.graph.nodes_of_type("Event", limit=100)
            if node.payload.get("kind") == "draft.observe.degraded"
            and node.payload.get("mission_id") == mission_id
        ]
        self.assertEqual(len(markers), 1)
        self.assertEqual(markers[0].payload["consecutive_failures"],
                         DRAFT_OBSERVE_FAILURE_THRESHOLD)
        linked = [
            node for _, node in service.graph.neighbors(
                mission_id, edge_type="produced", direction="out")
            if node.payload.get("kind") == "draft.observe.degraded"
        ]
        self.assertEqual(len(linked), 1)

    def test_close_out_commits_even_when_cleanup_is_poisoned(self):
        """The transition commits FIRST: a legacy/moved-repo allocation that
        makes cleanup blow up must not wedge the close-out (or a sweep)."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        with patch.object(service, "_worktree_manager",
                          side_effect=RuntimeError("repository moved")):
            result = service.merge_delivered(view["mission_id"],
                                             delegated_by="brian")
        self.assertTrue(result["merged"], result)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "MERGED")
        self.assertEqual(shown["displayed_state"], "MERGED")

    def test_unmerged_draft_ready_cancel_still_requires_reference(self):
        """close-out never weakens the supersession contract: cancelling an
        UNMERGED draft still demands a superseded_by reference."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        with self.assertRaises(Exception) as ctx:
            service.cancel(view["mission_id"])
        self.assertIn("reference_required", str(ctx.exception))

    def test_merge_busy_when_repo_lock_held_and_blocking_wait_rechecks_state(self):
        """The per-repo merge mutex: wait=False yields merge_busy instead of
        stalling, and a blocking waiter RE-CHECKS state after the lock — a
        supersession landed during the wait must not be overridden."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        root = str(service.graph.require(
            view["mission_id"]).payload["repository"]["root"])
        lock = service._repo_merge_lock(root)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            # wait=False must report busy — probed from ANOTHER thread (the
            # lock is an RLock for reconciliation recursion, so a same-thread
            # probe would just re-enter).
            import threading as _threading
            busy_out = {}

            def _probe():
                busy_out["r"] = service.merge_delivered(
                    view["mission_id"], delegated_by="brian", wait=False)

            probe = _threading.Thread(target=_probe)
            probe.start()
            probe.join(timeout=10)
            self.assertEqual(busy_out.get("r"),
                             {"merged": False, "reason": "merge_busy"})
            self.assertEqual(remote.merge_calls, 0)

            # A blocking waiter queued behind the lock…
            outcome = {}
            waiter_entered = _threading.Event()

            def _waiter():
                waiter_entered.set()
                try:
                    outcome["result"] = service.merge_delivered(
                        view["mission_id"], delegated_by="brian")
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = exc

            waiter = _threading.Thread(target=_waiter)
            waiter.start()
            self.assertTrue(waiter_entered.wait(10),
                            "waiter never attempted the locked merge")
            self.assertTrue(waiter.is_alive(), "waiter should be blocked")
            # …while it waits, the mission is superseded (a PR URL is a
            # legal supersession reference; the stub Oracle is single-shot
            # so a second mission is not available here).
            service.cancel(view["mission_id"],
                           superseded_by="https://github.com/t/t/pull/999",
                           reason={"tag": "base_moved"})
        finally:
            lock.release()
        waiter.join(timeout=10)
        self.assertFalse(waiter.is_alive())
        error = outcome.get("error")
        self.assertIsNotNone(error, outcome)
        # The native store re-reads the mission row after the lock and
        # refuses the superseded Build with its typed state refusal.
        self.assertIn("storage.delivery_state_changed", str(error))
        self.assertEqual(remote.merge_calls, 0,
                         "a superseded mission must never merge")

    def test_observation_requests_one_explicit_merge_without_retrying(self):
        """A clean OPEN PR becomes one exact owner choice, not a replay."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        # Deliver WITHOUT a grant (no inline merge), then enable it —
        # exactly the stranded-unmerged shape a busy-skip would leave.
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        self.assertEqual(remote.merge_calls, 0)
        service.merge_grants.set(active=True, scope="retry", granted_by="brian",
                                repos=["t/t"])
        result = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(result["reason"], "delivery_recovery_requested")
        self.assertTrue(result["read_only"])
        self.assertFalse(result["automatic_action"])
        self.assertEqual(remote.merge_calls, 0)
        decision = next(d for d in service.open_decisions()
                        if d["decision_id"] == result["decision_id"])
        self.assertEqual(decision["kind"], "delivery_recovery")
        self.assertEqual(decision["option_labels"], {
            "resume": "Merge once", "defer": "Keep open"})
        answered = service.answer_decision(
            decision_id=result["decision_id"], choice="resume",
            approver="brian")
        self.assertTrue(answered["merged"])
        self.assertEqual(remote.merge_calls, 1)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "MERGED")
        self.assertEqual(shown["displayed_state"], "MERGED")

    def test_keep_open_records_choice_and_never_mutates_delivery(self):
        """"Keep waiting" closes its own episode without repeating any
        GitHub action, but the still-blocked delivery is not thereby
        silenced forever: a later observation cycle opens a fresh episode
        (a new Decision), and that fresh episode is itself idempotent
        while it stays open."""
        remote = MechanicalRemote(self.repo, merge_state="BEHIND")
        service, view = self._mechanical_ready(remote)

        observed, shown = self._answer_observed_delivery(
            service, view["mission_id"], choice="defer")

        self.assertEqual(observed["reason"], "delivery_recovery_requested")
        self.assertEqual(shown["state"], "DRAFT_READY")
        self.assertIn("no merge or recovery runs automatically",
                      shown["blocked_reason"])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        with patch("agentos.service.time.time", return_value=time.time() + 301):
            reopened = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(reopened["reason"], "delivery_recovery_requested")
        self.assertNotEqual(reopened["decision_id"], observed["decision_id"])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        with patch("agentos.service.time.time", return_value=time.time() + 602):
            repeated = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(
            repeated["reason"], "delivery_recovery_already_recorded")
        self.assertEqual(repeated["decision_id"], reopened["decision_id"])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)

    def test_delivery_choice_refuses_a_changed_review_binding(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        service.merge_grants.set(
            active=True, scope="test", granted_by="brian", repos=["t/t"])
        observed = service.observe_draft_ready(view["mission_id"])
        decision = service.graph.require(observed["decision_id"])

        # The binding review now names another head: a later end-of-run
        # review of the same run, approving "b" * 40.
        reviews = [node for _, node in service.graph.neighbors(
            view["run_id"], edge_type="reviewed_by", direction="out")
            if node.type == "Review"]
        changed = service.graph.put_node(
            "Review", {**reviews[-1].payload, "head_commit": "b" * 40},
            {"creator": "test", "mission": view["mission_id"]})
        service.graph.put_edge(view["run_id"], changed.id, "reviewed_by")
        with self.assertRaises(Exception) as ctx:
            service.answer_decision(
                decision_id=decision.id, choice="resume", approver="brian")

        self.assertIn("storage.delivery_review_binding_mismatch", str(ctx.exception))
        self.assertEqual(remote.merge_calls, 0)

    def test_draft_aging_nudges_once_per_threshold(self):
        """An unmerged, human-gated draft re-notifies at 24h/72h/7d —
        exactly once per threshold (receipt-keyed dedup), never for
        grant-covered repos, never before the first threshold."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        mission_id = view["mission_id"]

        class RecordingChannel:
            channel_id = "recording"

            def __init__(self):
                self.sent = []

            def push_decision(self, decision):  # pragma: no cover
                self.sent.append(("decision", decision))

            def push_state(self, notification):
                self.sent.append(("state", dict(notification)))

        channel = RecordingChannel()
        service.notifier.channels = [channel]

        def _age_to(seconds):
            from agentos.ids import utc_now as _now  # noqa: F401
            import datetime
            stamp = (datetime.datetime.now(datetime.timezone.utc)
                     - datetime.timedelta(seconds=seconds)).isoformat()
            # The disposable project's mission row, aged in place.
            self.admin.execute(
                "UPDATE agentos.missions SET updated_at=%s"
                " WHERE workspace_id=%s AND project_id=%s AND id=%s",
                (stamp, self.scope.workspace, self.project, mission_id))

        def _aging_receipts():
            return [n for n in service.graph.nodes_of_type(
                "Receipt", limit=500)
                if n.payload.get("effect") == "state_notification"
                and n.payload.get("mission") == mission_id
                and str(n.payload.get("transition") or "").startswith("aging-")]

        # fresh: below every threshold → nothing
        service.nudge_draft_aging(mission_id)
        self.assertEqual(len(_aging_receipts()), 0)
        # 25h old: the 24h threshold fires once, repeat call is deduped
        _age_to(25 * 3600)
        service.nudge_draft_aging(mission_id)
        service.nudge_draft_aging(mission_id)
        receipts = _aging_receipts()
        self.assertEqual(
            [r.payload["transition"] for r in receipts], ["aging-24h"])
        # 4 days old: the 72h threshold fires (24h already recorded)
        _age_to(4 * 86400)
        service.nudge_draft_aging(mission_id)
        transitions = sorted(r.payload["transition"]
                             for r in _aging_receipts())
        self.assertEqual(transitions, ["aging-24h", "aging-72h"])
        # grant-covered repos never age-nudge
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        _age_to(8 * 86400)
        service.nudge_draft_aging(mission_id)
        self.assertEqual(len(_aging_receipts()), 2)
        # Turning off automatic merge makes the covered draft human-gated
        # again, so its next outstanding aging threshold must surface.
        self.automerge_enabled = False
        service.nudge_draft_aging(mission_id)
        transitions = sorted(r.payload["transition"]
                             for r in _aging_receipts())
        self.assertEqual(transitions, ["aging-24h", "aging-72h", "aging-7d"])

    def test_no_grant_means_no_merge(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        self.assertEqual(remote.merge_calls, 0)

    def test_disabled_policy_blocks_automatic_merge_but_not_operator_merge(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        grant = service.merge_grants.set(
            active=True, scope="test batch", granted_by="brian",
            repos=["t/t"],
        )
        self.automerge_enabled = False
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        self.assertEqual(remote.merge_calls, 0)

        observed = service.observe_draft_ready(view["mission_id"])
        self.assertTrue(observed["read_only"])
        self.assertEqual(observed["reason"], "automerge_disabled")
        self.assertEqual(remote.merge_calls, 0)

        # Authority is checked again at the final mutation boundary, not only
        # when the repo lock is entered.
        # The native attempt reads the grant when it is requested, when it
        # takes the merge lock, and again before the provider call; the third
        # read finds it gone and the attempt records a stale-grant blockage.
        with patch.object(
            service.merge_grants, "automatic",
            side_effect=[grant, grant, None],
        ), recorded_blockages(service) as recorded:
            automatic = service.merge_delivered(
                view["mission_id"], delegated_by="stale grant",
                automatic=True)
        self.assertEqual(automatic["reason"], "delivery_attempt_recorded")
        self.assertEqual(len(recorded), 1, recorded)
        self.assertIn("storage.delivery_merge_grant_stale", recorded[0]["detail"])
        self.assertEqual(remote.merge_calls, 0)

        # The native store allows one attempt per reviewed head, so the
        # explicit operator merge is proven on a second Build.
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        result = service.merge_delivered(
            view["mission_id"], delegated_by="brian (explicit operator)")
        self.assertTrue(result["merged"], result)
        self.assertEqual(remote.merge_calls, 1)

    def test_stale_observation_never_pushes_before_owner_choice(self):
        remote = MechanicalRemote(self.repo, merge_state="DIRTY")
        service, view = self._mechanical_ready(remote)
        with patch.object(service, "_worktree_manager") as manager:
            result = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(result["reason"], "delivery_recovery_requested")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.rollback_calls, 0)
        self.assertEqual(remote.merge_calls, 0)
        decision = service.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        self.assertEqual(decision.payload["option_labels"], {
            "resume": "Land on current main", "defer": "Keep waiting"})

    @patch.object(MissionService, "_attempt_baselines_conflict_resolution", return_value=None)
    def test_conflicting_delivered_pr_opens_exactly_one_land_or_wait_decision(self, _no_mechanical_repair):
        """A grant repo whose delivered PR GitHub reports CONFLICTING gets
        exactly one open Land-on-current-main/Keep-waiting Decision, and
        repeated observation cycles never raise a second one while it stays
        open — the stalled-delivery-is-never-silent contract. Mechanical
        repairs have separate Git fixtures; this case stays unresolved."""
        remote = MechanicalRemote(self.repo, mergeable="CONFLICTING")
        service, view = self._mechanical_ready(remote)
        now = time.time()
        # The pacing check compares the service clock with the observation
        # time the database records; pin both so a real second boundary
        # between them cannot make a cycle look 299 seconds old.
        with patch("agentos.service.time.time", return_value=now), \
                patch("agentos.storage.delivery_polling.database_epoch",
                      return_value=int(now)), \
                patch.object(service, "_worktree_manager") as manager:
            first = service.observe_draft_ready(view["mission_id"])
        manager.assert_not_called()
        self.assertEqual(first["reason"], "delivery_recovery_requested")
        decision = service.graph.require(first["decision_id"])
        self.assertEqual(decision.payload["kind"], "delivery_recovery")
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        self.assertEqual(decision.payload["option_labels"], {
            "resume": "Land on current main", "defer": "Keep waiting"})
        for cycle in range(1, 4):
            with patch("agentos.service.time.time",
                       return_value=now + cycle * 300), \
                    patch("agentos.storage.delivery_polling.database_epoch",
                          return_value=int(now) + cycle * 300), \
                    patch.object(service, "_worktree_manager") as manager:
                again = service.observe_draft_ready(view["mission_id"])
            manager.assert_not_called()
            self.assertEqual(
                again["reason"], "delivery_recovery_already_recorded")
            self.assertEqual(again["decision_id"], first["decision_id"])
        open_recover_decisions = [
            d for d in service.open_decisions()
            if d.get("kind") == "delivery_recovery"
            and d.get("option_labels", {}).get("resume")
            == "Land on current main"]
        self.assertEqual(len(open_recover_decisions), 1)

    @staticmethod
    def _resolution_events(service, run_id):
        return [
            node for _, node in service.graph.neighbors(
                run_id, edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind")
            == "delivery.baselines_conflict_resolution"]

    def test_foreign_landing_holder_yields_merge_busy(self):
        """A landing held by ANOTHER writer (operator verb, deployer,
        interactive mergepr) surfaces through the same merge_busy return
        the in-process mutex uses — the flock layer of LandingMutex."""
        from agentos import landing as landing_mod
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        root = str(service.graph.require(
            view["mission_id"]).payload["repository"]["root"])
        key = service._repository_authority(root)
        handle = landing_mod.acquire(
            key, state_root=service.state_root,
            owner={"kind": "operator", "verb": "landclean"}, blocking=False)
        self.assertIsNotNone(handle)
        try:
            result = service.merge_delivered(
                view["mission_id"], delegated_by="brian", wait=False)
            self.assertEqual(result, {"merged": False, "reason": "merge_busy"})
            self.assertEqual(remote.merge_calls, 0)
        finally:
            handle.release()

    def test_landing_busy_decline_keeps_the_one_shot_attempt(self):
        """A baselines-conflict resolution declined because a landing is in
        flight records reason=landing_busy WITHOUT attempted_head, so the
        fail-closed one-attempt doctrine is not consumed: once the landing
        releases, the next observation still resolves and pushes."""
        from agentos import landing as landing_mod
        regenerated = [{"subject": "repo", "measure": "near_clone_lines",
                        "recorded_candidate": 10, "recorded_base": 12,
                        "regenerated": 12}]
        remote = BaselinesConflictRemote(self.repo, gate_evidence={
            "disposition": "green", "exit_code": 0, "prospective": "c" * 40,
            "baseline_regeneration": regenerated,
            "verification_observations": [], "output": ""})
        service, view = self._mechanical_ready(remote)
        root = str(service.graph.require(
            view["mission_id"]).payload["repository"]["root"])
        key = service._repository_authority(root)
        handle = landing_mod.acquire(
            key, state_root=service.state_root,
            owner={"kind": "deploy_drift"}, blocking=False)
        self.assertIsNotNone(handle)
        try:
            service.observe_draft_ready(view["mission_id"])
        finally:
            handle.release()
        self.assertEqual(remote.push_calls, 0)
        run_id = service.graph.require(view["mission_id"])
        events = self._resolution_events(
            service, service.show(view["mission_id"])["run_id"])
        busy = [e for e in events
                if e.payload.get("reason") == "landing_busy"]
        self.assertEqual(len(busy), 1)
        self.assertNotIn("attempted_head", busy[0].payload)

        with patch("agentos.service.time.time",
                   return_value=time.time() + 400):
            result = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(result["reason"], "baselines_conflict_resolved")
        self.assertEqual(remote.push_calls, 1)

    def test_baselines_only_conflict_pushes_once_with_recorded_evidence(self):
        """A CONFLICTING PR whose conflict the shared compose-side seam
        resolved as baselines-only, with the mission's own recorded lanes
        green on the merged tree, gets exactly one push to the PR branch
        (never main) and a graph Event naming the regenerated values and
        the lane results — no operator door."""
        regenerated = [{"subject": "repo", "measure": "near_clone_lines",
                        "recorded_candidate": 10, "recorded_base": 12,
                        "regenerated": 12}]
        lanes = [{"argv": ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
                  "exit_code": 0, "stdout_tail": "", "stderr_tail": ""}]
        remote = BaselinesConflictRemote(self.repo, gate_evidence={
            "disposition": "green", "exit_code": 0, "prospective": "c" * 40,
            "baseline_regeneration": regenerated,
            "verification_observations": lanes, "output": ""})
        service, view = self._mechanical_ready(remote)

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "baselines_conflict_resolved")
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(remote.pushed_heads, ["c" * 40])
        # The gate ran the mission's OWN recorded verification lanes.
        recorded = [list(argv) for argv in service.graph.require(
            view["mission_id"]).payload["verification_commands"]]
        self.assertTrue(recorded)
        self.assertEqual(remote.verification_commands_calls, [recorded])
        events = self._resolution_events(service, view["run_id"])
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["outcome"], "pushed")
        self.assertEqual(payload["attempted_head"], result["attempted_head"])
        self.assertEqual(payload["pushed_head"], "c" * 40)
        self.assertEqual(payload["resolution"], "baseline_regeneration")
        self.assertEqual(payload["regenerated"], regenerated)
        self.assertEqual(payload["conflicts"], [RATCHET_BASELINES_PATH])
        self.assertEqual(payload["lane_results"], [
            {"argv": ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
             "exit_code": 0}])
        # The durable retarget lets the existing merge path land the pushed
        # head later; landing itself stays with automerge/branch protection.
        retargets = self._redelivery_receipts(service, "merge_reconciliation")
        self.assertEqual(len(retargets), 1)
        self.assertEqual(retargets[0].payload["reconciled_head"], "c" * 40)
        self.assertEqual(retargets[0].payload["push"], "ok")
        self.assertEqual(
            [d for d in service.open_decisions()
             if d.get("kind") == "delivery_recovery"], [])
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")

    def test_mixed_conflict_keeps_decision_flow_with_zero_pushes(self):
        """Conflicts touching any path beyond the baselines file leave
        today's behavior exactly: the Land-or-Wait door opens, nothing is
        pushed. Exercised through the settlement sweep so the fast-mode
        observation path is covered too."""
        remote = BaselinesConflictRemote(self.repo, gate_evidence={
            "disposition": "textual_conflicts", "exit_code": 1,
            "prospective": None, "output": "conflict",
            "conflicts": [RATCHET_BASELINES_PATH, "agentos/service.py"]})
        service, view = self._mechanical_ready(remote)

        result = service.observe_draft_ready(
            view["mission_id"], settlement_only=True)

        self.assertEqual(result["reason"], "delivery_recovery_requested")
        self.assertEqual(remote.push_calls, 0)
        decision = service.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        events = self._resolution_events(service, view["run_id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["outcome"], "declined")
        self.assertEqual(events[0].payload["reason"],
                         "conflicts_not_baselines_only")
        self.assertEqual(
            self._redelivery_receipts(service, "merge_reconciliation"), [])

    def test_red_lanes_after_regeneration_never_push(self):
        """A baselines-only conflict whose regenerated composition fails
        the mission's own lanes stays with the operator: no push, the
        decision flow untouched, the red lane recorded."""
        lane = ["python3", "-m", "unittest", "tests.test_x"]
        remote = BaselinesConflictRemote(self.repo, gate_evidence={
            "disposition": "verification_failed", "exit_code": 1,
            "prospective": "c" * 40,
            "baseline_regeneration": [
                {"subject": "repo", "measure": "near_clone_lines",
                 "recorded_candidate": 10, "recorded_base": 12,
                 "regenerated": 12}],
            "verification_observations": [
                {"argv": lane, "exit_code": 1,
                 "stdout_tail": "", "stderr_tail": "red"}],
            "verification_command": lane, "verification_exit_code": 1,
            "output": "red"})
        service, view = self._mechanical_ready(remote)

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "delivery_recovery_requested")
        self.assertEqual(remote.push_calls, 0)
        decision = service.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        events = self._resolution_events(service, view["run_id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["outcome"], "declined")
        self.assertEqual(events[0].payload["reason"], "verification_failed")
        self.assertEqual(events[0].payload["lane_results"],
                         [{"argv": lane, "exit_code": 1}])
        self.assertEqual(
            self._redelivery_receipts(service, "merge_reconciliation"), [])

    def test_same_head_second_conflict_goes_to_the_operator(self):
        """One mechanical attempt per (PR, head): after a successful push,
        a repeat CONFLICTING observation on the same recorded head never
        classifies or pushes again — it opens the operator door."""
        remote = BaselinesConflictRemote(self.repo, gate_evidence={
            "disposition": "green", "exit_code": 0, "prospective": "c" * 40,
            "baseline_regeneration": [
                {"subject": "repo", "measure": "near_clone_lines",
                 "recorded_candidate": 10, "recorded_base": 12,
                 "regenerated": 12}],
            "verification_observations": [
                {"argv": ["/usr/bin/true"], "exit_code": 0,
                 "stdout_tail": "", "stderr_tail": ""}],
            "output": ""})
        service, view = self._mechanical_ready(remote)

        first = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(first["reason"], "baselines_conflict_resolved")
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(remote.gate_calls, 1)

        with patch("agentos.service.time.time",
                   return_value=time.time() + 600):
            second = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(second["reason"], "delivery_recovery_requested")
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(remote.gate_calls, 1)
        decision = service.graph.require(second["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        self.assertEqual(len(
            self._resolution_events(service, view["run_id"])), 1)

    def test_mergeable_delivered_pr_produces_no_conflict_decision(self):
        """A cleanly mergeable delivered PR never reaches the CONFLICTING/
        automerge-blocked Land-or-Wait machinery."""
        remote = MechanicalRemote(self.repo, mergeable="MERGEABLE",
                                  merge_state="CLEAN")
        service, view = self._mechanical_ready(remote)
        result = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(result["reason"], "delivery_recovery_requested")
        decisions = [d for d in service.open_decisions()
                    if d.get("kind") == "delivery_recovery"]
        self.assertNotIn(
            "Land on current main",
            [d.get("option_labels", {}).get("resume") for d in decisions])

    def test_mergeable_grant_covered_pr_merges_without_any_decision(self):
        """The plainly happy path: a grant-covered, cleanly mergeable
        delivery merges inline with zero Decisions of any kind."""
        remote = MechanicalRemote(self.repo)
        # The native merge binds the observed base, so the remote names one.
        remote.base = _git(self.repo, "rev-parse", "HEAD")
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "MERGED")
        self.assertEqual(service.open_decisions(), [])

    def test_grant_auto_merges_exact_head_with_receipt(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        grant = service.merge_grants.set(
            active=True, scope="test batch", granted_by="brian",
            repos=["t/t"],
        )
        self.assertTrue(grant["active"])
        view = self._to_draft_ready(service)
        # The merge closes the mission out as canonical MERGED.
        self.assertEqual(view["state"], "MERGED")
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["displayed_state"], "MERGED")
        self.assertEqual(remote.merge_calls, 1)
        receipts = [n for n in service.graph.nodes_of_type("Receipt", limit=50)
                    if n.payload.get("effect") == "merge"]
        self.assertEqual(len(receipts), 1)
        self.assertIn("brian", receipts[0].payload["delegated_by"])
        # idempotent: a repeat merge call after close-out is absorbed by the
        # receipt exactly as it was before close-out existed
        result = service.merge_delivered(view["mission_id"], delegated_by="x")
        self.assertEqual(result["reason"], "already_merged")
        self.assertEqual(remote.merge_calls, 1)
        # close-out is final: the native workflow store refuses retry_run
        with self.assertRaises(Exception) as ctx:
            service.retry_run(view["mission_id"])
        self.assertIn("storage.run_retry_workflow_changed", str(ctx.exception))

    def test_grant_without_repos_covers_nothing(self):
        """Legacy/unscoped grants fail closed — auto-merge requires the
        delivery repo to be explicitly named."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="legacy", granted_by="brian")
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        self.assertEqual(remote.merge_calls, 0)

    def test_grant_for_other_repo_does_not_merge(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="home repo only",
                                granted_by="brian", repos=["btmerr/agent-os-v1"])
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        self.assertEqual(remote.merge_calls, 0)

    def test_failed_explicit_merge_is_not_replayed_when_state_later_changes(self):
        remote = MechanicalRemote(self.repo, merge_state="CLEAN")
        remote.merge_error = RuntimeError("gh down")
        service, view = self._mechanical_ready(remote)
        with recorded_blockages(service) as recorded:
            clean, attempted = self._answer_observed_delivery(
                service, view["mission_id"])
        self.assertEqual(clean["reason"], "delivery_recovery_requested")
        # The merge call itself failed, so the native store cannot know what
        # GitHub did: the outcome stays unsettled and is never repeated.
        self.assertEqual(len(recorded), 1, recorded)
        self.assertFalse(recorded[0]["merged"])
        self.assertEqual(recorded[0]["reason"], "delivery_outcome_unsettled")
        self.assertIn("gh down", recorded[0]["detail"])
        self.assertIn("will not repeat", attempted["blocked_reason"])
        self.assertEqual(remote.merge_calls, 1)
        self.assertEqual(
            service.show(view["mission_id"])["state"], "DRAFT_READY")
        remote.merge_state = "UNSTABLE"
        remote.merge_error = None
        with patch("agentos.service.time.time", return_value=time.time() + 300), \
                patch.object(service, "_worktree_manager") as manager:
            stale = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(stale["reason"], "delivery_recovery_already_recorded")
        manager.assert_not_called()
        self.assertEqual(remote.merge_calls, 1)
        self.assertEqual(remote.push_calls, 0)

    def test_observation_is_strictly_grant_scoped(self):
        remote = MechanicalRemote(self.repo, mergeable="CONFLICTING")
        service = self._service(remote)
        view = self._to_draft_ready(service)
        remote.base = _git(self.repo, "rev-parse", "HEAD")
        service.merge_grants.set(active=True, scope="wrong repository",
                                granted_by="brian", repos=["other/repo"])
        with patch.object(service, "_worktree_manager") as manager:
            result = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(result["reason"], "grant_ineligible")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)
        observations = [
            node for _, node in service.graph.neighbors(
                view["run_id"], edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "delivery.pull_request_observed"
        ]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0].payload["readiness"], "conflicting")
        self.assertTrue(observations[0].payload["read_only"])
        hint = service.recovery_hint(view["mission_id"])
        self.assertIsNone(hint["recommended_action"])
        self.assertIn("conflicts with its base branch", hint["reason"])

        remote.mergeable = "UNKNOWN"
        remote.merge_state = "UNKNOWN"
        with patch("agentos.service.time.time",
                   return_value=time.time() + 301):
            inconclusive = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(inconclusive["reason"], "grant_ineligible")
        self.assertIn(
            "conflicts with its base branch",
            service.recovery_hint(view["mission_id"])["reason"])

        remote.mergeable = "MERGEABLE"
        remote.merge_state = "CLEAN"
        with patch("agentos.service.time.time",
                   return_value=time.time() + 602):
            cleared = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(cleared["reason"], "grant_ineligible")
        self.assertTrue(
            service.recovery_hint(view["mission_id"])["reason"].startswith(
                "No recovery action"))
        observations = [
            node for _, node in service.graph.neighbors(
                view["run_id"], edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "delivery.pull_request_observed"
        ]
        self.assertEqual(
            [node.payload["readiness"] for node in observations],
            ["conflicting", "unknown", "clear"])
        with patch("agentos.service.time.time",
                   return_value=time.time() + 903):
            service.observe_draft_ready(view["mission_id"])
        self.assertEqual(len([
            node for _, node in service.graph.neighbors(
                view["run_id"], edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "delivery.pull_request_observed"
        ]), 3)

    def test_changed_pull_request_head_warns_until_exact_head_is_clean(self):
        remote = MechanicalRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        service.merge_grants.set(active=True, scope="wrong repository",
                                granted_by="brian", repos=["other/repo"])
        remote.observe_pull_request = lambda record: {
            "state": "OPEN",
            "head_commit": "b" * 40,
            "mergeable": "MERGEABLE",
            "merge_state_status": "CLEAN",
        }

        service.observe_draft_ready(view["mission_id"])

        hint = service.recovery_hint(view["mission_id"])
        self.assertIsNone(hint["recommended_action"])
        self.assertIn("head changed after review", hint["reason"])
        remote.observe_pull_request = lambda record: {
            "state": "OPEN",
            "head_commit": record.head_commit,
            "mergeable": "MERGEABLE",
            "merge_state_status": "CLEAN",
        }
        with patch("agentos.service.time.time",
                   return_value=time.time() + 301):
            service.observe_draft_ready(view["mission_id"])
        self.assertTrue(
            service.recovery_hint(view["mission_id"])["reason"].startswith(
                "No recovery action"))

    def test_foreign_merged_observation_appends_one_read_only_receipt(self):
        remote = StubRemote(self.repo, live_state="MERGED",
                            merge_commit="e" * 40)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        with patch.object(service, "_worktree_manager") as manager:
            first = service.observe_draft_ready(view["mission_id"])
            second = service.observe_draft_ready(view["mission_id"])
        self.assertTrue(first["merged"])
        # The first observation finalized the mission (foreign merges close
        # out too — close-out is local bookkeeping, not a remote action), so
        # the second observation finds it no longer DRAFT_READY.
        self.assertEqual(second["reason"], "state_ineligible")
        # Cleanup is guarded: the mocked manager's allocation_root never
        # matches, so no worktree was actually removed.
        manager.return_value.cleanup.assert_not_called()
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        receipts = [n for n in service.graph.nodes_of_type("Receipt", limit=100)
                    if n.payload.get("effect") == "merge"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].payload["repository"], "t/t")
        self.assertEqual(receipts[0].payload["url"], "https://example.test/pr/7")
        self.assertEqual(receipts[0].payload["sha"], "e" * 40)
        self.assertTrue(receipts[0].payload["read_only"])
        self.assertEqual(receipts[0].payload["observed_via"], "gh")
        self.assertEqual(service.show(view["mission_id"])["displayed_state"],
                         "MERGED")

    def test_unreviewed_exact_head_external_merge_is_recorded_read_only(self):
        remote = StubRemote(
            self.repo, live_state="MERGED", merge_commit="e" * 40)
        service = self._service(remote)
        view = self._to_fast_draft_ready(service)
        reviews = [
            node for _, node in self.graph.neighbors(
                view["run_id"], edge_type="reviewed_by", direction="out")
            if node.type == "Review"
        ]
        self.assertEqual(reviews, [])

        result = service.observe_draft_ready(view["mission_id"])

        self.assertTrue(result["merged"])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        receipts = [
            node for node in self.graph.nodes_of_type("Receipt", limit=100)
            if node.payload.get("effect") == "merge"
            and node.payload.get("run") == view["run_id"]
        ]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0].payload["read_only"])
        self.assertEqual(
            service.show(view["mission_id"])["displayed_state"], "MERGED")

    def test_merged_changed_head_opens_one_needs_you_decision(self):
        """A GitHub merge cannot silently extend review authority to a
        different head. One durable decision keeps the Build in Needs You;
        no merge Receipt or MERGED transition is recorded."""
        remote = StubRemote(
            self.repo, live_state="MERGED", merge_commit="e" * 40,
            live_head="b" * 40,
            pr_url="https://github.com/t/t/pull/7")
        service = self._service(remote)
        view = self._to_fast_draft_ready(service)

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(
            result["reason"], "merged_head_mismatch_decision_requested")
        self.assertEqual(result["observed_head"], "b" * 40)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["automatic_action"])
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")
        self.assertIsNone(service._receipt_for(view["run_id"], "merge"))
        transitions_for_mission = [
            node for node in service.graph.nodes_of_type("Event", limit=500)
            if node.payload.get("kind") == "workflow.transition"
            and node.payload.get("mission") == view["mission_id"]
        ]
        self.assertFalse(any(
            node.payload.get("state") == "MERGED"
            for node in transitions_for_mission))
        decisions = [
            item for item in service.open_decisions()
            if item.get("mission_id") == view["mission_id"]
        ]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["kind"], "merged_head_mismatch")
        self.assertEqual(decisions[0]["options"], ["supersede"])
        self.assertEqual(
            decisions[0]["option_labels"]["supersede"],
            "Retire as superseded")
        build = BuildProduct(service).get(view["mission_id"])
        self.assertEqual(build["state"], "Needs you")
        self.assertTrue(build["needs_you"])
        self.assertEqual(
            build["current_action"]["decision_id"], result["decision_id"])

        # A fresh service instance and settlement-style reconciliation reuse
        # the same graph Decision. No restart can multiply the card.
        restarted = self._service(remote)
        with patch("agentos.service.time.time", return_value=time.time() + 301):
            repeated = restarted.observe_draft_ready(
                view["mission_id"], settlement_only=True)
        self.assertEqual(
            repeated["reason"],
            "merged_head_mismatch_decision_already_recorded")
        self.assertEqual(repeated["decision_id"], result["decision_id"])
        mismatch_decisions = [
            node for node in service.graph.nodes_of_type("Decision", limit=100)
            if node.payload.get("kind") == "merged_head_mismatch"
            and node.payload.get("run_id") == view["run_id"]
        ]
        self.assertEqual(len(mismatch_decisions), 1)

    def test_owner_can_retire_changed_merged_head_as_superseded(self):
        """The sole answer cites the real PR as supersession lineage. It
        cancels the recorded attempt without creating a merge claim, and the
        answer cannot execute twice."""
        pr_url = "https://github.com/t/t/pull/7"
        remote = StubRemote(
            self.repo, live_state="MERGED", merge_commit="e" * 40,
            live_head="b" * 40, pr_url=pr_url)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        observed = service.observe_draft_ready(view["mission_id"])

        settled = service.answer_decision(
            decision_id=observed["decision_id"], choice="supersede",
            approver="brian")

        self.assertEqual(settled["state"], "CANCELLED")
        self.assertEqual(settled["displayed_state"], "SUPERSEDED")
        self.assertEqual(settled["superseded_by"], pr_url)
        self.assertIsNone(service._receipt_for(view["run_id"], "merge"))
        self.assertEqual(service.open_decisions(), [])
        repeated = service.answer_decision(
            decision_id=observed["decision_id"], choice="supersede",
            approver="brian")
        self.assertEqual(repeated["state"], "CANCELLED")
        answers = service.graph.neighbors(
            observed["decision_id"], edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)

    def test_supersede_answer_withdraws_a_stranded_delivery_recovery_decision(self):
        """A DRAFT_READY mission can carry two open Decisions at once: an
        earlier delivery_recovery card from a stalled-open observation, and
        a later merged_head_mismatch card from a changed-head observation.
        Answering the merged_head_mismatch card with 'supersede' cancels the
        mission through cancel()'s DRAFT_READY (supersede) branch; the
        delivery_recovery card must not be left stranded open behind it."""
        pr_url, remote, service, view = self._open_pr_with_grant()

        recovery = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(recovery["reason"], "delivery_recovery_requested")
        recovery_decision = service.graph.require(recovery["decision_id"])
        self.assertEqual(
            recovery_decision.payload["kind"], "delivery_recovery")

        remote.live_state = "MERGED"
        remote.merge_commit = "e" * 40
        remote.live_head = "b" * 40
        with patch("agentos.service.time.time", return_value=time.time() + 301):
            mismatch = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(
            mismatch["reason"], "merged_head_mismatch_decision_requested")

        open_before = sorted(
            d["kind"] for d in service.open_decisions()
            if d["mission_id"] == view["mission_id"])
        self.assertEqual(
            open_before, ["delivery_recovery", "merged_head_mismatch"])

        settled = service.answer_decision(
            decision_id=mismatch["decision_id"], choice="supersede",
            approver="brian")

        self.assertEqual(settled["state"], "CANCELLED")
        self.assertEqual(settled["superseded_by"], pr_url)
        self.assertEqual(
            [d for d in service.open_decisions()
             if d["mission_id"] == view["mission_id"]], [])
        recovery_answers = service.graph.neighbors(
            recovery_decision.id, edge_type="answers", direction="in")
        self.assertEqual(len(recovery_answers), 1)
        self.assertEqual(
            recovery_answers[0][1].payload["choice"], "withdrawn")

    def test_unreviewed_open_pr_never_reaches_grant_bound_actions(self):
        remote = StubRemote(self.repo, live_state="OPEN")
        service = self._service(remote)
        view = self._to_fast_draft_ready(service)
        service.merge_grants.set(
            active=True, scope="test", granted_by="brian", repos=["t/t"])

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "review_ineligible")
        self.assertTrue(result["read_only"])
        self.assertEqual(result["pull_request_state"], "OPEN")
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")

    def test_high_assurance_refuses_automatic_merge_but_keeps_draft(self):
        remote = StubRemote(self.repo, live_state="OPEN")
        service, view = self._mechanical_ready(remote)
        lane = {
            "workflow_mode": HIGH_ASSURANCE,
            "workflow_profile": profile(HIGH_ASSURANCE).binding(),
            "provenance": {"source": "approval_answer"},
        }
        with patch.object(
                MissionService, "_recorded_lane", return_value=lane):
            result = service.merge_delivered(
                view["mission_id"], delegated_by="agentos",
                automatic=True, wait=False)
        self.assertEqual(
            result["reason"], "high_assurance_manual_merge_required")
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(
            service.show(view["mission_id"])["state"], "DRAFT_READY")

    def _deferrals(self, service, mission_id):
        """The run's automatic-merge deferral events and its delivery episode."""
        from agentos.storage import delivery_request
        run_id = service._mission_row(mission_id)["run_id"]
        pr = next(node for _, node in service.graph.neighbors(
            run_id, edge_type="delivered_as", direction="out"))
        events = [node for _, node in service.graph.neighbors(
            run_id, edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == delivery_request.DEFERRED]
        return events, f"{run_id}:{pr.payload['head_commit']}"

    def test_release_drain_records_one_automatic_merge_deferral(self):
        remote = StubRemote(self.repo, live_state="OPEN")
        service, view = self._mechanical_ready(remote)
        with patch("agentos.core_release.release_draining", return_value=True):
            result = service.merge_delivered(
                view["mission_id"], delegated_by="agentos",
                automatic=True, wait=False)
        self.assertEqual(
            result, {"merged": False, "reason": "merge_busy", "release_drain": True})
        events, episode = self._deferrals(service, view["mission_id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "release_drain")
        self.assertEqual(events[0].payload["episode"], episode)
        self.assertNotIn("decision_id", events[0].payload)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(
            service.show(view["mission_id"])["state"], "DRAFT_READY")

    def test_project_hold_records_one_automatic_merge_deferral(self):
        import uuid
        remote = StubRemote(self.repo, live_state="OPEN")
        service, view = self._mechanical_ready(remote)
        run_id = service._mission_row(view["mission_id"])["run_id"]
        pr = next(node for _, node in service.graph.neighbors(
            run_id, edge_type="delivered_as", direction="out"))
        # Another mission's reserved attempt holds the project.
        rival = service.graph.put_node(
            "Event", {"kind": "fixture.rival_mission"}, {"creator": "fixture"})
        self.admin.execute(
            "INSERT INTO agentos.delivery_attempt_heads(workspace_id,project_id,mission_id,run_id,pr_id,"
            "attempt_id,phase,version,source_position) SELECT %s,%s,%s,%s,%s,%s,'reserved',0,max(position) "
            "FROM agentos.journal WHERE workspace_id=%s",
            (self.scope.workspace, self.project, rival.id, run_id, pr.id, str(uuid.uuid4()),
             self.scope.workspace))
        with self.assertRaises(StorageError) as held:
            service.merge_delivered(
                view["mission_id"], delegated_by="agentos",
                automatic=True, wait=False)
        self.assertEqual(str(held.exception), "storage.delivery_repository_held")
        events, episode = self._deferrals(service, view["mission_id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "repository_held")
        self.assertEqual(events[0].payload["episode"], episode)
        cards = [node for _, node in service.graph.neighbors(
            view["mission_id"], edge_type="decides", direction="in")
            if node.payload.get("kind") == "delivery_recovery"]
        self.assertEqual([card.id for card in cards], [events[0].payload["decision_id"]])
        self.assertEqual(len(service.graph.neighbors(
            cards[0].id, edge_type="answers", direction="in")), 0)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(
            service.show(view["mission_id"])["state"], "DRAFT_READY")

    def test_settlement_only_conflicting_pr_opens_a_read_only_decision(self):
        """The fast-mode settlement sweep is the ONLY observation reached
        for DRAFT_READY missions under workflow.mode=fast (the Driver's
        main per-tick loop skips DRAFT_READY entirely in that mode). A
        stalled, grant-eligible conflict must surface there too, reusing
        the mergeable/merge_state_status the read-only observation already
        fetched — no extra GitHub call — and it must still never push,
        merge, or reconcile."""
        remote = MechanicalRemote(self.repo, merge_state="DIRTY")
        service, view = self._mechanical_ready(remote)

        with patch.object(service, "_worktree_manager") as manager:
            result = service.observe_draft_ready(
                view["mission_id"], settlement_only=True)

        self.assertEqual(result["reason"], "delivery_recovery_requested")
        self.assertTrue(result["read_only"])
        manager.assert_not_called()
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.reconcile_calls, 0)
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")
        decision = service.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        self.assertEqual(decision.payload["option_labels"], {
            "resume": "Land on current main", "defer": "Keep waiting"})
        observations = [
            node for _, node in service.graph.neighbors(
                view["run_id"], edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "delivery.pull_request_observed"
        ]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0].payload["readiness"], "conflicting")
        self.assertIn(
            "conflicts with its base branch",
            service.recovery_hint(view["mission_id"])["reason"])
        # A repeated settlement sweep stays idempotent while the episode
        # is open: no second Decision, still no GitHub mutation.
        with patch("agentos.service.time.time",
                   return_value=time.time() + 300), \
                patch.object(service, "_worktree_manager") as manager:
            repeated = service.observe_draft_ready(
                view["mission_id"], settlement_only=True)
        manager.assert_not_called()
        self.assertEqual(
            repeated["reason"], "delivery_recovery_already_recorded")
        self.assertEqual(repeated["decision_id"], result["decision_id"])
        self.assertEqual(remote.push_calls, 0)

    def test_settlement_only_clean_pr_opens_a_merge_once_decision(self):
        """A clean, reviewed, grant-covered OPEN PR gets its Merge-once
        decision from the fast-mode settlement sweep. Under
        workflow.mode=fast this sweep is the ONLY observation DRAFT_READY
        missions reach, and the earlier decision-free settlement contract
        left exactly this case doorless: four engine-authored PRs
        (#616-#619) sat unmerged until an operator landed them by hand
        (2026-08-11). The sweep stays read-only — recording the decision
        never pushes, merges, or reconciles."""
        remote = MechanicalRemote(self.repo, merge_state="CLEAN")
        service, view = self._mechanical_ready(remote)

        with patch.object(service, "_worktree_manager") as manager:
            result = service.observe_draft_ready(
                view["mission_id"], settlement_only=True)

        self.assertEqual(result["reason"], "delivery_recovery_requested")
        self.assertTrue(result["read_only"])
        manager.assert_not_called()
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.reconcile_calls, 0)
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")
        decision = service.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "merge")
        # A repeated settlement sweep stays idempotent while the episode
        # is open: no second Decision, still no GitHub mutation.
        with patch("agentos.service.time.time",
                   return_value=time.time() + 300), \
                patch.object(service, "_worktree_manager") as manager:
            repeated = service.observe_draft_ready(
                view["mission_id"], settlement_only=True)
        manager.assert_not_called()
        self.assertEqual(
            repeated["reason"], "delivery_recovery_already_recorded")
        self.assertEqual(repeated["decision_id"], result["decision_id"])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)

    def test_observation_pacing_is_durable_and_base_advance_bypasses(self):
        remote = MechanicalRemote(self.repo)
        remote.observe_calls = 0
        original = remote.observe_pull_request
        def observed(record):
            remote.observe_calls += 1
            return original(record)
        remote.observe_pull_request = observed
        service, view = self._mechanical_ready(remote)
        # Non-covering grant: pacing is the subject here, and a covering
        # grant would now retry-merge the clean PR on first observation.
        service.merge_grants.set(active=True, scope="pacing test",
                                granted_by="brian", repos=["other/repo"])
        parent = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", parent)
        with patch("agentos.service.time.time", return_value=1000):
            self.assertTrue(service.observe_draft_ready(view["mission_id"])["observed"])
        restarted = self._service(remote)
        with patch("agentos.service.time.time", return_value=1100):
            self.assertEqual(restarted.observe_draft_ready(view["mission_id"])["reason"],
                             "observation_paced")
        self.assertEqual(remote.observe_calls, 1)
        (self.repo / "advance.txt").write_text("advance\n")
        _git(self.repo, "add", "advance.txt")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "advance observation base")
        advanced = _git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(parent, advanced)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", advanced)
        with patch("agentos.service.time.time", return_value=1101):
            self.assertTrue(restarted.observe_draft_ready(view["mission_id"])["observed"])
        self.assertEqual(remote.observe_calls, 2)


    def test_foreign_closed_observation_settles_without_remote_mutation(self):
        # GitHub may retain merge_commit metadata on a closed-unmerged PR;
        # the authoritative state enum still decides the settlement.
        remote = StubRemote(
            self.repo, live_state="CLOSED", merge_commit="e" * 40)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        run = service.graph.require(view["run_id"])
        worktree = Path(run.payload["allocation"]["worktree_path"])
        self.assertTrue(worktree.is_dir())

        result = service.observe_draft_ready(view["mission_id"])

        self.assertTrue(result["read_only"])
        self.assertEqual(result["pull_request_state"], "CLOSED")
        self.assertTrue(result["finalized"])
        self.assertFalse(worktree.exists())
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertIsNone(service._receipt_for(view["run_id"], "merge"))
        closure = service._receipt_for(
            view["run_id"], "pull_request_closed")
        self.assertIsNotNone(closure)
        pull_request = next(
            node for _, node in self.graph.neighbors(
                view["run_id"], edge_type="delivered_as", direction="out")
            if node.type == "PullRequest"
        )
        self.assertEqual(closure.payload["head_commit"],
                         pull_request.payload["head_commit"])
        self.assertFalse(closure.payload["merged"])
        self.assertTrue(closure.payload["read_only"])
        linked = [
            node.id for _, node in self.graph.neighbors(
                closure.id, edge_type="receipt_of", direction="out")
        ]
        self.assertEqual(linked, [pull_request.id])
        final = service.show(view["mission_id"])
        self.assertEqual(final["state"], "CANCELLED")
        self.assertIn(
            "closed without merging", final["story"][-1]["text"])
        self.assertEqual(
            service.observe_draft_ready(view["mission_id"])["reason"],
            "state_ineligible",
        )

    def test_unreviewed_closed_observation_is_still_settled_read_only(self):
        remote = StubRemote(self.repo, live_state="CLOSED")
        service = self._service(remote)
        view = self._to_fast_draft_ready(service)

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "observed_closed")
        self.assertTrue(result["finalized"])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "CANCELLED")

    def test_closed_head_mismatch_records_no_closure(self):
        remote = StubRemote(
            self.repo, live_state="CLOSED", live_head="b" * 40)
        service = self._service(remote)
        view = self._to_draft_ready(service)

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "closure_head_mismatch")
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")
        self.assertIsNone(service._receipt_for(
            view["run_id"], "pull_request_closed"))
        self.assertIn(
            "head changed after review",
            service.recovery_hint(view["mission_id"])["reason"])
        self.assertIsNone(
            BuildProduct(service).get(view["mission_id"])["result_action"])

    def test_closed_observation_rechecks_before_settlement(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        observations = iter((
            {
                "state": "OPEN",
                "mergeable": "CONFLICTING",
                "merge_state_status": "DIRTY",
            },
            {"state": "CLOSED"},
            {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "merge_state_status": "CLEAN",
            },
        ))

        def changing(record):
            return {
                **next(observations),
                "head_commit": record.head_commit,
                "merge_commit": None,
            }

        remote.observe_pull_request = changing
        service.observe_draft_ready(
            view["mission_id"], settlement_only=True)
        self.assertIn(
            "conflicts with its base branch",
            service.recovery_hint(view["mission_id"])["reason"])
        self.assertIsNone(
            BuildProduct(service).get(view["mission_id"])["result_action"])
        with patch("agentos.service.time.time",
                   return_value=time.time() + 301):
            result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "pull_request_state_changed")
        self.assertEqual(result["pull_request_state"], "OPEN")
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")
        self.assertIsNone(service._receipt_for(
            view["run_id"], "pull_request_closed"))
        self.assertTrue(
            service.recovery_hint(view["mission_id"])["reason"].startswith(
                "No recovery action"))
        self.assertIsNotNone(
            BuildProduct(service).get(view["mission_id"])["result_action"])
        readiness = [
            node.payload["readiness"]
            for _, node in service.graph.neighbors(
                view["run_id"], edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "delivery.pull_request_observed"
        ]
        self.assertEqual(readiness, ["conflicting", "settled", "clear"])

    def test_reopened_pr_does_not_finalize_from_stale_closure_receipt(self):
        remote = StubRemote(self.repo, live_state="OPEN")
        service = self._service(remote)
        view = self._to_draft_ready(service)
        receipt = self.graph.put_node("Receipt", {
            "effect": "pull_request_closed",
            "run": view["run_id"],
            "merged": False,
        }, {"creator": "test"})
        self.assertIsNotNone(receipt)

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["pull_request_state"], "OPEN")
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")

    def test_repeated_watchdog_observation_never_starts_redelivery(self):
        remote = MechanicalRemote(self.repo, merge_state="BLOCKED")
        service, view = self._mechanical_ready(remote)
        now = time.time()
        results = []
        # The native store stamps each poll with the database clock, so every
        # tick sits a full pacing window past the previous real poll.
        for attempt in range(3):
            with patch("agentos.service.time.time",
                       return_value=now + attempt * 600), \
                    patch.object(service, "_worktree_manager") as manager:
                results.append(service.observe_draft_ready(view["mission_id"]))
                manager.assert_not_called()
        self.assertEqual(results[0]["reason"], "delivery_recovery_requested")
        self.assertTrue(all(
            result["reason"] == "delivery_recovery_already_recorded"
            for result in results[1:]))
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(self._redelivery_receipts(
            service, "mechanical_redelivery_start"), [])
        decisions = [d for d in service.open_decisions()
                     if d.get("kind") == "delivery_recovery"]
        self.assertEqual(len(decisions), 1)

    def test_red_canonical_gate_blocks_without_push_or_retry(self):
        remote = StubRemote(self.repo, conflicting=True, red_gate=True)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        self._to_draft_ready(service)
        blocked = [d for d in service.open_decisions()
                   if "Auto-merge blocked" in (d["title"] or "")]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(service.show(blocked[0]["mission_id"])["state"],
                         "RECOMPOSE_BLOCKED")
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.merge_calls, 0)

    def test_external_merge_withdraws_blocked_decision(self):
        remote = StubRemote(self.repo, red_gate=True)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        self._to_draft_ready(service)
        self.assertEqual(len(service.open_decisions()), 1)
        remote.live_state = "MERGED"
        self.assertEqual(service.open_decisions(), [])
        answers = service.graph.nodes_of_type("Answer", limit=50)
        self.assertTrue(any(a.payload.get("choice") == "withdrawn" and
                            "observed MERGED" in a.payload.get("reason", "")
                            for a in answers))


    def _open_pr_with_grant(self):
        pr_url = "https://github.com/t/t/pull/7"
        remote = StubRemote(self.repo, live_state="OPEN", pr_url=pr_url)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        service.merge_grants.set(
            active=True, scope="test", granted_by="brian", repos=["t/t"])
        return pr_url, remote, service, view

    def _mismatch_after_external_merge(self, service, remote, view, *, offset=301):
        remote.live_state = "MERGED"
        remote.merge_commit = "e" * 40
        remote.live_head = "b" * 40
        with patch("agentos.service.time.time", return_value=time.time() + offset):
            return service.observe_draft_ready(view["mission_id"])

    def test_external_merge_keeps_the_mismatch_settlement_card_open(self):
        """Once the PR merges, the sweep withdraws the auto-merge-blocked card.
        The merged_head_mismatch card raised for that same merge is the only
        way to settle a head the review never covered; withdrawing it left a
        live mission in DRAFT_READY with a card nobody could answer."""
        pr_url, remote, service, view = self._open_pr_with_grant()
        blocked = service.graph.put_node("Decision", {
            "kind": "auto_merge_blocked", "title": "Auto-merge blocked: gate",
            "options": ["acknowledge"], "default": "PR stays open and unmerged",
        }, {"creator": "agentos", "mission": view["mission_id"]})
        service.graph.put_edge(blocked.id, view["mission_id"], "decides")

        mismatch = self._mismatch_after_external_merge(service, remote, view)
        self.assertEqual(
            mismatch["reason"], "merged_head_mismatch_decision_requested")
        open_kinds = sorted(
            d["kind"] for d in service.open_decisions()
            if d["mission_id"] == view["mission_id"])

        self.assertEqual(open_kinds, ["merged_head_mismatch"])
        self.assertEqual(
            [a.payload["choice"] for _, a in service.graph.neighbors(
                blocked.id, edge_type="answers", direction="in")],
            ["withdrawn"])
        self.assertEqual(service.graph.neighbors(
            mismatch["decision_id"], edge_type="answers", direction="in"), [])
        settled = service.answer_decision(
            decision_id=mismatch["decision_id"], choice="supersede",
            approver="brian")
        self.assertEqual(settled["state"], "CANCELLED")
        self.assertEqual(settled["superseded_by"], pr_url)

    def test_withdrawn_mismatch_card_is_still_answerable(self):
        """Append-only repair for cards a sweep already withdrew: the
        withdrawal never settled the changed head, so the observation reports
        the card as recorded (not settled) and the owner's supersede answer
        still closes the mission out."""
        pr_url, remote, service, view = self._open_pr_with_grant()
        mismatch = self._mismatch_after_external_merge(service, remote, view)
        self.assertEqual(
            mismatch["reason"], "merged_head_mismatch_decision_requested")
        service._withdraw_open_decisions(
            view["mission_id"], reason="fixture: withdrawn before the fix")

        again = self._mismatch_after_external_merge(
            service, remote, view, offset=602)

        self.assertEqual(
            again["reason"], "merged_head_mismatch_decision_already_recorded")
        self.assertEqual(service.show(view["mission_id"])["state"], "DRAFT_READY")
        settled = service.answer_decision(
            decision_id=mismatch["decision_id"], choice="supersede",
            approver="brian")
        self.assertEqual(settled["state"], "CANCELLED")
        self.assertEqual(settled["superseded_by"], pr_url)
        # A repeated answer replays the settled close-out and appends nothing.
        replay = service.answer_decision(
            decision_id=mismatch["decision_id"], choice="supersede",
            approver="brian")
        self.assertEqual(replay["state"], "CANCELLED")
        self.assertEqual(
            sorted(a.payload["choice"] for _, a in service.graph.neighbors(
                mismatch["decision_id"], edge_type="answers", direction="in")),
            ["supersede", "withdrawn"])

    def test_external_merge_withdraws_after_worktree_cleanup(self):
        """The stranding case: the mission's worktree is long gone, so the PR
        state must be observed from the repository root instead."""
        remote = StubRemote(self.repo, red_gate=True)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        view = self._to_draft_ready(service)
        self.assertEqual(len(service.open_decisions()), 1)
        run = service.graph.require(service._mission_row(
            view["mission_id"])["run_id"])
        worktree = Path(run.payload["allocation"]["worktree_path"])
        shutil.rmtree(worktree, ignore_errors=True)
        self.assertFalse(worktree.exists())
        remote.live_state = "MERGED"
        self.assertEqual(service.open_decisions(), [])

    def test_merged_successor_closes_superseded_pr_once(self):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=False, scope="setup", granted_by="brian")
        predecessor = self._to_draft_ready(service)
        service = self._service(remote)
        successor = self._to_draft_ready(service)
        service.graph.put_edge(
            successor["mission_id"], predecessor["mission_id"], "supersedes")
        receipt = service.graph.put_node("Receipt", {
            "effect": "merge", "run": successor["run_id"], "sha": "e" * 40,
        }, {"creator": "test"})
        successor_pr = [node for _, node in service.graph.neighbors(
            successor["run_id"], edge_type="delivered_as", direction="out")
            if node.type == "PullRequest"][-1]
        service.graph.put_edge(receipt.id, successor_pr.id, "receipt_of")
        service.merge_grants.set(active=True, scope="cleanup", granted_by="brian",
                                repos=["t/t"])
        first = service.reconcile_supersession_cleanup()
        second = service.reconcile_supersession_cleanup()
        self.assertTrue(any(item.get("closed") for item in first))
        self.assertEqual(second, [])
        self.assertEqual(remote.close_calls, 1)
        self.assertIn(successor["mission_id"], remote.close_comments[0][0])
        closes = [node for node in service.graph.nodes_of_type("Receipt", limit=100)
                  if node.payload.get("effect") == "superseded_pull_request_close"]
        self.assertEqual(len(closes), 1)

    def _supersession_chain(self, *, middle_state="CANCELLED", cycle=False):
        remote = StubRemote(self.repo)
        service = self._service(remote)
        service.merge_grants.set(active=False, scope="setup", granted_by="brian")
        views = []
        for number in range(3):
            remote.pr_url = f"https://github.com/t/t/pull/{number + 7}"
            service = self._service(remote)
            views.append(self._to_draft_ready(service))
        oldest, middle, successor = views
        for newer, older in ((successor, middle), (middle, oldest)):
            service.graph.put_edge(newer["mission_id"], older["mission_id"], "supersedes")
        if cycle:
            service.graph.put_edge(oldest["mission_id"], middle["mission_id"], "supersedes")
        for view, state in zip(views, ("CANCELLED", middle_state, "MERGED")):
            # Cancel is an owner command; a merge close-out is an observation.
            version = self._version(view["mission_id"], self.graph)
            request = (WorkflowCommand(mission_id=view["mission_id"], to_state=state, trigger="cancel",
                                       expected_version=version, run_id=view["run_id"])
                       if state == "CANCELLED" else
                       ObservedEvent(mission_id=view["mission_id"], to_state=state, trigger="merge_finalized",
                                     expected_version=version, run_id=view["run_id"]))
            self.workflow.apply(self.graph.scope, self.graph.project, request,
                                key=f"{view['mission_id']}:{version}")
        receipt = service.graph.put_node("Receipt", {
            "effect": "merge", "run": successor["run_id"], "sha": "e" * 40,
        }, {"creator": "test"})
        successor_pr = [node for _, node in service.graph.neighbors(
            successor["run_id"], edge_type="delivered_as", direction="out")
            if node.type == "PullRequest"][-1]
        service.graph.put_edge(receipt.id, successor_pr.id, "receipt_of")
        states = {f"https://github.com/t/t/pull/{n + 7}": "OPEN" for n in range(3)}
        states[remote.pr_url] = "MERGED"

        def observe(record):
            return {"state": states[record.url], "head_commit": record.head_commit}

        def close(record, *, comment, marker):
            remote.close_calls += 1
            remote.close_comments.append((comment, marker))
            states[record.url] = "CLOSED"

        remote.observe_pull_request = observe
        remote.close_superseded_pull_request = close
        service.merge_grants.set(active=True, scope="cleanup", granted_by="brian",
                                repos=["t/t"])
        return service, remote, views, states

    def test_merged_successor_closes_transitive_superseded_pr(self):
        service, remote, views, states = self._supersession_chain()
        service.reconcile_supersession_cleanup()
        closes = self._redelivery_receipts(service, "superseded_pull_request_close")
        self.assertEqual(remote.close_calls, 2)
        self.assertEqual(states["https://github.com/t/t/pull/7"], "CLOSED")
        self.assertEqual({n.payload["predecessor_mission"] for n in closes},
                         {v["mission_id"] for v in views[:2]})
        self.assertEqual({n.payload["successor_mission"] for n in closes},
                         {views[2]["mission_id"]})

    def test_merged_middle_stops_supersession_cleanup(self):
        service, remote, views, states = self._supersession_chain(middle_state="MERGED")
        service.reconcile_supersession_cleanup()
        self.assertEqual(states["https://github.com/t/t/pull/7"], "OPEN")
        closes = self._redelivery_receipts(service, "superseded_pull_request_close")
        self.assertFalse(any(n.payload["predecessor_mission"] == views[0]["mission_id"]
                             and n.payload["successor_mission"] == views[2]["mission_id"]
                             for n in closes))

    def test_supersession_cycle_closes_each_pr_once(self):
        service, remote, views, states = self._supersession_chain(cycle=True)
        service.reconcile_supersession_cleanup()
        self.assertEqual(remote.close_calls, 2)
        self.assertEqual(service.reconcile_supersession_cleanup(), [])
        self.assertEqual(remote.close_calls, 2)
        closes = self._redelivery_receipts(service, "superseded_pull_request_close")
        self.assertEqual(len(closes), 2)
        self.assertEqual({n.payload["predecessor_mission"] for n in closes},
                         {v["mission_id"] for v in views[:2]})

    def test_closed_pr_withdrawal_ignores_grant_and_reraise_policy(self):
        remote = StubRemote(self.repo, live_state="CLOSED")
        service = self._service(remote)
        view = self._to_draft_ready(service)
        decision = service.graph.put_node("Decision", {
            "title": "still waiting", "options": ["continue"],
        }, {"creator": "test"})
        service.graph.put_edge(decision.id, view["mission_id"], "decides")
        with patch("agentos.service.policy_mod.get_bool", return_value=True):
            service.reconcile_supersession_cleanup()
        answers = service.graph.neighbors(
            decision.id, edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "withdrawn")
        self.assertEqual(remote.close_calls, 0)

    def _detached_draft_ready(self, remote):
        """A delivered Build whose repository checkout is then removed."""
        service = self._service(remote)
        view = self._to_draft_ready(service)
        self.assertEqual(view["state"], "DRAFT_READY")
        shutil.rmtree(self.repo)
        return service, view

    def test_detached_failed_or_ambiguous_reads_never_settle_closure(self):
        remote = ScriptedReadRemote(self.repo)
        service, view = self._detached_draft_ready(remote)
        mission_id = view["mission_id"]
        failure = DeliveryError("gh.command_failed")
        scripts = (
            [failure],
            [{"state": "CLOSED"}, failure],
            [{"state": "CLOSED"},
             {"state": "CLOSED", "merged_at": "2026-10-01T00:00:00Z"}],
            [{"state": "CLOSED"}, {"state": "CLOSED", "head_commit": "b" * 40}],
            [{"state": "CLOSED"}, {"state": "OPEN"}],
        )
        for offset, script in enumerate(scripts, start=1):
            with self.subTest(script=script):
                remote.script = list(script)
                with patch("agentos.service.time.time",
                           return_value=time.time() + 301 * offset):
                    service.observe_draft_ready(mission_id, settlement_only=True)
                self.assertEqual(remote.script, [])
                remote.script = list(script)
                with self.assertRaises(ServiceError) as raised:
                    service.cancel(mission_id)
                self.assertIn("reference_required", str(raised.exception))
                self.assertEqual(remote.script, [])
                self.assertEqual(service.show(mission_id)["state"], "DRAFT_READY")
                self.assertIsNone(service._receipt_for(
                    view["run_id"], "pull_request_closed"))
        self.assertEqual(
            (remote.merge_calls, remote.push_calls, remote.close_calls),
            (0, 0, 0))

    def test_detached_merged_delivery_keeps_merged_settlement(self):
        remote = ScriptedReadRemote(
            self.repo, live_state="MERGED", merge_commit="e" * 40)
        service, view = self._detached_draft_ready(remote)

        outcomes = service.reconcile_supersession_cleanup()

        self.assertIn("observed_merged", [item.get("reason") for item in outcomes])
        self.assertEqual(service.show(view["mission_id"])["state"], "MERGED")
        self.assertIsNone(service._receipt_for(
            view["run_id"], "pull_request_closed"))
        self.assertEqual(
            service._receipt_for(view["run_id"], "merge").payload["sha"],
            "e" * 40)
        self.assertEqual(
            (remote.merge_calls, remote.push_calls, remote.close_calls),
            (0, 0, 0))

    def test_detached_open_pr_reaches_no_grant_bound_action(self):
        remote = ScriptedReadRemote(self.repo)
        service, view = self._detached_draft_ready(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])

        result = service.observe_draft_ready(view["mission_id"])

        self.assertEqual(result["reason"], "repository_unavailable")
        self.assertEqual(result["pull_request_state"], "OPEN")
        self.assertTrue(result["read_only"])
        self.assertEqual(service.open_decisions(), [])
        self.assertEqual(service.show(view["mission_id"])["state"], "DRAFT_READY")
        self.assertEqual(
            (remote.merge_calls, remote.push_calls, remote.close_calls),
            (0, 0, 0))

    def test_detached_delivery_with_unbound_pr_url_is_never_read(self):
        remote = ScriptedReadRemote(self.repo)
        remote.pr_url = "https://example.test/pr/7"
        service, view = self._detached_draft_ready(remote)
        remote.script = [AssertionError("an unbound URL was read")]

        self.assertEqual(
            service.observe_draft_ready(view["mission_id"])["reason"],
            "pull_request_url_invalid")
        with self.assertRaises(ServiceError):
            service.cancel(view["mission_id"])

        self.assertEqual(len(remote.script), 1)
        self.assertEqual(service.show(view["mission_id"])["state"], "DRAFT_READY")


class TrainRemote(GitHubDraftRemote):
    """Git-backed provider double: a disposable bare repository stands in for
    GitHub's origin, and pull-request reads are scripted per PR number."""

    def __init__(self, root, origin):
        super().__init__(Path(root))
        self.origin = Path(origin)
        self.numbers = iter(range(41, 99))
        self.readiness = {}
        self.states = {}
        self.main_pushes = []

    def _git(self, *args):
        args = tuple(str(self.origin) if arg == "origin" else arg for arg in args)
        if args[0] == "push" and args[-1].endswith(":refs/heads/main"):
            self.main_pushes.append(args[-1].split(":")[0])
        return super()._git(*args)

    def create_or_recover(self, plan):
        self._git("push", "origin", f"{plan.head_commit}:refs/heads/{plan.head_branch}")
        number = next(self.numbers)
        return PullRequestRecord(number, f"https://github.com/t/t/pull/{number}", plan.repository,
                                 plan.base_branch, plan.head_branch, plan.head_commit, True)

    def observe_create_or_recover(self, plan):
        return None

    def observe_repository_identity(self, record):
        return {"provider": "github", "provider_repository_id": "123", "repository": record.repository}

    def observe_pull_request(self, record):
        mergeable, merge_state = self.readiness.get(record.number, ("MERGEABLE", "CLEAN"))
        return {"state": self.states.get(record.number, "OPEN"), "mergeable": mergeable,
                "head_commit": self._remote_ref(f"refs/heads/{record.head_branch}"),
                "merge_state_status": merge_state}

    observe_pull_request_completion = StubRemote.observe_pull_request_completion

    def _gh(self, args):
        return ""


def _writes(*names):
    return ledgered(
        "mkdir -p src && " + " && ".join(f"echo hello > src/{name}" for name in names)
        + " && git add -A && git -c user.name=t -c user.email=t@t commit -qm 'add files'")


class MergeTrainDeliveryTest(NativeGraphCase):
    """Automatic delivery lands disjoint reviewed Builds behind one combined
    gate, settles each Build on its own merge commit, and falls back to the
    serial gate for a red train. Only the deploy gate and GitHub's PR reads
    are stubbed; composition, lease pushes and settlement are real."""

    _service = AutoMergeTest._service
    _to_draft_ready = AutoMergeTest._to_draft_ready

    def setUp(self):
        AutoMergeTest.setUp(self)
        self.origin = self.root.resolve() / "origin.git"
        _git(self.root, "init", "--bare", str(self.origin))
        _git(self.repo, "push", str(self.origin), "main:refs/heads/main")
        self.base = self.origin_main()
        self.remote = TrainRemote(self.repo, self.origin)
        self.gates = {"train": [], "serial": []}
        self.verdicts = {"train": [], "serial": []}

        def authority(**kwargs):
            return kwargs["grant"] is not None and hasattr(kwargs["remote"], "push_gated_main")
        for target, lane in (("agentos.deploy", "train"), ("agentos.storage.delivery_execution", "serial")):
            for name, value in (("prospective_merge_authority", authority), ("Deployer", self._deployer(lane))):
                patcher = patch(f"{target}.{name}", value)
                patcher.start()
                self.addCleanup(patcher.stop)
        self.addCleanup(delivery_request.settle_redrives, 60)

    def _deployer(self, lane):
        test = self

        class Deployer:
            def __init__(self, config):
                self.config = config

            def evaluate_candidate_gate(self, commit, **kwargs):
                test.gates[lane].append((commit, kwargs))
                verdict = test.verdicts[lane].pop(0) if test.verdicts[lane] else True
                verdict = verdict(commit) if callable(verdict) else verdict
                result = verdict if isinstance(verdict, dict) else {
                    "passed": verdict, "failed_modules": [] if verdict else ["tests.test_red"]}
                return {"binding": {"head_commit": commit, "tree": _git(test.repo, "show", "-s", "--format=%T", commit),
                                    "command": ["python3", "tools/test_gate.py"]},
                        "result": {"exit_code": 0 if result["passed"] else 1, "duration_seconds": 0.5,
                                   "wedged_modules": [], "shard_counts": {"fly": 1, "mac_local": 0, "fallback": 0},
                                   "shard_execution_sources": [], "failed_modules": [], **result}}
        return Deployer

    def origin_main(self):
        return _git(self.origin, "rev-parse", "refs/heads/main")

    def advance(self, branch):
        old = _git(self.origin, "rev-parse", f"refs/heads/{branch}")
        tree = _git(self.repo, "show", "-s", "--format=%T", old)
        commit = _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", old,
                      "-m", f"advance {branch}")
        _git(self.repo, "push", str(self.origin), f"{commit}:refs/heads/{branch}")
        return old, commit

    def _builds(self, *scripts):
        """Deliver one reviewed Build per script while another landing holds
        the repository, so each inline automatic merge waits as merge_busy."""
        from agentos import landing as landing_mod
        views, service = [], None
        for script in scripts:
            service = self._service(self.remote, script)
            service.merge_grants.set(active=True, scope="train", granted_by="brian", repos=["t/t"])
            handle = landing_mod.acquire(service._repository_authority(self.repo.as_posix()),
                                         state_root=service.state_root, owner={"kind": "deploy_drift"},
                                         blocking=False)
            self.assertIsNotNone(handle)
            try:
                view = self._to_draft_ready(service)
            finally:
                handle.release()
            self.assertEqual(view["state"], "DRAFT_READY", view)
            views.append(view)
        self.enterContext(patch.object(service, "_delivery_poll_state", return_value=(None, None)))
        return service, views

    def _sweep(self, service, view):
        result = service.observe_draft_ready(view["mission_id"])
        self.assertTrue(delivery_request.settle_redrives(120))
        return result

    def _state(self, service, view):
        return service._mission_row(view["mission_id"])["state"]

    def _record(self, service, view):
        return service._delivery_observer(service.graph.require(view["run_id"]))[0][1]

    def _events(self, service, view, kind):
        return delivery_mod._run_events(service.graph, view["run_id"], kind)

    def _merge_sha(self, service, view):
        return service._receipt_for(view["run_id"], "merge").payload["sha"]

    def _parents(self, commit):
        return _git(self.origin, "show", "-s", "--format=%P", commit).split()

    def _on_main(self, commit):
        return subprocess.run(["git", "merge-base", "--is-ancestor", commit, self.origin_main()],
                              cwd=self.origin, capture_output=True).returncode == 0

    def test_disjoint_builds_compose_in_delivery_order_behind_one_gate_and_settle_separately(self):
        service, (first, second) = self._builds(_writes("a.txt"), _writes("b.txt"))
        records = [self._record(service, view) for view in (first, second)]
        # Either Build may trigger it; the train keeps delivery order.
        result = self._sweep(service, second)
        self.assertEqual(result["reason"], "merge_train_started", result)
        self.assertEqual(result["merge_train"], [record.number for record in records])
        top = self.origin_main()
        self.assertEqual([commit for commit, _ in self.gates["train"]], [top])
        self.assertEqual(self.gates["train"][0][1]["scope_base"], self.base)
        self.assertEqual((self.gates["serial"], self.remote.main_pushes), ([], [top]))
        shas = [self._merge_sha(service, view) for view in (first, second)]
        self.assertEqual(shas[1], top)
        self.assertEqual(self._parents(shas[0]), [self.base, records[0].head_commit])
        self.assertEqual(self._parents(shas[1]), [shas[0], records[1].head_commit])
        for view, record, sha in zip((first, second), records, shas):
            self.assertEqual(self._state(service, view), "MERGED")
            receipt = service._receipt_for(view["run_id"], "merge")
            self.assertEqual((receipt.payload["head_commit"], receipt.payload["merge_train"]["prospective"]),
                             (record.head_commit, top))
            self.assertIn("brian", receipt.payload["delegated_by"])
            self.assertEqual(len(self._events(service, view, delivery_mod.TRAIN_GATED)), 1)
            self.assertEqual(self._events(service, view, delivery_mod.TRAIN_REJECTED), [])
        # The single brokered push is journaled on the lead Build.
        access = [node for node in service.graph.nodes_of_type("Receipt", limit=500)
                  if node.payload.get("operation") == "git.push.gated_main"]
        self.assertEqual({node.payload["access_status"] for node in access}, {"intent", "success"})
        self.assertEqual({node.payload["run"] for node in access}, {first["run_id"]})
        self.assertEqual(self._sweep(service, first)["reason"], "state_ineligible")
        self.assertEqual(self.remote.main_pushes, [top])

    def test_overlapping_unreviewed_unclean_and_unknown_builds_never_join_a_train(self):
        service, views = self._builds(_writes("a.txt"), _writes("b.txt"), _writes("a.txt", "c.txt"),
                                      _writes("d.txt"), _writes("e.txt"), _writes("f.txt"))
        first, second, overlapping, unclean, unknown, unreviewed = views
        numbers = {view["mission_id"]: self._record(service, view).number for view in views}
        self.remote.readiness[numbers[unclean["mission_id"]]] = ("MERGEABLE", "BLOCKED")
        self.remote.readiness[numbers[unknown["mission_id"]]] = ("UNKNOWN", "UNKNOWN")
        reviewed = service._approved_review_head
        self.enterContext(patch.object(service, "_approved_review_head", side_effect=lambda run_id: (
            None if run_id == unreviewed["run_id"] else reviewed(run_id))))

        def train(view):
            return [member.mission.id for member in delivery_mod.select_merge_train(
                service, view["mission_id"], self.remote)]
        self.assertEqual(train(first), [first["mission_id"], second["mission_id"]])
        for view in (overlapping, unclean, unknown, unreviewed):
            with self.subTest(mission=view["mission_id"]):
                self.assertEqual(train(view), [])
        # A peer whose evidence cannot be read is unknown, never ready.
        with patch.object(self.remote, "observe_pull_request", side_effect=RuntimeError("gh down")):
            self.assertEqual(train(first), [])
        self.assertEqual(self._sweep(service, first)["merge_train"],
                         [numbers[first["mission_id"]], numbers[second["mission_id"]]])
        self.assertEqual([self._state(service, view) for view in views],
                         ["MERGED", "MERGED", "DRAFT_READY", "DRAFT_READY", "DRAFT_READY", "DRAFT_READY"])
        self.assertEqual(len(self.gates["train"]), 1)

    def test_red_train_pushes_nothing_and_its_members_land_serially_without_rebatching(self):
        service, views = self._builds(_writes("a.txt"), _writes("b.txt"), _writes("c.txt"))
        self.verdicts["train"] = [False]
        self.assertEqual(self._sweep(service, views[0])["reason"], "merge_train_started")
        red_top = self.gates["train"][0][0]
        heads = [self._record(service, view).head_commit for view in views]
        for view, head in zip(views, heads):
            rejected = self._events(service, view, delivery_mod.TRAIN_REJECTED)
            self.assertEqual([node.payload["head_commit"] for node in rejected], [head])
            self.assertEqual(rejected[0].payload["disposition"], "canonical_gate_failed")
        # The observing Build went on through its own serial gate.
        self.assertEqual(self._state(service, views[0]), "MERGED")
        self.assertEqual(self._parents(self._merge_sha(service, views[0])), [self.base, heads[0]])
        # Main moved; the other rejected members still never re-batch, even
        # with each other as clean disjoint peers.
        for view in views[1:]:
            self.assertEqual(delivery_mod.select_merge_train(service, view["mission_id"], self.remote), [])
            result = self._sweep(service, view)
            self.assertEqual(result["reason"], "delivery_automatic_redrive", result)
            self.assertEqual(self._state(service, view), "MERGED")
        self.assertEqual(len(self.gates["train"]), 1)
        self.assertEqual(len(self.gates["serial"]), 3)
        self.assertEqual(len(self.remote.main_pushes), 3)
        self.assertNotIn(red_top, self.remote.main_pushes)
        self.assertFalse(self._on_main(red_top))
        self.assertEqual([self._parents(self._merge_sha(service, view))[1] for view in views], heads)

    def test_changed_authority_or_inputs_refuse_the_train_push(self):
        service, (first, second) = self._builds(_writes("a.txt"), _writes("b.txt"))
        other = service.graph.require(first["mission_id"])

        def scoped(name, value, run_id=None):
            real = getattr(service, name)
            return patch.object(service, name, side_effect=lambda *args, **kwargs: (
                value if run_id in (None, args[0]) else real(*args, **kwargs)))

        def regrant(scope):
            return lambda: service.merge_grants.set(active=True, scope=scope, granted_by="brian", repos=["t/t"])

        def move_head():
            self.advance(self._record(service, second).head_branch)

        def close_pull_request():
            self.remote.states[self._record(service, second).number] = "CLOSED"
        cases = (
            ("approval missing", scoped("_delivery_approval", None), delivery_mod.TRAIN_REFUSED),
            ("approval changed", scoped("_delivery_approval", other), delivery_mod.TRAIN_REFUSED),
            ("review changed", scoped("_approved_review_head", "0" * 40, second["run_id"]),
             delivery_mod.TRAIN_REFUSED),
            ("review digest changed", scoped("_approved_review_digest", "sha256:" + "0" * 64, second["run_id"]),
             delivery_mod.TRAIN_REFUSED),
            ("grant revoked", lambda: service.merge_grants.set(
                active=False, scope="paused", granted_by="brian", repos=["t/t"]), delivery_mod.TRAIN_REFUSED),
            ("grant changed", regrant("narrower"), delivery_mod.TRAIN_REFUSED),
            ("pull request head moved", move_head, "stale_inputs"),
            ("pull request closed", close_pull_request, delivery_mod.TRAIN_REFUSED),
        )
        for label, change, outcome in cases:
            with self.subTest(change=label):
                regrant(label)()
                members = delivery_mod.select_merge_train(service, first["mission_id"], self.remote)
                self.assertEqual([member.mission.id for member in members],
                                 [first["mission_id"], second["mission_id"]])
                main, gated = self.origin_main(), len(self.gates["train"])
                refused = len(self._events(service, first, delivery_mod.TRAIN_REFUSED))
                with contextlib.ExitStack() as stack:
                    def gate(commit):
                        stack.enter_context(change) if hasattr(change, "__enter__") else change()
                        return True
                    self.verdicts["train"] = [gate]
                    self.assertFalse(delivery_mod.land_merge_train(service, members))
                self.assertEqual((self.origin_main(), self.remote.main_pushes), (main, []))
                self.assertGreater(len(self.gates["train"]), gated)
                gated_events = self._events(service, first, delivery_mod.TRAIN_GATED)
                latest = max(gated_events, key=lambda node: (node.created_at, node.id)).payload
                self.assertEqual(len(self._events(service, first, delivery_mod.TRAIN_REFUSED)) - refused,
                                 int(outcome == delivery_mod.TRAIN_REFUSED))
                self.assertEqual(latest["disposition"], "green" if outcome != "stale_inputs" else outcome)
                self.remote.states.clear()
                record = self._record(service, second)
                _git(self.repo, "push", "--force", str(self.origin),
                     f"{record.head_commit}:refs/heads/{record.head_branch}")
        self.assertEqual(self._events(service, first, delivery_mod.TRAIN_REJECTED), [])
        self.assertEqual([self._state(service, view) for view in (first, second)], ["DRAFT_READY"] * 2)

    def test_moved_main_and_infrastructure_failures_retry_without_a_serial_fallback_mark(self):
        service, (first, second) = self._builds(_writes("a.txt"), _writes("b.txt"))

        def moving(commit):
            self.advance("main")
            return True
        infrastructure = {"passed": False, "infrastructure_blockers": [
            {"reason": "fly_shard_unavailable", "retryable": True}]}
        for label, verdicts in (("main moved", [moving, moving]), ("infrastructure", [infrastructure])):
            with self.subTest(failure=label):
                members = delivery_mod.select_merge_train(service, first["mission_id"], self.remote)
                self.verdicts["train"] = verdicts
                self.assertFalse(delivery_mod.land_merge_train(service, members))
                self.assertEqual(self.remote.main_pushes, [])
        self.assertEqual(self._events(service, first, delivery_mod.TRAIN_REJECTED), [])
        # One move during the gate earns one fresh gate on the newest main.
        self.verdicts["train"] = [moving]
        members = delivery_mod.select_merge_train(service, first["mission_id"], self.remote)
        moved_from = self.origin_main()
        self.assertTrue(delivery_mod.land_merge_train(service, members))
        stale, landed = self.gates["train"][-2:]
        self.assertEqual(self.remote.main_pushes, [landed[0]])
        self.assertFalse(self._on_main(stale[0]))
        self.assertEqual(self._parents(self._merge_sha(service, first))[0], landed[1]["scope_base"])
        self.assertNotEqual(landed[1]["scope_base"], moved_from)
        self.assertEqual([self._state(service, view) for view in (first, second)], ["MERGED"] * 2)

    def test_settlement_recovery_never_repeats_the_train_push(self):
        from agentos.storage import delivery_settlement
        service, (first, second) = self._builds(_writes("a.txt"), _writes("b.txt"))
        real = delivery_settlement.record_completion
        interrupted = {second["run_id"]}

        def flaky(graph, run_id, *args, **kwargs):
            if run_id in interrupted:
                interrupted.discard(run_id)
                raise StorageError("storage.test_interrupted")
            return real(graph, run_id, *args, **kwargs)
        with patch.object(delivery_settlement, "record_completion", side_effect=flaky):
            self.assertEqual(self._sweep(service, first)["reason"], "merge_train_started")
        top = self.origin_main()
        self.assertEqual((self._state(service, first), self._state(service, second)), ("MERGED", "DRAFT_READY"))
        self.assertIsNone(service._receipt_for(second["run_id"], "merge"))
        recovered = self._sweep(service, second)
        self.assertEqual((recovered["reason"], recovered["sha"]), ("merge_train_recovered", top), recovered)
        self.assertEqual(self._state(service, second), "MERGED")
        self.assertEqual(self._merge_sha(service, second), top)
        self.assertEqual(self._sweep(service, second)["reason"], "state_ineligible")
        self.assertEqual((self.remote.main_pushes, len(self.gates["train"]), self.gates["serial"]),
                         ([top], 1, []))


class GateBlockerPersistenceTest(NativeCase):
    def test_focused_proof_refusal_persists_named_build_blocker_and_event(self):
        from unittest.mock import Mock

        mission = self.mission('missing-focused-proof')
        run = self.graph.put_node('Run', {}, {'creator': 'fixture', 'mission': mission.id})
        record = PullRequestRecord(number=7, url='https://github.com/o/r/pull/7', repository='o/r',
            base_branch='main', head_branch='fixture/proof', head_commit='c' * 40, is_draft=True)
        pr = self.graph.put_node('PullRequest', {
            key: getattr(record, key) for key in ('number', 'url', 'repository', 'head_branch', 'head_commit')},
            {'creator': 'fixture'})
        self.graph.put_edge(mission.id, run.id, 'executed_as')
        self.graph.put_edge(run.id, pr.id, 'delivered_as')
        self.advance(mission.id, ('APPROVED', 'approve'), ('RUNNING', 'launch'), ('VERIFYING', 'verify_begin'),
                     ('REVIEWING', 'review_begin'), ('DRAFT_READY', 'delivered'), run_id=run.id)
        # Exercise native blockage and blocker persistence without launching an engine or provider call.
        service = MissionService.__new__(MissionService)
        service.graph, service.notifier = self.graph, Mock()
        missing = ['agentos/new_behavior.py', 'tools/a check.py']
        output = 'required release proof missing: ' + json.dumps({
            'kind': 'blocked', 'reason': 'focused_proof_missing', 'missing': missing})
        result = {'blocker': 'composition_gate', 'reason': 'operational_failure', 'evidence': {
            'disposition': 'operational_failure', 'output': output,
            'failed_modules': [], 'wedged_modules': [], 'exit_code': None}}
        service._record_merge_blockage(mission.id, run, pr, record, result, 'fixture')
        expected = 'Pre-landing gate failed: focused_proof_missing, ' + ', '.join(missing)
        self.assertEqual(service._mission_row(mission.id)['blocked_reason'], expected)
        events = self.graph.produced_events(mission.id, kind='mission.blocker_updated')
        self.assertEqual([node.payload['blocked'] for node in events], [expected])
        with self.graph.database.read_snapshot(self.scope) as conn:
            row = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='mission.blocker_updated'",
                (self.scope.workspace, self.project, 'mission_blocker:' + mission.id)).fetchone()
        self.assertEqual(json.loads(bytes(row['body']))['payload']['blocked_reason'], expected)


class CeremonyAutoAnswerTest(NativeGraphCase):
    """autonomy.ceremony_auto_answers: the recurring housekeeping sweep
    answers the three purely ceremonial decision kinds through the REAL
    answer path (actor "agentos-policy") when the mechanical condition is
    re-observed to hold — and touches nothing else. Policy off, an unmet
    condition, or a failed GitHub observation leaves the card untouched.

    Reuses AutoMergeTest's fixture as unbound methods rather than
    subclassing it, so this class does not re-run all of its cases too.
    """

    setUp = AutoMergeTest.setUp
    _service = AutoMergeTest._service
    _to_draft_ready = AutoMergeTest._to_draft_ready
    _to_fast_draft_ready = AutoMergeTest._to_fast_draft_ready
    _mechanical_ready = AutoMergeTest._mechanical_ready
    _redelivery_receipts = staticmethod(AutoMergeTest._redelivery_receipts)

    @staticmethod
    def _answers(service, decision_id):
        return service.graph.neighbors(
            decision_id, edge_type="answers", direction="in")

    def test_scope_is_the_closed_five_kind_set(self):
        # pipeline_recovery is auto-answered resume only, never defer or abandon.
        self.assertEqual(
            MissionService.CEREMONY_AUTO_ANSWER_CHOICES,
            {"merged_head_mismatch": "supersede",
             "delivery_recovery": "resume",
             "auto_merge_blocked": "acknowledge",
             "pipeline_recovery": "resume",
             "operator_attention": "acknowledge"})
        self.assertEqual(
            MissionService.CEREMONY_AUTO_ANSWER_ACTOR, "agentos-policy")

    def test_sweep_supersedes_merged_head_mismatch_when_pr_observed_merged(self):
        """Policy off → untouched; condition re-observed unmet → untouched;
        observation failure → skipped silently; condition holds → one
        supersede Answer by agentos-policy with the identical close-out an
        operator answer records (CANCELLED/SUPERSEDED, no merge claim)."""
        pr_url = "https://github.com/t/t/pull/7"
        remote = StubRemote(
            self.repo, live_state="MERGED", merge_commit="e" * 40,
            live_head="b" * 40, pr_url=pr_url)
        service = self._service(remote)
        view = self._to_fast_draft_ready(service)
        observed = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(
            observed["reason"], "merged_head_mismatch_decision_requested")
        decision_id = observed["decision_id"]

        # Policy off: the open card survives the sweep untouched.
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision_id), [])
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")

        self.ceremony_auto_answers = True
        # Condition re-observed unmet: the stale card alone never answers.
        remote.live_state = "OPEN"
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision_id), [])

        # Observation failure: skip silently until the next sweep.
        remote.live_state = "MERGED"
        with patch.object(remote, "observe_pull_request",
                          side_effect=RuntimeError("gh unreachable")):
            service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision_id), [])
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "DRAFT_READY")

        # Condition verifiably holds: answered through the real path.
        service.reconcile_supersession_cleanup()
        answers = self._answers(service, decision_id)
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "supersede")
        self.assertEqual(answers[0][1].payload["approver"], "agentos-policy")
        self.assertEqual(answers[0][1].payload["superseded_by"], pr_url)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "CANCELLED")
        self.assertEqual(shown["displayed_state"], "SUPERSEDED")
        self.assertEqual(shown["superseded_by"], pr_url)
        self.assertIsNone(service._receipt_for(view["run_id"], "merge"))
        # A repeat sweep appends nothing.
        service.reconcile_supersession_cleanup()
        self.assertEqual(len(self._answers(service, decision_id)), 1)

    def test_red_gate_blockage_stays_visible_to_the_owner(self):
        """A grant-covered merge whose pre-landing gate is red records a
        named mission blocker, a recovery hint that asks for owner action,
        notifies once, and keeps its card open through the ceremony sweep:
        no automatic step retries that merge, so the card is the notice."""
        remote = StubRemote(self.repo, red_gate=True)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        with patch.object(service.notifier, "notify") as notify:
            view = self._to_fast_draft_ready(service)
        decision = next(
            node for node in service.graph.nodes_of_type("Decision", limit=100)
            if node.payload.get("kind") == "auto_merge_blocked")
        self.assertEqual(decision.payload["blocker"], "composition_gate")
        notify.assert_any_call(decision)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "DRAFT_READY")
        self.assertEqual(shown["blocked_reason"],
                         "Pre-landing gate failed: verification_failed")
        hint = service.recovery_hint(view["mission_id"])
        self.assertIn("will not retry the merge automatically", hint["reason"])
        self.assertNotIn("No recovery action is required", hint["reason"])
        self.assertEqual(remote.merge_calls, 0)

        self.ceremony_auto_answers = True
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision.id), [])
        self.assertIn(decision.id,
                      [d["decision_id"] for d in service.open_decisions()])

    def test_red_gate_notice_is_acknowledged_once_a_reissue_is_requested(self):
        """2026-11-04: Agent OS re-issues or corrects a gate-blocked Build
        itself (gate_reissue). Until it asks, the card is the only notice and
        stays open; once it asks, the card is a notice and the sweep
        acknowledges it without touching the merge."""
        from agentos import gate_reissue
        remote = StubRemote(self.repo, red_gate=True)
        service = self._service(remote)
        service.merge_grants.set(active=True, scope="t", granted_by="brian",
                                repos=["t/t"])
        view = self._to_fast_draft_ready(service)
        decision = next(
            node for node in service.graph.nodes_of_type("Decision", limit=100)
            if node.payload.get("kind") == "auto_merge_blocked")
        self.ceremony_auto_answers = True
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision.id), [])
        run_id = service._mission_row(view["mission_id"])["run_id"]
        marker = service.graph.put_node("Event", {
            "kind": gate_reissue.REQUESTED, "mission_id": view["mission_id"],
            "run_id": run_id}, {"creator": "test"})
        service.graph.put_edge(run_id, marker.id, "produced")
        service.reconcile_supersession_cleanup()
        answers = self._answers(service, decision.id)
        self.assertEqual([node.payload["choice"] for _, node in answers], ["acknowledge"])
        self.assertEqual(answers[0][1].payload["approver"], "agentos-policy")
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(service.show(view["mission_id"])["state"], "DRAFT_READY")

    def test_sweep_acknowledges_watchdog_notices(self):
        """A watchdog notice's push already went out; its card only asked
        the owner to acknowledge it, so the sweep does, once."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        decision = service.graph.put_node(
            "Decision", {"kind": "operator_attention", "title": "Infra watchdog: stalled build",
                         "episode": "stalled_build@1-a", "options": ["acknowledge"]},
            {"creator": "agentos"})
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision.id), [], "policy off leaves it")
        self.ceremony_auto_answers = True
        service.reconcile_supersession_cleanup()
        service.reconcile_supersession_cleanup()
        answers = self._answers(service, decision.id)
        self.assertEqual([node.payload["choice"] for _, node in answers], ["acknowledge"])

    def test_sweep_acknowledges_non_gate_auto_merge_blocked(self):
        """A non-gate auto_merge_blocked card is informational: policy off
        leaves it open; policy on records one acknowledge Answer by
        agentos-policy through the generic answer path, changes no mission
        state, and repeats nothing on the next sweep."""
        remote = StubRemote(self.repo)
        service = self._service(remote)
        view = self._to_draft_ready(service)
        decision = service.graph.put_node(
            "Decision",
            {"kind": "auto_merge_blocked", "title": "Auto-merge blocked: x",
             "blocker": "composition_delivery_error",
             "options": ["acknowledge"]},
            {"creator": "agentos", "mission": view["mission_id"]})
        service.graph.put_edge(decision.id, view["mission_id"], "decides")
        merge_calls = remote.merge_calls
        push_calls = remote.push_calls

        # Policy off: untouched.
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision.id), [])

        self.ceremony_auto_answers = True
        service.reconcile_supersession_cleanup()
        answers = self._answers(service, decision.id)
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "acknowledge")
        self.assertEqual(answers[0][1].payload["approver"], "agentos-policy")
        # Acknowledge is informational: no delivery mutation, no transition.
        self.assertEqual(remote.merge_calls, merge_calls)
        self.assertEqual(remote.push_calls, push_calls)
        self.assertEqual(service.show(view["mission_id"])["state"],
                         view["state"])
        # Idempotent across sweeps.
        service.reconcile_supersession_cleanup()
        self.assertEqual(len(self._answers(service, decision.id)), 1)

    def test_out_of_scope_decision_kinds_are_never_auto_answered(self):
        """Approvals, Brain ratifications, pipeline_recovery, quota
        recovery, and interview-style questions carry real judgment: the
        sweep must leave every one untouched even with the policy on."""
        self.ceremony_auto_answers = True
        remote = StubRemote(self.repo)
        service = self._service(remote)
        mission = service.graph.put_node(
            "Mission", {"goal": "out-of-scope fixture"}, {"creator": "test"})
        out_of_scope = {
            "pipeline_recovery": ["resume", "defer", "abandon"],
            "github_quota_recovery": ["resume", "defer"],
            "ceiling_amendment": ["approve", "stop"],
            "brain_ratification": ["ratify", "reject"],
            "interview_question": ["answer"],
        }
        decision_ids = {}
        for kind, options in out_of_scope.items():
            decision = service.graph.put_node(
                "Decision",
                {"kind": kind, "title": f"{kind} fixture",
                 "options": options},
                {"creator": "test"})
            service.graph.put_edge(decision.id, mission.id, "decides")
            decision_ids[kind] = decision.id
        approval = service.graph.put_node(
            "Decision",
            {"title": "Approve mission?", "options": ["approve"]},
            {"creator": "test"})
        service.graph.put_edge(approval.id, mission.id, "decides")
        decision_ids["approval"] = approval.id

        service.reconcile_supersession_cleanup()

        for kind, decision_id in decision_ids.items():
            self.assertEqual(
                self._answers(service, decision_id), [],
                f"{kind} must never be auto-answered")


class GitHubMergeFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.remote = GitHubDraftRemote(Path(self.tmp.name))
        self.record = PullRequestRecord(
            number=17, url="https://github.test/pull/17", repository="o/r",
            base_branch="main", head_branch="mission", head_commit="a" * 40,
            is_draft=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_once_merge_never_retries_uncertain_errors(self):
        for error in (DeliveryError("github.graphql_quota_exhausted", {"reset_epoch": 1}),
                      DeliveryError("gh.command_failed", {"stderr": "API rate limit exceeded"}),
                      DeliveryError("gh.command_failed", {"stderr": "permission denied"}),
                      TimeoutError("response lost")):
            with self.subTest(error=str(error)), patch.object(self.remote, "_gh_json", return_value={
                    "state": "OPEN", "headRefOid": self.record.head_commit, "mergeable": "MERGEABLE", "baseRefName": "main"}), \
                    patch.object(self.remote, "_remote_ref", return_value="b" * 40), \
                    patch.object(self.remote, "_gh", side_effect=error) as gh:
                with self.assertRaises(type(error)) as caught:
                    self.remote.merge_exact_head_once(self.record, expected_base="b" * 40)
                self.assertIs(caught.exception, error)
                gh.assert_called_once()
                self.assertEqual(gh.call_args.args[0][:2], ["pr", "merge"])
                self.assertIn(self.record.head_commit, gh.call_args.args[0])

    def test_once_merge_checks_base_and_never_repeats_after_confirmation_loss(self):
        opened = {"state": "OPEN", "headRefOid": self.record.head_commit, "mergeable": "MERGEABLE", "baseRefName": "main"}
        with patch.object(self.remote, "_gh_json", return_value=opened), \
                patch.object(self.remote, "_remote_ref", return_value="c" * 40), \
                patch.object(self.remote, "_gh") as gh:
            for expected in (None, "not-a-commit", "b" * 40):
                with self.assertRaises(DeliveryError):
                    self.remote.merge_exact_head_once(self.record, expected_base=expected)
            gh.assert_not_called()
        for change in ({"baseRefName": "other"}, {"headRefOid": "d" * 40}, {"state": "CLOSED"}):
            with patch.object(self.remote, "_gh_json", return_value={**opened, **change}), \
                    patch.object(self.remote, "_gh") as gh:
                with self.assertRaises(DeliveryError):
                    self.remote.merge_exact_head_once(self.record, expected_base="b" * 40)
                gh.assert_not_called()
        with patch.object(self.remote, "_gh_json", side_effect=[opened, TimeoutError("confirmation lost")]), \
                patch.object(self.remote, "_remote_ref", return_value="b" * 40), \
                patch.object(self.remote, "_gh", return_value="") as gh:
            with self.assertRaises(TimeoutError):
                self.remote.merge_exact_head_once(self.record, expected_base="b" * 40)
            gh.assert_called_once()

    def test_once_merge_confirms_one_exact_head_request(self):
        with patch.object(self.remote, "_gh_json", side_effect=[
                {"state": "OPEN", "headRefOid": self.record.head_commit, "mergeable": "MERGEABLE", "baseRefName": "main"},
                {"state": "MERGED", "mergeCommit": {"oid": "c" * 40}}]), \
                patch.object(self.remote, "_remote_ref", return_value="b" * 40), \
                patch.object(self.remote, "_gh", return_value="") as gh:
            result = self.remote.merge_exact_head_once(self.record, expected_base="b" * 40)
        self.assertEqual(result, {"merged": True, "reason": "ok", "sha": "c" * 40})
        gh.assert_called_once()
        args = gh.call_args.args[0]
        self.assertEqual(args[args.index("--match-head-commit") + 1], self.record.head_commit)

    def test_rate_limited_graphql_merge_falls_back_once_with_exact_sha(self):
        calls = []
        def gh(args):
            calls.append(args)
            if args[:2] == ["pr", "merge"]:
                raise DeliveryError(
                    "gh.command_failed", {"stderr": "API rate limit exceeded"})
            return json.dumps({"merged": True, "sha": "b" * 40})
        with patch.object(self.remote, "_gh_json", return_value={
                "state": "OPEN", "headRefOid": self.record.head_commit,
                "mergeable": "MERGEABLE"}), patch.object(
                    self.remote, "_gh", side_effect=gh):
            result = self.remote.merge_exact_head(self.record)
        self.assertEqual(result["sha"], "b" * 40)
        rest = [call for call in calls if call[:3] == ["api", "-X", "PUT"]]
        self.assertEqual(len(rest), 1)
        self.assertIn(f"sha={self.record.head_commit}", rest[0])
        self.assertIn("merge_method=squash", rest[0])

    def test_moved_head_and_non_rate_failures_never_use_rest(self):
        with patch.object(self.remote, "_gh_json", return_value={
                "state": "OPEN", "headRefOid": "c" * 40,
                "mergeable": "MERGEABLE"}), patch.object(self.remote, "_gh") as gh:
            with self.assertRaises(DeliveryError):
                self.remote.merge_exact_head(self.record)
        gh.assert_not_called()
        calls = []
        def fail(args):
            calls.append(args)
            raise DeliveryError("gh.command_failed", {"stderr": "permission denied"})
        with patch.object(self.remote, "_gh_json", return_value={
                "state": "OPEN", "headRefOid": self.record.head_commit,
                "mergeable": "MERGEABLE"}), patch.object(
                    self.remote, "_gh", side_effect=fail):
            with self.assertRaises(DeliveryError):
                self.remote.merge_exact_head(self.record)
        self.assertEqual(len(calls), 1)


class RecomposeReverifyTest(NativeGraphCase):
    """Merge-time recompose-and-reverify: a guarded-lane mission's own
    verification_commands are re-run against the candidate composed onto
    current origin/main before _merge_delivered_locked ever reaches
    merge_exact_head. Fast-lane missions never invoke this at all.

    Reuses AutoMergeTest's fixture (policy/verification-runner mocks, repo
    setup, draft-ready helpers) as unbound methods rather than subclassing
    it, so this class does not re-discover and re-run all of its cases too.
    """

    setUp = AutoMergeTest.setUp
    _service = AutoMergeTest._service
    _to_draft_ready = AutoMergeTest._to_draft_ready
    _to_fast_draft_ready = AutoMergeTest._to_fast_draft_ready

    def _draft_ready_with(self, remote, *, fast=False):
        service = self._service(remote)
        view = (self._to_fast_draft_ready(service) if fast
                else self._to_draft_ready(service))
        self.assertEqual(view["state"], "DRAFT_READY", view)
        return service, view

    def _parked_with(self, remote=None):
        remote = remote or GatedMergeRemote(
            self.repo,
            dispositions=("verification_failed", "verification_failed"),
        )
        service, view = self._draft_ready_with(remote)
        service.merge_delivered(view["mission_id"], delegated_by="brian")
        parked = service.show(view["mission_id"])
        self.assertEqual(parked["state"], "RECOMPOSE_BLOCKED", parked)
        return service, parked, remote

    @staticmethod
    def _artifacts(service, node_type):
        return service.graph.nodes_of_type(node_type, limit=1000)

    def _blocked_merge(self, service, mission_id):
        """One operator merge whose gate blocks: the blockage it recorded."""
        with recorded_blockages(service) as recorded:
            outcome = service.merge_delivered(mission_id, delegated_by="brian")
        self.assertEqual(outcome["reason"], "delivery_attempt_recorded", outcome)
        self.assertEqual(len(recorded), 1, recorded)
        return recorded[0]

    def test_guarded_lane_red_parks_with_failing_command_named(self):
        remote = GatedMergeRemote(
            self.repo, dispositions=("verification_failed", "verification_failed"))
        service, view = self._draft_ready_with(remote)

        result = self._blocked_merge(service, view["mission_id"])

        self.assertFalse(result["merged"])
        self.assertEqual(result["blocker"], "recompose_reverify")
        self.assertEqual(result["reason"], "verification_failed")
        # Exactly one retry: the first check plus one recompose attempt,
        # never merge_exact_head, never a third try.
        self.assertEqual(remote.gate_calls, 2)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(len(remote.verification_commands_calls), 2)
        for calls in remote.verification_commands_calls:
            self.assertTrue(calls)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "RECOMPOSE_BLOCKED")
        decisions = [d for d in service.open_decisions()
                     if d["title"] == "Auto-merge blocked: https://example.test/pr/7"]
        self.assertEqual(len(decisions), 1)
        self.assertIn("python3 -m unittest", decisions[0]["why_now"])
        self.assertIn("exited 1", decisions[0]["why_now"])

    def test_fast_lane_unaffected_by_recompose_reverify(self):
        remote = GatedMergeRemote(
            self.repo, dispositions=("verification_failed",))
        service, view = self._draft_ready_with(remote, fast=True)

        result = self._blocked_merge(service, view["mission_id"])

        # Fast lane never wires verification_commands into the gate and
        # never drives a recompose retry, even when the gate itself returns
        # a disposition the guarded lane would treat specially.
        self.assertEqual(remote.gate_calls, 1)
        self.assertEqual(remote.verification_commands_calls, [None])
        self.assertEqual(result["blocker"], "composition_gate")
        self.assertNotEqual(result["blocker"], "recompose_reverify")
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "DRAFT_READY")

    def test_exactly_one_retry_on_base_move_then_green_merges(self):
        remote = GatedMergeRemote(
            self.repo, dispositions=("stale_inputs", "green"))
        service, view = self._draft_ready_with(remote)

        result = service.merge_delivered(view["mission_id"], delegated_by="brian")

        self.assertTrue(result["merged"])
        self.assertEqual(remote.gate_calls, 2)
        self.assertEqual(remote.merge_calls, 1)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "MERGED")

    def test_base_moving_again_mid_check_parks_without_unbounded_retry(self):
        remote = GatedMergeRemote(
            self.repo, dispositions=("stale_inputs", "stale_inputs"))
        service, view = self._draft_ready_with(remote)

        result = self._blocked_merge(service, view["mission_id"])

        self.assertFalse(result["merged"])
        self.assertEqual(result["blocker"], "recompose_reverify")
        self.assertEqual(result["reason"], "stale_inputs")
        # Never a third attempt: exactly the first check plus one retry.
        self.assertEqual(remote.gate_calls, 2)
        self.assertEqual(remote.merge_calls, 0)
        shown = service.show(view["mission_id"])
        self.assertEqual(shown["state"], "RECOMPOSE_BLOCKED")

    def test_owner_retry_clean_reviewed_head_merges_without_reverification(self):
        service, parked, remote = self._parked_with()
        before_verifications = len([
            node for node in self._artifacts(service, "Receipt")
            if node.payload.get("effect") == "verification"
        ])
        before_reviews = len(self._artifacts(service, "Review"))
        remote.dispositions.append("green")

        shown = service.retry_pipeline(parked["mission_id"])

        self.assertEqual(shown["state"], "MERGED")
        self.assertEqual(remote.gate_calls, 3)
        self.assertEqual(remote.merge_calls, 1)
        self.assertEqual(
            len([node for node in self._artifacts(service, "Receipt")
                 if node.payload.get("effect") == "verification"]),
            before_verifications,
        )
        self.assertEqual(len(self._artifacts(service, "Review")), before_reviews)
        recovery = [node for node in self._artifacts(service, "Event")
                    if node.payload.get("kind") == "recovery.pipeline_resumed"
                    and node.payload.get("source_state") == "RECOMPOSE_BLOCKED"]
        self.assertEqual(len(recovery), 1)
        transitions_to_draft = [
            node for node in self._artifacts(service, "Event")
            if node.payload.get("kind") == "workflow.transition"
            and node.payload.get("mission") == parked["mission_id"]
            and node.payload.get("prior_state") == "RECOMPOSE_BLOCKED"
            and node.payload.get("state") == "DRAFT_READY"
        ]
        self.assertEqual(len(transitions_to_draft), 1)
        self.assertEqual(
            transitions_to_draft[0].payload.get("trigger"), "retry_pipeline")

    def test_owner_retry_red_reparks_after_one_bounded_merge_attempt(self):
        service, parked, remote = self._parked_with()
        remote.dispositions.extend(
            ("verification_failed", "verification_failed"))

        shown = service.retry_pipeline(parked["mission_id"])

        self.assertEqual(shown["state"], "RECOMPOSE_BLOCKED")
        # One explicit request authorizes exactly one new composition attempt,
        # so the second queued disposition is never consumed: the doors landed
        # in agentos/recompose_recovery.py replaced the earlier unbounded
        # retry, which spent both (mission 01M2P4G8DVPW704JE7N5093TWE).
        self.assertEqual(remote.gate_calls, 3)
        self.assertEqual(remote.merge_calls, 0)
        receipts = [node for node in self._artifacts(service, "Receipt")
                    if node.payload.get("effect") == "prospective_merge_gate"]
        self.assertEqual(len(receipts), 3)

    def test_owner_retry_changed_or_dirty_candidate_is_typed_and_non_mutating(self):
        for dirty in (False, True):
            with self.subTest(dirty=dirty):
                service, parked, remote = self._parked_with()
                run = service.graph.require(parked["run_id"])
                worktree = Path(run.payload["allocation"]["worktree_path"])
                changed = worktree / ("dirty.txt" if dirty else "changed.txt")
                changed.write_text("changed after review\n")
                if not dirty:
                    _git(worktree, "add", changed.name)
                    # Name the committer: a Linux host without a domain
                    # name cannot derive one, and git refuses to commit.
                    _git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
                         "commit", "-m", "changed after review")
                observed_before = _git(worktree, "rev-parse", "HEAD")
                dirty_before = bool(_git(worktree, "status", "--porcelain"))
                hint = service.recovery_hint(parked["mission_id"])
                # A changed or dirty candidate cannot reuse its review, so the
                # recommendation names the one legal door instead of leaving the
                # owner without an action.
                self.assertEqual(hint["recommended_action"], "cancel")
                self.assertIn("superseding mission", hint["reason"])
                self.assertIn("dirty" if dirty else observed_before, hint["reason"])
                shown_hint = service.show(parked["mission_id"])["recovery_hint"]
                self.assertEqual(shown_hint, hint)
                nodes_before = sum(
                    len(self._artifacts(service, node_type))
                    for node_type in ("Event", "Receipt", "Decision", "Answer")
                )

                # The native store refuses a changed candidate with its typed
                # refusal; the hint above carries the reviewed-head wording.
                with self.assertRaises(StorageError) as raised:
                    service.retry_pipeline(parked["mission_id"])

                self.assertEqual(
                    str(raised.exception), "storage.pipeline_restart_candidate_changed")
                self.assertEqual(
                    service.show(parked["mission_id"])["state"],
                    "RECOMPOSE_BLOCKED",
                )
                self.assertEqual(_git(worktree, "rev-parse", "HEAD"), observed_before)
                self.assertEqual(
                    bool(_git(worktree, "status", "--porcelain")), dirty_before)
                nodes_after = sum(
                    len(self._artifacts(service, node_type))
                    for node_type in ("Event", "Receipt", "Decision", "Answer")
                )
                self.assertEqual(nodes_after, nodes_before)

    def test_recompose_blocked_cancel_closes_out_and_withdraws_decisions(self):
        service, parked, remote = self._parked_with()
        decision = [node for node in self._artifacts(service, "Decision")
                    if node.payload.get("title", "").startswith(
                        "Auto-merge blocked:")][-1]

        with self.assertRaises(ServiceError) as missing_reason:
            service.cancel(parked["mission_id"])
        self.assertEqual(missing_reason.exception.code, "cancel.reason_required")
        self.assertEqual(
            service.show(parked["mission_id"])["state"], "RECOMPOSE_BLOCKED")

        shown = service.cancel(
            parked["mission_id"], reason="composition will not be retried")

        self.assertEqual(shown["state"], "CANCELLED")
        answers = service.graph.neighbors(
            decision.id, edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload.get("choice"), "withdrawn")
        transition = [node for node in self._artifacts(service, "Event")
                      if node.payload.get("kind") == "workflow.transition"
                      and node.payload.get("mission") == parked["mission_id"]
                      and node.payload.get("prior_state") == "RECOMPOSE_BLOCKED"][-1]
        self.assertEqual(transition.payload.get("trigger"), "cancel")

    def test_recompose_blocked_cancel_records_validated_successor_lineage(self):
        service, parked, remote = self._parked_with()
        successor = service.graph.put_node(
            "Mission", {"goal": "superseding build"}, {"creator": "test"})

        shown = service.cancel(
            parked["mission_id"],
            reason={"tag": "owner_pivot", "note": "replaced by successor"},
            superseded_by=successor.id,
        )

        self.assertEqual(shown["state"], "CANCELLED")
        supersedes = service.graph.neighbors(
            successor.id, edge_type="supersedes", direction="out")
        self.assertEqual([node.id for _, node in supersedes], [parked["mission_id"]])

    def test_parked_merged_pr_sweep_opens_one_supersede_door_and_settles(self):
        """A RECOMPOSE_BLOCKED mission whose own PR merges externally (an
        operator hand-resolving the conflict, GitHub automerge landing it)
        gets exactly one merged_head_mismatch supersede door from the
        recurring sweep. Answering settles the superseded close-out, reclaims
        the worktree, and never fabricates a merge claim; a repeat sweep and
        a repeat answer are both idempotent."""
        pr_url = "https://github.com/t/t/pull/7"
        remote = GatedMergeRemote(
            self.repo,
            dispositions=("verification_failed", "verification_failed"),
            pr_url=pr_url)
        service, parked, remote = self._parked_with(remote)
        run = service.graph.require(parked["run_id"])
        worktree = Path(run.payload["allocation"]["worktree_path"])
        self.assertTrue(worktree.is_dir())
        remote.live_state = "MERGED"
        remote.merge_commit = "e" * 40
        remote.live_head = "b" * 40

        first = service.reconcile_supersession_cleanup()
        second = service.reconcile_supersession_cleanup()

        requested = [
            outcome for outcome in first
            if outcome.get("reason") == "merged_head_mismatch_decision_requested"
        ]
        self.assertEqual(len(requested), 1)
        self.assertTrue(requested[0]["read_only"])
        self.assertFalse(requested[0]["automatic_action"])
        self.assertFalse(any(
            str(outcome.get("reason", "")).startswith("merged_head_mismatch")
            for outcome in second))
        decisions = [node for node in self._artifacts(service, "Decision")
                     if node.payload.get("kind") == "merged_head_mismatch"]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(
            decisions[0].payload["parked_state"], "RECOMPOSE_BLOCKED")
        self.assertEqual(decisions[0].payload["options"], ["supersede"])
        self.assertIn("parked in RECOMPOSE_BLOCKED",
                      decisions[0].payload["why_now"])
        self.assertEqual(
            service.show(parked["mission_id"])["state"], "RECOMPOSE_BLOCKED")
        self.assertIn(
            "merged_head_mismatch",
            [d["kind"] for d in service.open_decisions()
             if d["mission_id"] == parked["mission_id"]])

        settled = service.answer_decision(
            decision_id=decisions[0].id, choice="supersede", approver="brian")

        self.assertEqual(settled["state"], "CANCELLED")
        self.assertEqual(settled["displayed_state"], "SUPERSEDED")
        self.assertEqual(settled["superseded_by"], pr_url)
        self.assertIsNone(service._receipt_for(parked["run_id"], "merge"))
        self.assertEqual(
            [d for d in service.open_decisions()
             if d["mission_id"] == parked["mission_id"]], [])
        self.assertFalse(worktree.exists())
        repeated = service.answer_decision(
            decision_id=decisions[0].id, choice="supersede", approver="brian")
        self.assertEqual(repeated["state"], "CANCELLED")
        answers = service.graph.neighbors(
            decisions[0].id, edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)

    def test_parked_open_pr_sweep_leaves_recovery_doors_untouched(self):
        """An OPEN PR on a RECOMPOSE_BLOCKED mission raises no settlement
        door: the sweep records nothing for it and retry_pipeline keeps
        working exactly as before."""
        service, parked, remote = self._parked_with()
        self.assertEqual(
            service.recovery_hint(parked["mission_id"])["recommended_action"],
            "retry_pipeline")

        outcomes = service.reconcile_supersession_cleanup()

        self.assertFalse(any(
            str(outcome.get("reason", "")).startswith("merged_head_mismatch")
            for outcome in outcomes))
        self.assertEqual(
            [node for node in self._artifacts(service, "Decision")
             if node.payload.get("kind") == "merged_head_mismatch"], [])
        self.assertEqual(
            service.show(parked["mission_id"])["state"], "RECOMPOSE_BLOCKED")
        self.assertEqual(
            service.recovery_hint(parked["mission_id"])["recommended_action"],
            "retry_pipeline")
        remote.dispositions.append("green")
        self.assertEqual(
            service.retry_pipeline(parked["mission_id"])["state"], "MERGED")

    def test_hint_and_blockage_copy_name_only_legal_accepted_actions(self):
        retry_service, retry_parked, retry_remote = self._parked_with()
        hint = retry_service.recovery_hint(retry_parked["mission_id"])
        self.assertEqual(hint["recommended_action"], "retry_pipeline")
        self.assertNotIn("No recovery action is required", hint["reason"])
        decision = [node for node in self._artifacts(retry_service, "Decision")
                    if node.payload.get("title", "").startswith(
                        "Auto-merge blocked:")][-1]
        copy = decision.payload.get("consequence_if_ignored", "")
        self.assertIn("retried", copy)
        self.assertIn("cancelled", copy)

        transitions.check_transition(
            "RECOMPOSE_BLOCKED", "DRAFT_READY", "retry_pipeline")
        transitions.check_transition(
            "RECOMPOSE_BLOCKED", "CANCELLED", "cancel")
        retry_remote.dispositions.append("green")
        self.assertEqual(
            retry_service.retry_pipeline(retry_parked["mission_id"])["state"],
            "MERGED",
        )
        cancel_service, cancel_parked, _ = self._parked_with()
        self.assertEqual(
            cancel_service.cancel(
                cancel_parked["mission_id"], reason="owner cancelled")["state"],
            "CANCELLED",
        )


class NativeMechanicalRedeliveryTest(NativeGraphCase):
    """Owner recovery answers execute once against the native workflow store."""

    setUp = AutoMergeTest.setUp
    _service = AutoMergeTest._service

    _to_draft_ready = AutoMergeTest._to_draft_ready
    _to_fast_draft_ready = AutoMergeTest._to_fast_draft_ready
    _mechanical_ready = AutoMergeTest._mechanical_ready
    _redelivery_receipts = staticmethod(AutoMergeTest._redelivery_receipts)

    def _answer_observed_delivery(self, service, mission_id, *, choice="resume"):
        observed = service.observe_draft_ready(mission_id)
        self.assertEqual(observed.get("reason"), "delivery_recovery_requested", observed)
        self.assertIn("decision_id", observed)
        decision = service.graph.require(observed["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        self.assertEqual(decision.payload["run_id"], service.show(mission_id)["run_id"])
        return observed, service.answer_decision(
            decision_id=decision.id, choice=choice, approver="brian")
    _answers = staticmethod(CeremonyAutoAnswerTest._answers)

    def test_land_answer_invokes_redelivery_seam_exactly_once(self):
        """Answering "Land on current main" invokes the existing mechanical
        redelivery machinery — the supersession/redelivery seam — exactly
        once; no new delivery mechanics are introduced."""
        remote = MechanicalRemote(self.repo, mergeable="CONFLICTING")
        service, view = self._mechanical_ready(remote)
        manager = ProofManager()
        with patch.object(service, "_worktree_manager", return_value=manager), \
                patch.object(manager, "mechanical_redelivery", wraps=manager.mechanical_redelivery) as mechanical:
            observed, result = self._answer_observed_delivery(
                service, view["mission_id"], choice="resume")
        decision = service.graph.require(observed["decision_id"])
        self.assertEqual(decision.payload["option_labels"]["resume"],
                         "Land on current main")
        self.assertEqual(result["state"], "MERGED", result)
        self.assertEqual(remote.push_calls, 1)
        mechanical.assert_called_once()
        starts = self._redelivery_receipts(
            service, "mechanical_redelivery_start")
        self.assertEqual(len(starts), 1)

    def test_driver_observes_dirty_pr_and_records_complete_audit_evidence(self):
        remote = MechanicalRemote(self.repo, merge_state="DIRTY")
        service, view = self._mechanical_ready(remote)
        reviews_before = len(service.graph.nodes_of_type("Review", limit=100))
        manager = ProofManager()
        with patch.object(service, "_worktree_manager", return_value=manager):
            observed, result = self._answer_observed_delivery(
                service, view["mission_id"])
        self.assertEqual(observed["reason"], "delivery_recovery_requested")
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(result["state"], "MERGED", result)
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(manager.restore_calls, 1)
        starts = self._redelivery_receipts(
            service, "mechanical_redelivery_start")
        terminals = self._redelivery_receipts(service, "mechanical_redelivery")
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(terminals), 1)
        evidence = terminals[0].payload
        for key in ("attempt", "trigger", "old_base", "new_base",
                    "old_head", "new_head", "diff_of_diffs",
                    "canonical_command", "canonical_result", "push_result",
                    "final_disposition"):
            self.assertIn(key, evidence)
        self.assertEqual(evidence["trigger"]["merge_state_status"], "DIRTY")
        self.assertEqual(
            len(service.graph.nodes_of_type("Review", limit=100)),
            reviews_before, "mechanical delivery must preserve binding review")

    def test_answer_crash_gap_reconciles_after_restart_without_duplicate(self):
        """Native supersession commits Answer and close-out together; a
        crash in cleanup cannot reopen the decision or duplicate delivery."""
        remote = StubRemote(
            self.repo, live_state="MERGED", merge_commit="e" * 40,
            live_head="b" * 40,
            pr_url="https://github.com/t/t/pull/7")
        service = self._service(remote)
        view = self._to_draft_ready(service)
        observed = service.observe_draft_ready(view["mission_id"])
        with patch.object(service, "_cleanup_cancelled_worktree",
                          side_effect=RuntimeError("injected crash gap")):
            with self.assertRaisesRegex(RuntimeError, "injected crash gap"):
                service.answer_decision(
                    decision_id=observed["decision_id"], choice="supersede",
                    approver="brian")
        self.assertEqual(service.show(view["mission_id"])["state"],
                         "CANCELLED")

        restarted = self._service(remote)
        with patch("agentos.service.time.time", return_value=time.time() + 301):
            replayed = restarted.answer_decision(
                decision_id=observed["decision_id"], choice="supersede", approver="brian")

        self.assertEqual(replayed["state"], "CANCELLED")
        self.assertEqual(replayed["displayed_state"], "SUPERSEDED")
        answers = restarted.graph.neighbors(
            observed["decision_id"], edge_type="answers", direction="in")
        self.assertEqual(len(answers), 1)
        self.assertIsNone(restarted._receipt_for(view["run_id"], "merge"))

    def test_terminal_proof_failures_block_once_without_remote_update(self):
        for disposition in ("textual_conflicts", "content_delta",
                            "canonical_gate_failed",
                            "canonical_gate_unavailable"):
            with self.subTest(disposition=disposition):
                # Poll facts are append-only and keyed by repository/PR.
                # Each disposition owns a fresh workspace and checkout, so
                # PR #7 cannot reuse the prior disposition's observation.
                fixture = NativeMechanicalRedeliveryTest("runTest")
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                remote = MechanicalRemote(fixture.repo, mergeable="CONFLICTING")
                service, view = fixture._mechanical_ready(remote)
                now = time.time()
                with patch.object(service, "_worktree_manager",
                                  return_value=ProofManager(disposition)):
                    with patch("agentos.service.time.time", return_value=now):
                        observed, first = fixture._answer_observed_delivery(
                            service, view["mission_id"])
                    # The first observation is stamped by the database clock,
                    # after real time has passed; step just past the 300 s
                    # pacing window from that real moment, not from `now`.
                    later = max(now, time.time()) + 301
                    with patch("agentos.service.time.time", return_value=later):
                        second = service.observe_draft_ready(view["mission_id"])
                self.assertEqual(
                    observed["reason"], "delivery_recovery_requested")
                self.assertEqual(first["state"], "DRAFT_READY")
                self.assertEqual(remote.push_calls, 0)
                self.assertEqual(remote.merge_calls, 0)
                self.assertEqual(len(self._redelivery_receipts(service, "mechanical_redelivery_start")), 1)
                terminals = self._redelivery_receipts(service, "mechanical_redelivery")
                self.assertEqual(len(terminals), 1)
                self.assertEqual(terminals[0].payload["final_disposition"], disposition)
                self.assertFalse(terminals[0].payload["remote_operation_invoked"])
                self.assertEqual(len(self._answers(service, observed["decision_id"])), 1)
                decisions = [d for d in service.open_decisions()
                             if d.get("kind") == "auto_merge_blocked"]
                self.assertEqual(len(decisions), 1)
                self.assertEqual(
                    second["reason"], "delivery_recovery_already_recorded")
                self.assertEqual(len([d for d in service.open_decisions()
                                      if d.get("kind") ==
                                      "auto_merge_blocked"]),
                                 1)

    def test_remote_race_is_not_retried_after_restart(self):
        remote = MechanicalRemote(self.repo, merge_state="BEHIND")
        service, view = self._mechanical_ready(remote)
        remote.push_error = RuntimeError("base lease moved")
        with patch.object(service, "_worktree_manager",
                          return_value=ProofManager()):
            _, first = self._answer_observed_delivery(
                service, view["mission_id"])
        self.assertEqual(first["state"], "DRAFT_READY")
        self.assertEqual(len(self._redelivery_receipts(
            service, "mechanical_redelivery_start")), 1)
        remote.push_error = None
        restarted = self._service(remote)
        with patch("agentos.service.time.time", return_value=time.time() + 300), \
                patch.object(restarted, "_worktree_manager") as manager:
            second = restarted.observe_draft_ready(view["mission_id"])
        self.assertEqual(second["reason"],
                         "delivery_recovery_already_recorded")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 1)
        starts = self._redelivery_receipts(
            restarted, "mechanical_redelivery_start")
        self.assertEqual([n.payload["attempt"] for n in starts], [1])

    def test_post_push_failure_restores_remote_and_local_reviewed_heads(self):
        remote = MechanicalRemote(self.repo, mergeable="CONFLICTING")
        service, view = self._mechanical_ready(remote)
        remote.merge_error = RuntimeError("merge API unavailable")
        manager = ProofManager()
        with patch.object(service, "_worktree_manager", return_value=manager):
            _, result = self._answer_observed_delivery(
                service, view["mission_id"])
        self.assertEqual(result["state"], "DRAFT_READY")
        self.assertEqual(remote.rollback_calls, 1)
        self.assertFalse(remote.pushed)
        self.assertEqual(manager.restore_calls, 1)
        terminal = self._redelivery_receipts(
            service, "mechanical_redelivery")[-1].payload
        self.assertTrue(terminal["remote_rollback"]["restored"])
        self.assertTrue(terminal["local_restore"]["ok"])

    def test_sweep_resumes_delivery_recovery_once_block_reason_is_gone(self):
        """CONFLICTING keeps the card untouched; policy off keeps a
        mergeable card untouched; policy on + MERGEABLE records one resume
        Answer by agentos-policy that invokes the existing redelivery
        machinery exactly as an operator resume does."""
        remote = MechanicalRemote(self.repo, mergeable="CONFLICTING")
        service, view = self._mechanical_ready(remote)
        observed = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(observed["reason"], "delivery_recovery_requested")
        decision_id = observed["decision_id"]

        # Policy on, block reason still present: untouched.
        self.ceremony_auto_answers = True
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision_id), [])
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(remote.push_calls, 0)

        # Policy off, block reason gone: still untouched.
        remote.mergeable = "MERGEABLE"
        self.ceremony_auto_answers = False
        service.reconcile_supersession_cleanup()
        self.assertEqual(self._answers(service, decision_id), [])
        self.assertEqual(remote.push_calls, 0)

        # Policy on + observed MERGEABLE: one resume through the existing
        # mechanical-redelivery seam, identical to an operator answer.
        self.ceremony_auto_answers = True
        manager = ProofManager()
        # Run the background resume synchronously through the start seam.
        service.ceremony_resume_start = lambda work: work()
        with patch.object(service, "_worktree_manager",
                          return_value=manager):
            service.reconcile_supersession_cleanup()
        answers = self._answers(service, decision_id)
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "resume")
        self.assertEqual(answers[0][1].payload["approver"], "agentos-policy")
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(len(self._redelivery_receipts(
            service, "mechanical_redelivery_start")), 1)
        self.assertEqual(service.show(view["mission_id"])["state"], "MERGED")


class MechanicalRedeliveryBaselineConflictTest(unittest.TestCase):
    """Real-Git proof for the redelivery-only generated baseline exception."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    @staticmethod
    def _write_baselines(repo, *, update_rule):
        payload = _canonical_ratchet(
            near_clone_lines=20, update_rule=update_rule)
        (repo / RATCHET_BASELINES_PATH).write_text(
            json.dumps(payload, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")

    def _case(self, label, *, mixed_conflict=False):
        root = self.root / label
        root.mkdir()
        origin = root / "origin.git"
        subprocess.run(
            ["/usr/bin/git", "init", "--bare", str(origin)], check=True,
            capture_output=True)
        repo = root / "repo"
        subprocess.run(
            ["/usr/bin/git", "clone", str(origin), str(repo)], check=True,
            capture_output=True)
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.test")
        _git(repo, "switch", "-c", "main")
        (repo / "src").mkdir()
        (repo / "src" / "original.py").write_text(
            "VALUE = 'original'\n", encoding="utf-8")
        (repo / "tools").mkdir()
        (repo / "tests").mkdir()
        shutil.copyfile(
            Path(__file__).resolve().parents[1] / "tools" / "slopcheck.py",
            repo / "tools" / "slopcheck.py")
        (repo / "tools" / "slopcheck_debt_ledger.json").write_text(json.dumps({
            "schema": "agentos.slopcheck-debt-ledger.v1", "records": [],
        }), encoding="utf-8")
        (repo / "shared.txt").write_text("original\n", encoding="utf-8")
        (repo / RATCHET_BASELINES_PATH).write_text(json.dumps(
            _canonical_ratchet(
                near_clone_lines=20, update_rule="initial"),
            indent=1, sort_keys=True) + "\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial")
        old_base = _git(repo, "rev-parse", "HEAD")
        _git(repo, "push", "-u", "origin", "main")

        _git(repo, "switch", "-c", "reviewed", old_base)
        (repo / "src" / "mission.py").write_text(
            "VALUE = 'mission'\n", encoding="utf-8")
        if mixed_conflict:
            (repo / "shared.txt").write_text("mission\n", encoding="utf-8")
        self._write_baselines(repo, update_rule="mission")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "reviewed contribution")
        reviewed_head = _git(repo, "rev-parse", "HEAD")

        _git(repo, "switch", "main")
        (repo / "src" / "base.py").write_text(
            "VALUE = 'base'\n", encoding="utf-8")
        if mixed_conflict:
            (repo / "shared.txt").write_text("base\n", encoding="utf-8")
        self._write_baselines(repo, update_rule="base")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "advance main")
        new_base = _git(repo, "rev-parse", "HEAD")
        _git(repo, "push", "origin", "main")

        manager = WorktreeManager(
            repository_root=repo, allocation_root=root / "allocations")
        allocation = manager.allocate(
            run_id="redelivery", base_commit=reviewed_head,
            branch_name=f"agentos/{label}")
        return manager, allocation, old_base, reviewed_head, new_base

    @staticmethod
    def _redeliver(manager, allocation, old_base, reviewed_head, new_base,
                   *, canonical_argv=None):
        if canonical_argv is None:
            canonical_argv = [
                sys.executable, "-c",
                "import json,pathlib,sys; data=json.loads(pathlib.Path("
                "'tools/slopcheck_baselines.json').read_text()); "
                "sys.exit('observations' in data)",
            ]
        return manager.mechanical_redelivery(
            allocation, expected_head=reviewed_head, old_base=old_base,
            new_base=new_base, base_branch="main",
            canonical_argv=canonical_argv)

    def test_baseline_only_conflict_recomputes_and_completes_merge(self):
        case = self._case("baseline-only")
        manager, allocation, old_base, reviewed_head, new_base = case

        result = self._redeliver(*case)

        self.assertEqual(result["disposition"], "ready_to_push", result)
        self.assertEqual(result["conflicts"], [RATCHET_BASELINES_PATH])
        resolution = result["conflict_resolution"]
        worktree = Path(allocation.worktree_path)
        measured = slopcheck.measure_near_clone_lines(worktree)
        self.assertEqual(resolution["path"], RATCHET_BASELINES_PATH)
        self.assertEqual(
            resolution["method"], "tools/slopcheck.py ratchet-baselines --write")
        self.assertEqual(resolution["recomputed_measures"], [{
            "measure": "near_clone_lines", "old": 20, "new": measured}])
        self.assertEqual(resolution["resulting_head"], result["new_head"])
        self.assertEqual(result["diff_of_diffs"]["allowed_mechanical_changes"],
                         [RATCHET_BASELINES_PATH])
        self.assertTrue(result["diff_of_diffs"]["equivalent"])
        recorded = json.loads(
            (worktree / RATCHET_BASELINES_PATH).read_text(encoding="utf-8"))
        self.assertEqual(recorded["ceilings"]["near_clone_lines"], measured)
        self.assertEqual(_git(worktree, "rev-parse", "HEAD"),
                         result["new_head"])
        self.assertEqual(_git(worktree, "status", "--porcelain"), "")
        self.assertEqual(len(_git(
            worktree, "show", "-s", "--format=%P", "HEAD").split()), 2)

    def test_baseline_and_other_conflict_still_refuses_and_restores(self):
        case = self._case("mixed-conflict", mixed_conflict=True)
        manager, allocation, old_base, reviewed_head, new_base = case

        result = self._redeliver(*case)

        self.assertEqual(result["disposition"], "textual_conflicts", result)
        self.assertEqual(result["conflicts"], sorted([
            RATCHET_BASELINES_PATH, "shared.txt"]))
        self.assertNotIn("conflict_resolution", result)
        self.assertEqual(result["rollback"], {
            "head": reviewed_head, "clean": True, "ok": True})
        worktree = Path(allocation.worktree_path)
        self.assertEqual(_git(worktree, "rev-parse", "HEAD"), reviewed_head)
        self.assertEqual(_git(worktree, "status", "--porcelain"), "")

    def test_resolution_failures_restore_reviewed_head_cleanly(self):
        recompute_case = self._case("recompute-failure")
        run = subprocess.run
        def fail_recompute(argv, **kwargs):
            if "ratchet-baselines" in argv:
                return subprocess.CompletedProcess(argv, 9, "", "failed")
            return run(argv, **kwargs)
        with patch("agentos.runner.worktrees.subprocess.run",
                   side_effect=fail_recompute):
            recompute = self._redeliver(*recompute_case)
        self.assertEqual(
            recompute["disposition"], "redelivery.baseline_recompute_failed")
        for result, allocation, reviewed_head in [(
                recompute, recompute_case[1], recompute_case[3])]:
            worktree = Path(allocation.worktree_path)
            self.assertEqual(result["rollback"], {
                "head": reviewed_head, "clean": True, "ok": True})
            self.assertEqual(_git(worktree, "rev-parse", "HEAD"), reviewed_head)
            self.assertEqual(_git(worktree, "status", "--porcelain"), "")

        gate_case = self._case("gate-failure")
        gate = self._redeliver(
            *gate_case, canonical_argv=[sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(gate["disposition"], "canonical_gate_failed")
        worktree = Path(gate_case[1].worktree_path)
        self.assertEqual(gate["rollback"], {
            "head": gate_case[3], "clean": True, "ok": True})
        self.assertEqual(_git(worktree, "rev-parse", "HEAD"), gate_case[3])
        self.assertEqual(_git(worktree, "status", "--porcelain"), "")


class RegenerateRatchetBaselinesTest(unittest.TestCase):
    """agentos.runner.deliver.regenerate_ratchet_baselines: the unconditional
    fallback for a tools/slopcheck_baselines.json-only merge conflict that
    reconcile_ratchet_conflict declines (composed drift not explained by the
    two sides' own recorded deltas, or an unrelated same-key collision) --
    baseline values become the live measured composed-tree values instead
    of falling through to the manual textual_conflicts remedy.

    Hermetic: real local git repositories only, following the same pattern
    as tests/test_merge_ratchet_reconciliation.py."""

    BASE_BASELINES = _canonical_ratchet()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "base.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "tools").mkdir()
        self._write_baselines(self.BASE_BASELINES)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.base_tip = _git(self.repo, "rev-parse", "HEAD")

    def _write_baselines(self, payload):
        (self.repo / RATCHET_BASELINES_PATH).write_text(
            json.dumps(payload, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")

    def _branch(self, name, *, filename, update_rule):
        """New branch off base_tip: adds one non-conflicting trivial file
        and edits the free-text update_rule key -- a merge conflict on the
        baselines file wholly unrelated to any ratchet-measure move."""
        _git(self.repo, "checkout", "-q", "-b", name, self.base_tip)
        (self.repo / "pkg" / filename).write_text(
            f"def f_{name}(a, b):\n    return a * b\n", encoding="utf-8")
        self._write_baselines({**self.BASE_BASELINES, "update_rule": update_rule})
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", name)
        return _git(self.repo, "rev-parse", "HEAD")

    def _conflicted_scratch(self, *, candidate, base, label="scratch"):
        scratch = Path(self.temp.name) / label
        _git(self.repo, "worktree", "add", "-q", "--detach", str(scratch), candidate)
        merge = subprocess.run(
            ["/usr/bin/git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "merge", "--no-edit", base],
            cwd=scratch, text=True, capture_output=True,
        )
        self.assertNotEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        conflicts = sorted(filter(None, subprocess.run(
            ["/usr/bin/git", "diff", "--name-only", "--diff-filter=U"],
            cwd=scratch, text=True, capture_output=True, check=True,
        ).stdout.splitlines()))
        self.assertEqual(conflicts, [RATCHET_BASELINES_PATH])
        return scratch

    def test_declined_by_reconcile_still_regenerates_mechanically(self):
        c_tip = self._branch("mission_c", filename="c.py", update_rule="rule c")
        d_tip = self._branch("mission_d", filename="d.py", update_rule="rule d")
        scratch = self._conflicted_scratch(candidate=d_tip, base=c_tip)

        # reconcile_ratchet_conflict declines: this is an unrelated same-key
        # (update_rule) collision, not a ratchet-measure move at all.
        self.assertIsNone(reconcile_ratchet_conflict(
            self.repo, scratch, candidate=d_tip, base=c_tip))

        resolution = regenerate_ratchet_baselines(
            self.repo, scratch, candidate=d_tip, base=c_tip)

        self.assertIsNotNone(resolution)
        live_near = slopcheck.measure_near_clone_lines(scratch)
        merged = json.loads(resolution["content"])
        self.assertEqual(merged["ceilings"]["near_clone_lines"], live_near)
        self.assertEqual(merged["ceilings"]["hotspots"], {})

        near_entry = next(
            e for e in resolution["regenerated"] if e["measure"] == "near_clone_lines")
        self.assertEqual(near_entry["subject"], "repo")
        self.assertEqual(near_entry["recorded_candidate"], 0)
        self.assertEqual(near_entry["recorded_base"], 0)
        self.assertEqual(near_entry["regenerated"], live_near)

        provenance = merged["reconciliation"]
        self.assertEqual(
            provenance["kind"], "structure_ratchet_baseline_regeneration")
        self.assertEqual(provenance["candidate"], d_tip)
        self.assertEqual(provenance["base"], c_tip)
        self.assertEqual(provenance["measures"], resolution["regenerated"])

        # No operator/manual JSON edit: stage and finish the merge exactly
        # as GitHubDraftRemote.prospective_merge_gate does, then prove the
        # finalized composed tree needs no follow-up correction.
        (scratch / RATCHET_BASELINES_PATH).write_text(
            resolution["content"], encoding="utf-8")
        _git(scratch, "add", RATCHET_BASELINES_PATH)
        _git(scratch, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "-q", "--no-edit")
        recorded = json.loads(
            (scratch / RATCHET_BASELINES_PATH).read_text(encoding="utf-8"))
        self.assertEqual(
            slopcheck.measure_near_clone_lines(scratch),
            recorded["ceilings"]["near_clone_lines"])

    def test_hotspot_measures_regenerate_to_the_real_live_value(self):
        """Both sides recorded a WRONG value for an unchanged hotspot file
        (neither branch's own diff touches it) -- the composed value must
        be the real measurement, not either side's bogus record, proving
        regeneration measures live rather than trusting recorded numbers."""
        true_loc = slopcheck.measure_hotspot(self.repo, "pkg/base.py")["loc"]
        hotspot_baselines = _canonical_ratchet(hotspots={"pkg/base.py": {
            "loc": true_loc, "high_cc_functions": 0, "high_cc_mass": 0.0}})
        self._write_baselines(hotspot_baselines)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "declare hotspot")
        self.base_tip = _git(self.repo, "rev-parse", "HEAD")

        _git(self.repo, "checkout", "-q", "-b", "mission_e", self.base_tip)
        (self.repo / "pkg" / "e.py").write_text(
            "def f_mission_e(a, b):\n    return a * b\n", encoding="utf-8")
        self._write_baselines(_canonical_ratchet(hotspots={"pkg/base.py": {
            "loc": true_loc + 97, "high_cc_functions": 0,
            "high_cc_mass": 0.0}}))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "mission_e bogus re-record")
        e_tip = _git(self.repo, "rev-parse", "HEAD")

        _git(self.repo, "checkout", "-q", "-b", "mission_f", self.base_tip)
        (self.repo / "pkg" / "f.py").write_text(
            "def f_mission_f(a, b):\n    return a * b\n", encoding="utf-8")
        self._write_baselines(_canonical_ratchet(hotspots={"pkg/base.py": {
            "loc": true_loc + 50, "high_cc_functions": 0,
            "high_cc_mass": 0.0}}))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "mission_f bogus re-record")
        f_tip = _git(self.repo, "rev-parse", "HEAD")

        scratch = self._conflicted_scratch(
            candidate=f_tip, base=e_tip, label="scratch-hotspot")

        self.assertIsNone(reconcile_ratchet_conflict(
            self.repo, scratch, candidate=f_tip, base=e_tip))

        resolution = regenerate_ratchet_baselines(
            self.repo, scratch, candidate=f_tip, base=e_tip)

        self.assertIsNotNone(resolution)
        merged = json.loads(resolution["content"])
        self.assertEqual(
            merged["ceilings"]["hotspots"]["pkg/base.py"]["loc"],
            true_loc)

        loc_entry = next(
            e for e in resolution["regenerated"]
            if e["subject"] == "pkg/base.py" and e["measure"] == "loc")
        self.assertEqual(loc_entry["recorded_candidate"], true_loc + 50)
        self.assertEqual(loc_entry["recorded_base"], true_loc + 97)
        self.assertEqual(loc_entry["regenerated"], true_loc)


class ProspectiveCompositionBaselineRegenerationTest(unittest.TestCase):
    """Prospective composition (GitHubDraftRemote.prospective_merge_gate)
    auto-resolves a merge conflict confined to tools/slopcheck_baselines.json
    by mechanically regenerating it from live measures of the composed tree
    -- even when the drift is not explained by either side's own recorded
    delta -- so baseline drift never needs operator conflict surgery. A
    conflict touching any OTHER path keeps today's refuse-and-report
    textual_conflicts behavior unchanged."""

    BASE_BASELINES = _canonical_ratchet()

    def setUp(self):
        dependency_probe = patch.object(
            verify, "_python_user_dependency", return_value=(None, ()))
        dependency_probe.start()
        self.addCleanup(dependency_probe.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.origin = root / "origin.git"
        subprocess.run(["git", "init", "--bare", str(self.origin)], check=True,
                       capture_output=True)
        self.repo = root / "repo"
        subprocess.run(["git", "clone", str(self.origin), str(self.repo)],
                       check=True, capture_output=True)
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@example.test")
        _git(self.repo, "switch", "-c", "trunk")
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "base.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "tools").mkdir()
        self._write_baselines(self.BASE_BASELINES)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "base")
        _git(self.repo, "push", "-u", "origin", "trunk")
        self.base_tip = _git(self.repo, "rev-parse", "HEAD")
        self.remote = GitHubDraftRemote(self.repo)

    def _write_baselines(self, payload):
        (self.repo / RATCHET_BASELINES_PATH).write_text(
            json.dumps(payload, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")

    def _push_branch(self, name, *, filename, update_rule,
                     also_touch_base=False):
        _git(self.repo, "switch", "-c", name, self.base_tip)
        (self.repo / "pkg" / filename).write_text(
            f"def f_{name}(a, b):\n    return a * b\n", encoding="utf-8")
        if also_touch_base:
            (self.repo / "pkg" / "base.py").write_text(
                f"def add(a, b):\n    return a + b  # {name}\n",
                encoding="utf-8")
        self._write_baselines({**self.BASE_BASELINES, "update_rule": update_rule})
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", name)
        _git(self.repo, "push", "-u", "origin", name)
        return _git(self.repo, "rev-parse", "HEAD")

    @staticmethod
    def _record(*, base_branch, head_branch, head_commit):
        return PullRequestRecord(
            number=1, url="https://example.test/1", repository="owner/repo",
            base_branch=base_branch, head_branch=head_branch,
            head_commit=head_commit, is_draft=True,
        )

    def test_baselines_only_conflict_composes_mechanically(self):
        base_tip = self._push_branch(
            "mission_c", filename="c.py", update_rule="rule c")
        candidate_tip = self._push_branch(
            "mission_d", filename="d.py", update_rule="rule d")
        record = self._record(
            base_branch="mission_c", head_branch="mission_d",
            head_commit=candidate_tip)

        result = self.remote.prospective_merge_gate(
            record, base=base_tip, candidate=candidate_tip,
            verification_commands=[
                [sys.executable, "-c", "import sys; sys.exit(0)"]],
        )

        self.assertEqual(result["disposition"], "green", result)
        self.assertIn("baseline_regeneration", result)
        self.assertNotIn("ratchet_reconciliation", result)
        measures = result["baseline_regeneration"]
        near_entry = next(e for e in measures if e["measure"] == "near_clone_lines")
        self.assertEqual(near_entry["recorded_candidate"], 0)
        self.assertEqual(near_entry["recorded_base"], 0)
        self.assertIsInstance(near_entry["regenerated"], int)
        # The always-on structure-ratchet lane (and any other impacted
        # lane) still runs against the composed tree after regeneration.
        self.assertTrue(result["verification_observations"])

        prospective = result["prospective"]
        show = subprocess.run(
            ["/usr/bin/git", "-C", str(self.repo), "show",
             f"{prospective}:{RATCHET_BASELINES_PATH}"],
            capture_output=True, text=True, check=True,
        ).stdout
        recorded = json.loads(show)
        self.assertEqual(
            recorded["ceilings"]["near_clone_lines"],
            near_entry["regenerated"])
        provenance = recorded["reconciliation"]
        self.assertEqual(
            provenance["kind"], "structure_ratchet_baseline_regeneration")
        self.assertEqual(provenance["base"], base_tip)
        self.assertEqual(provenance["candidate"], candidate_tip)

    def test_conflict_touching_another_path_is_refused_unchanged(self):
        base_tip = self._push_branch(
            "mission_g", filename="g.py", update_rule="rule g",
            also_touch_base=True)
        candidate_tip = self._push_branch(
            "mission_h", filename="h.py", update_rule="rule h",
            also_touch_base=True)
        record = self._record(
            base_branch="mission_g", head_branch="mission_h",
            head_commit=candidate_tip)

        result = self.remote.prospective_merge_gate(
            record, base=base_tip, candidate=candidate_tip,
        )

        self.assertEqual(result["disposition"], "textual_conflicts", result)
        self.assertEqual(
            result["conflicts"], sorted([RATCHET_BASELINES_PATH, "pkg/base.py"]))
        self.assertNotIn("baseline_regeneration", result)
        self.assertNotIn("ratchet_reconciliation", result)


if __name__ == "__main__":
    unittest.main()


class AdditiveManifestConflictTest(unittest.TestCase):
    """Real disposable Git through the service; verification cells are stubbed."""

    MANIFEST = "tests/gate_manifest.json"
    LANES = [["test_shared", "test_consumer"], ["test_other"]]

    def fixture(self, candidate_lanes, main_lanes, *, candidate_fields=None,
                main_fields=None, extra_conflict=None, missing=()):
        from tests import test_mechanical_test_redelivery as redelivery

        fixture = redelivery.MechanicalTestRedelivery()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = {"canonical_lanes": self.LANES,
                    "hermetic_modules": ["test_shared", "test_consumer"],
                    "schema_version": 1}
        fixture.base = redelivery.commit(fixture.repo, {
            self.MANIFEST: json.dumps(original),
            "tests/test_other.py": "def test_other(): pass\n"})
        redelivery.git(fixture.worktree, "reset", "--hard", fixture.base)

        def files(lanes, fields, side):
            manifest = {**original, "canonical_lanes": lanes, **(fields or {})}
            result = {self.MANIFEST: json.dumps(manifest)}
            existing = {name for lane in self.LANES for name in lane}
            for name in {name for lane in lanes for name in lane} - existing - set(missing):
                result[f"tests/{name}.py"] = f"def {name}(): pass\n"
            if extra_conflict:
                result[extra_conflict] = f"# {side}\n"
            return result

        fixture.branches(files(candidate_lanes, candidate_fields, "candidate"),
                         files(main_lanes, main_fields, "main"))
        fixture.service()
        fixture.mission.payload["writable_paths"] = [self.MANIFEST, "tests/*.py"]
        return fixture

    def composed_manifest(self, fixture, result):
        from tests.test_mechanical_test_redelivery import git

        self.assertTrue(result.get("automatic_action"), [n.payload for n in fixture.subject.graph.nodes])
        head = result["pushed_head"]
        self.assertEqual(fixture.remote.pushes, [head])
        self.assertTrue(fixture.cell_calls)
        self.assertTrue(all(call["head_commit"] == head for call in fixture.cell_calls))
        self.assertEqual(fixture.cell_calls[0]["argv"], ["python3", "-c", "pass"])
        receipt = next(n.payload for n in fixture.subject.graph.nodes if n.type == "Receipt")
        gate = receipt["prospective_merge_gate"]
        self.assertEqual(gate["conflicts"], [self.MANIFEST])
        self.assertEqual(gate["manifest_composition"]["method"], "additive_canonical_lanes")
        self.assertEqual(gate["verification_head"], head)
        self.assertEqual(git(fixture.origin, "rev-parse", "refs/heads/" + fixture.record.head_branch), head)
        fixture.assert_candidate_retained()
        return json.loads(git(fixture.origin, "show", f"{head}:{self.MANIFEST}"))

    def assert_declined(self, fixture, *, checked=False):
        from tests.test_mechanical_test_redelivery import git

        result = fixture.observe()
        self.assertEqual(result.get("decision_id"), "owner-card", result)
        self.assertFalse(fixture.remote.pushes)
        self.assertEqual(bool(fixture.cell_calls), checked)
        self.assertFalse(any(n.type == "Receipt" for n in fixture.subject.graph.nodes))
        self.assertEqual(git(fixture.origin, "rev-parse", "refs/heads/" + fixture.record.head_branch),
                         fixture.candidate)
        fixture.assert_candidate_retained()

    def test_same_lane_appends_keep_base_main_candidate_order_and_deduplicate(self):
        fixture = self.fixture(
            [self.LANES[0] + ["test_candidate", "test_common"], self.LANES[1]],
            [self.LANES[0] + ["test_main", "test_common"], self.LANES[1]])
        manifest = self.composed_manifest(fixture, fixture.observe())
        self.assertEqual(manifest["canonical_lanes"],
                         [self.LANES[0] + ["test_main", "test_common", "test_candidate"], self.LANES[1]])
        self.assertEqual(manifest["hermetic_modules"], ["test_shared", "test_consumer"])
        self.assertEqual(manifest["schema_version"], 1)
        for module in ("test_main", "test_common", "test_candidate"):
            from tests.test_mechanical_test_redelivery import git
            self.assertIn(f"def {module}", git(fixture.origin, "show",
                f"{fixture.remote.pushes[0]}:tests/{module}.py"))
        # The established bounded retry and durable retarget stay in force.
        self.assertEqual(fixture.observe().get("decision_id"), "owner-card")
        self.assertEqual(len(fixture.remote.pushes), 1)

    def test_different_lane_appends_preserve_each_branch(self):
        fixture = self.fixture(
            [self.LANES[0] + ["test_candidate"], self.LANES[1]],
            [self.LANES[0], self.LANES[1] + ["test_main"]])
        manifest = self.composed_manifest(fixture, fixture.observe())
        self.assertEqual(manifest["canonical_lanes"],
                         [self.LANES[0] + ["test_candidate"], self.LANES[1] + ["test_main"]])

    def test_inserted_additions_still_compose_after_base_modules(self):
        fixture = self.fixture(
            [["test_candidate", *self.LANES[0]], self.LANES[1]],
            [[self.LANES[0][0], "test_main", self.LANES[0][1]], self.LANES[1]])
        manifest = self.composed_manifest(fixture, fixture.observe())
        self.assertEqual(manifest["canonical_lanes"],
                         [self.LANES[0] + ["test_main", "test_candidate"], self.LANES[1]])

    def test_non_additive_or_non_lane_changes_never_publish(self):
        main = [self.LANES[0] + ["test_main"], self.LANES[1]]
        cases = {
            "removal": ([self.LANES[0][:1], self.LANES[1]], {}),
            "reorder": ([list(reversed(self.LANES[0])), self.LANES[1]], {}),
            "movement": ([self.LANES[0][:1], self.LANES[1] + ["test_consumer"]], {}),
            "new lane": ([*self.LANES, ["test_candidate"]], {}),
            "non-lane field": ([self.LANES[0] + ["test_candidate"], self.LANES[1]],
                               {"candidate_fields": {"schema_version": 2},
                                "main_fields": {"schema_version": 3}}),
            "non-lane JSON type change": ([self.LANES[0] + ["test_candidate"], self.LANES[1]],
                                          {"candidate_fields": {"schema_version": True}}),
            "one-sided non-lane edit": ([self.LANES[0] + ["test_candidate"], self.LANES[1]],
                                       {"candidate_fields": {"schema_version": 2}}),
        }
        for label, (candidate, kwargs) in cases.items():
            with self.subTest(label=label):
                self.assert_declined(self.fixture(candidate, main, **kwargs))
                # Either branch's destructive change must be refused.
                self.assert_declined(self.fixture(main, candidate, **kwargs))

    def test_conflict_in_any_other_file_never_publishes(self):
        for path in ("docs/example.md", "tests/test_shared.py", RATCHET_BASELINES_PATH):
            with self.subTest(path=path):
                fixture = self.fixture(
                    [self.LANES[0] + ["test_candidate"], self.LANES[1]],
                    [self.LANES[0] + ["test_main"], self.LANES[1]], extra_conflict=path)
                self.assert_declined(fixture)

    def test_invalid_compositions_fail_manifest_and_partition_checks(self):
        cases = [
            # Individually valid registries assign the same new module to different lanes.
            ([self.LANES[0] + ["test_new"], self.LANES[1]],
             [self.LANES[0], self.LANES[1] + ["test_new"]], {}),
            ([self.LANES[0] + ["test_missing"], self.LANES[1]],
             [self.LANES[0] + ["test_main"], self.LANES[1]], {"missing": ("test_missing",)}),
            ([self.LANES[0] + ["test_duplicate", "test_duplicate"], self.LANES[1]],
             [self.LANES[0] + ["test_main"], self.LANES[1]], {}),
            ([self.LANES[0] + ["bad_module"], self.LANES[1]],
             [self.LANES[0] + ["test_main"], self.LANES[1]], {}),
            ([self.LANES[0] + ["test_candidate"], self.LANES[1]],
             [self.LANES[0] + ["test_main"], self.LANES[1]],
             {"candidate_fields": {"canonical_lanes": "malformed"}}),
        ]
        for candidate, main, kwargs in cases:
            with self.subTest(candidate=candidate, kwargs=kwargs):
                self.assert_declined(self.fixture(candidate, main, **kwargs))

    def test_delivery_and_protected_checks_still_block_publication(self):
        for protected in (False, True):
            with self.subTest(protected=protected):
                fixture = self.fixture(
                    [self.LANES[0] + ["test_candidate"], self.LANES[1]],
                    [self.LANES[0] + ["test_main"], self.LANES[1]])
                if protected:
                    fixture.enterContext(patch("agentos.protected_acceptance.composition_verifier",
                        return_value={"protected_verifier": lambda scratch, head: {"passed": False}}))
                else:
                    fixture.cell_exit = 7
                self.assert_declined(fixture, checked=True)


class GhReadyRetryTest(unittest.TestCase):
    """The idempotent ready call repeats on a GitHub 5xx and on nothing else."""

    record = PullRequestRecord(number=86, url="https://github.com/o/r/pull/86", repository="o/r",
                               base_branch="main", head_branch="agentos/x", head_commit="d" * 40, is_draft=True)

    def ready(self, *answers):
        calls, pauses = [], []

        def gh(args):
            calls.append(args)
            answer = answers[len(calls) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        remote = type("Remote", (), {"_gh": staticmethod(gh)})()
        try:
            MissionService._gh_ready(remote, self.record, sleep=pauses.append)
        finally:
            self.calls, self.pauses = calls, pauses

    @staticmethod
    def failed(stderr, code="gh.command_failed"):
        return DeliveryError(code, {"argv": ["pr", "ready", "86"], "stderr": stderr})

    def test_a_502_then_success_marks_the_pull_request_ready(self):
        self.ready(self.failed("HTTP 502: 502 Bad Gateway (https://api.github.com/graphql)"), "")
        self.assertEqual(self.calls, [["pr", "ready", "86", "--repo", "o/r"]] * 2)
        self.assertEqual(self.pauses, [2.0])

    def test_a_lasting_5xx_raises_after_three_calls(self):
        with self.assertRaises(DeliveryError) as raised:
            self.ready(*[self.failed("HTTP 503: Service Unavailable")] * 3)
        self.assertEqual(raised.exception.code, "gh.command_failed")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.pauses, [2.0, 5.0])

    def test_a_client_error_raises_at_once(self):
        with self.assertRaises(DeliveryError):
            self.ready(self.failed("HTTP 404: Not Found"))
        self.assertEqual((len(self.calls), self.pauses), (1, []))

    def test_a_missing_gh_raises_at_once(self):
        with self.assertRaises(DeliveryError):
            self.ready(DeliveryError("gh.executable_missing"))
        self.assertEqual((len(self.calls), self.pauses), (1, []))
