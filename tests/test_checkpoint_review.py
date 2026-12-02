"""Mid-run judgment checkpoints: while a mission is RUNNING, the poll loop
judges the live (uncommitted) worktree diff against the approved Mission at
diff-budget thresholds — measured from REAL untruncated line counts, never
from the truncated prompt string. A checkpoint never cancels a run; an
off-track verdict only raises a Decision.

Stubbing style mirrors tests/test_service_loop.py: transports are stubbed;
git, the worktree, and the detached supervisor are all real. (Git needs a
writable /dev/null; these tests run where the canonical suite runs.)
"""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos.oracle.transport import OracleError, OracleTurn
from agentos.overseer import CheckpointOutcome, checkpoint_review
from agentos.policy import reset_store, set_value
from agentos.runner.adapter import PreparedRun
from agentos.runner.worktrees import LiveDiff
from agentos.service import ServiceError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import wait_until
from tests.support_scorer import FakeGradeScorer


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def _git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
             "HOME": str(cwd),
             **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                if os.environ.get("DEVELOPER_DIR") else {})},
    ).stdout.strip()


class StubOracle:
    """Scripted transport: pops one canned reply per turn, records prompts."""

    def __init__(self, engine_id, turns):
        self.engine_id = engine_id
        self.turns = list(turns)
        self.prompts = []

    def run_turn(self, *, prompt, workdir, thread_id=None, schema=None,
                 model=None, timeout_seconds=900, reasoning_effort=None,
                 stream_path=None):
        self.prompts.append(prompt)
        message = self.turns.pop(0)
        return OracleTurn(
            engine_id=self.engine_id, thread_id="thread-1",
            message=json.dumps(message), tokens=10, raw_stdout="",
        )


class FailingOracle:
    """A transport whose turn always errors — a transport-level failure."""

    def __init__(self, engine_id, error_code):
        self.engine_id = engine_id
        self.error_code = error_code
        self.prompts = []

    def run_turn(self, *, prompt, **kwargs):
        self.prompts.append(prompt)
        raise OracleError(self.error_code)


class MalformedOracle:
    """A transport that returns unparseable (non-JSON) output."""

    def __init__(self, engine_id):
        self.engine_id = engine_id
        self.prompts = []

    def run_turn(self, *, prompt, **kwargs):
        self.prompts.append(prompt)
        return OracleTurn(
            engine_id=self.engine_id, thread_id="t",
            message="this is not json {oops", tokens=1, raw_stdout="",
        )


class ExplodingScorer:
    """A configured scorer double whose every attempt raises -- a scorer
    exception, distinct from `ScorerUnavailable`'s no-configuration case
    (which `FakeGradeScorer` from tests/support_scorer.py never represents:
    a MissionService's default `review_scorer` already is one whenever no
    review_scorer.json exists at its state root, as in these tests)."""

    def __init__(self, error):
        self._error = error
        self.calls = 0

    def score(self, prompt):
        self.calls += 1
        raise self._error


class StubEngine:
    """A real subprocess coding agent: does real work in the worktree."""

    engine_id = "stub"

    def __init__(self, script):
        self.script = script

    def resolve_executable(self):
        return Path("/bin/sh")

    def build_argv(self, *, worktree, model=None, network=False, prompt_path=None):
        return ["/bin/sh", "-c", self.script]

    def environment(self):
        return {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}

    def prepare_run(self, context):
        environment = {**self.environment(), "PYTHONDONTWRITEBYTECODE": "1"}
        argv = self.build_argv(
            worktree=context.worktree,
            model=context.model,
            network=context.network,
            prompt_path=context.prompt_path,
        )
        return PreparedRun(tuple(argv), environment)

    def parse_stream(self, stdout_text):  # pragma: no cover - unused
        from agentos.runner.adapter import StreamSummary
        return StreamSummary()


def proposal(*, max_diff_lines=200, writable=("src",)):
    return {
        "kind": "proposal",
        "text": "I recommend the change; low risk.",
        "mission": {
            "goal": "write a file under src",
            "outcome": "src holds the expected content",
            "why": "test",
            "included_scope": ["create files under src"],
            "excluded_scope": ["anything else"],
            "writable_paths": list(writable),
            "verification_commands": [["/usr/bin/grep", "-rq", "x", "src"]],
            "network": False,
            "engine": "stub",
            "limits": {"timeout_seconds": 120, "max_files": 8,
                       "max_diff_lines": max_diff_lines},
            "delivery": {"title": "write file"},
            "success_criteria": ["src has content"],
            "risks": [],
        },
    }


# Scripts create UNTRACKED files (executors never commit mid-run) then idle so
# the run stays RUNNING while the harness polls.
def _write_lines_script(path, count, width=4):
    return (
        f"mkdir -p src && awk 'BEGIN{{s=\"\";for(i=0;i<{width};i++)s=s\"x\";"
        f"for(j=0;j<{count};j++)print s}}' > {path} && sleep 30"
    )


SMALL_SCRIPT = _write_lines_script("src/small.txt", 10)          # delta 10
MID_SCRIPT = _write_lines_script("src/mid.txt", 120)             # delta 120
BIG_SCRIPT = _write_lines_script("src/big.txt", 160)             # delta 160
# One large untracked file whose REAL line count (120) exceeds 40% of 200 (=80)
# even though each line is 300 chars, so its truncated prompt text (bounded to
# 20_000 bytes ≈ 66 lines) would fall UNDER the threshold. The named regression.
REGRESSION_SCRIPT = _write_lines_script("src/big.txt", 120, width=300)
# Never crosses the 40% floor of the default 200-line budget (delta 10), so
# ordinary checkpoint review never fires and the only cancel_run-style
# Decision either wedged-idle test can raise is its own.
WEDGED_SCRIPT = SMALL_SCRIPT
# Genuinely growing stdout for ~2s, then goes quiet -- proves a wedged-idle
# check driven by real (not mocked) output activity never fires while the
# provider is actually producing bytes.
STREAMING_SCRIPT = (
    "mkdir -p src && for i in $(seq 1 40); do echo line$i; sleep 0.05; done "
    "&& sleep 30"
)

ON_TRACK = {"on_track": True, "concerns": [], "notes": "heading the right way"}
OFF_TRACK = {"on_track": False,
             "concerns": ["src/mid.txt: adds a feature the mission excluded"],
             "notes": "off mission"}
INCOMPLETE = {"on_track": False, "concerns": [], "notes": "still looking"}


class CheckpointReviewTest(NativeGraphCase):
    def setUp(self):
        from agentos.engine_health import record_planning_schema_event

        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("hi\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        # NativeGraphCase.make_service binds every service to root/state.
        self.state_root = self.root / "state"
        self.state_root.mkdir(parents=True, exist_ok=True)
        # The native planner requires a passing planning-schema check and a
        # checkout bound to this project on the service's host.
        record_planning_schema_event(self.graph, "stub", passed=True)
        self._checkout_bound = False
        # M2: mid-run checkpoint Decisions are policy-gated OFF by default.
        # These tests exercise the ON path; bind a hermetic state root.
        self._prev_state = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = str(self.state_root)
        reset_store()
        set_value("checkpoint.mid_run_reviews", True, "test-checkpoint",
                  graph=self.graph)
        self._running = []  # (service, run_id) to cancel on teardown

    def tearDown(self):
        for service, run_id in self._running:
            handle = service.registry.get(run_id)
            if handle is not None:
                try:
                    handle.cancel(timeout_seconds=5)
                except Exception:
                    try:
                        handle.kill_supervisor()
                    except Exception:
                        pass
        reset_store()
        if self._prev_state is None:
            os.environ.pop("AGENTOS_STATE_ROOT", None)
        else:
            os.environ["AGENTOS_STATE_ROOT"] = self._prev_state

    # -- harness ----------------------------------------------------------
    def _start(self, script, reviewers, *, max_diff_lines=200):
        transports = {"stub": StubOracle("stub", [proposal(
            max_diff_lines=max_diff_lines)])}
        transports.update(reviewers)
        service = self.make_service(
            oracle_transports=transports, engines={"stub": StubEngine(script)},
        )
        if not self._checkout_bound:
            self.identities.bind_checkout(
                self.scope.workspace, service.registry.host,
                self.repo.as_posix(), self.project)
            self._checkout_bound = True
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        started = service.start_run(mission_id=mission_id)
        self.assertEqual(started['state'], 'RUNNING', started.get('blocked_reason'))
        run_id = service._mission_row(mission_id)["run_id"]
        self._running.append((service, run_id))
        return service, mission_id, run_id

    def _checkpoint_reviews(self, service, run_id):
        return [
            node.payload for _, node in service.graph.neighbors(
                run_id, edge_type="reviewed_by", direction="out")
            if node.type == "Review" and node.payload.get("checkpoint")
        ]

    def _trajectory_scores(self, service, run_id):
        return [
            node.payload for _, node in service.graph.neighbors(
                run_id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and node.payload.get("schema")
            == "agentos-checkpoint-trajectory-score.v1"
        ]

    def _event_kinds(self, service, run_id):
        return [
            node.payload.get("kind") for _, node in service.graph.neighbors(
                run_id, direction="out")
            if node.type == "Event"
        ]

    def _cancel_decisions(self, service):
        return [d for d in service.open_decisions()
                if "cancel_run" in (d.get("options") or [])]

    def _open_wedged_decisions_for_run(self, service, mission_id, run_id):
        decisions = []
        for _, node in service.graph.neighbors(
            mission_id, edge_type="decides", direction="in",
        ):
            if (node.type != "Decision"
                    or node.payload.get("kind") != "wedged_idle"
                    or node.payload.get("run_id") != run_id):
                continue
            if not service.graph.neighbors(
                node.id, edge_type="answers", direction="in",
            ):
                decisions.append(node)
        return decisions

    def _worktree(self, service, run_id):
        run = service.graph.require(run_id)
        return Path(run.payload["allocation"]["worktree_path"])

    def _poll_until(self, service, mission_id, predicate, *, describe=None):
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            last["hit"] = predicate()
            return last["hit"] or None

        return wait_until(
            reached,
            describe=describe or (lambda: (
                "named checkpoint condition never became true; last="
                f"{last.get('view')}")),
            evidence=lambda: last.get("view"))

    def _poll_until_worktree_file(self, service, mission_id, run_id, relative):
        path = self._worktree(service, run_id) / relative

        def reached():
            service.poll(mission_id=mission_id)
            return path if path.exists() else None

        return wait_until(
            reached,
            describe=lambda: (
                f"worktree file {relative} never appeared at {path}"),
            evidence=lambda: {
                "mission_id": mission_id, "run_id": run_id,
                "state": service.show(mission_id)["state"],
                "path": str(path), "exists": path.exists(),
            })

    def _poll_cycles(self, service, mission_id, cycles=20):
        """Known poll-cycle progress boundary, not a wall-clock verdict."""
        for _ in range(cycles):
            service.poll(mission_id=mission_id)

    # -- the named regression --------------------------------------------
    def test_untracked_real_line_count_beats_truncated_prompt(self):
        """A single large untracked file whose REAL line count exceeds 40% of
        max_diff_lines fires a checkpoint, even though its truncated prompt
        representation is well under the threshold. This is the defect that
        sank the prior run: measuring the threshold off truncated text."""
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            REGRESSION_SCRIPT, {"reviewer": reviewer})
        fired = self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id)))
        self.assertTrue(fired, "checkpoint never fired on real line count")
        reviews = self._checkpoint_reviews(service, run_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["checkpoint_threshold"], 40)
        # The real measured delta is the full 120 lines, not the truncated text.
        self.assertGreaterEqual(reviews[0]["stats"]["line_delta"], 120)
        # And the prompt the model saw WAS truncated (payload bound applied).
        prompt = reviewer.prompts[0]
        self.assertIn("untracked file truncated", prompt)

    def test_untracked_content_visible_in_diff_text(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))))
        self.assertIn("--- untracked: src/mid.txt ---", reviewer.prompts[0])
        # It states plainly that the work is in progress / incomplete.
        self.assertIn("IN-PROGRESS", reviewer.prompts[0])

    # -- floor ------------------------------------------------------------
    def test_no_model_call_below_floor(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            SMALL_SCRIPT, {"reviewer": reviewer})
        self._poll_until_worktree_file(
            service, mission_id, run_id, "src/small.txt")
        self._poll_cycles(service, mission_id)
        self.assertEqual(reviewer.prompts, [])
        self.assertEqual(self._checkpoint_reviews(service, run_id), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")

    def test_no_max_diff_lines_no_calls(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            BIG_SCRIPT, {"reviewer": reviewer}, max_diff_lines=0)
        self._poll_until_worktree_file(
            service, mission_id, run_id, "src/big.txt")
        self._poll_cycles(service, mission_id)
        self.assertEqual(reviewer.prompts, [])
        self.assertEqual(self._checkpoint_reviews(service, run_id), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")

    # -- firing + recording ----------------------------------------------
    def test_checkpoint_fires_at_40_and_records_linked_review(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))))
        reviews = self._checkpoint_reviews(service, run_id)
        self.assertEqual(len(reviews), 1)
        payload = reviews[0]
        self.assertEqual(payload["checkpoint_threshold"], 40)
        self.assertTrue(payload["checkpoint"])
        self.assertTrue(payload["on_track"])
        self.assertEqual(payload["reviewer_engine"], "reviewer")
        # reviewer role preset snapshot is stamped on the record
        self.assertTrue(payload["reviewer_preset_digest"])
        self.assertTrue(payload["reviewer_preset_id"])
        self.assertIn("overseer.checkpoint_reviewed",
                      self._event_kinds(service, run_id))
        self.assertEqual(len(reviewer.prompts), 1)

    def test_on_track_raises_no_decision_but_records_review(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))))
        view = service.show(mission_id)
        self.assertEqual(view["state"], "RUNNING")
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertNotIn("checkpoint", (view["blocked_reason"] or ""))
        self.assertEqual(len(self._checkpoint_reviews(service, run_id)), 1)

    # -- off-track --------------------------------------------------------
    def test_off_track_raises_single_decision_run_stays_running(self):
        reviewer = StubOracle("reviewer", [OFF_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))))
        decisions = self._cancel_decisions(service)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(set(decisions[0]["options"]), {"cancel_run", "let_finish"})
        view = service.show(mission_id)
        self.assertEqual(view["state"], "RUNNING")
        self.assertIn("checkpoint off-track", view["blocked_reason"])
        self.assertIn("excluded", view["blocked_reason"])
        # the executor process is still alive — judgment never kills a run
        handle = service.registry.get(run_id)
        self.assertIsNotNone(handle)
        self.assertIsNone(handle.outcome())
        self.assertTrue(handle.supervisor_alive())
        # a single extra poll at the same size raises no second decision
        service.poll(mission_id=mission_id)
        self.assertEqual(len(self._cancel_decisions(service)), 1)

    def test_existing_open_decision_suppresses_only_the_duplicate(self):
        """An already-open cancel_run-style Decision stops a SECOND Decision
        from being raised — but the off-track blocked text must still name this
        checkpoint's concerns."""
        reviewer = StubOracle("reviewer", [OFF_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        prior = service.graph.put_node(
            "Decision",
            {"title": "pre-existing", "why_now": "unrelated drift",
             "options": ["cancel_run", "let_finish"]},
            {"creator": "overseer", "mission": mission_id},
        )
        service.graph.put_edge(prior.id, mission_id, "decides")
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))))
        # no second Decision — the open one absorbs the duplicate
        decisions = self._cancel_decisions(service)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["title"], "pre-existing")
        # but the Review, the event, and the blocked text all still happen
        self.assertEqual(len(self._checkpoint_reviews(service, run_id)), 1)
        self.assertIn("overseer.checkpoint_reviewed",
                      self._event_kinds(service, run_id))
        view = service.show(mission_id)
        self.assertEqual(view["state"], "RUNNING")
        self.assertIn("checkpoint off-track", view["blocked_reason"])
        self.assertIn("excluded", view["blocked_reason"])

    # -- reviewer failures are ignored -----------------------------------
    def test_transport_error_leaves_run_running_no_decision(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: "overseer.checkpoint_incomplete"
            in self._event_kinds(service, run_id)))
        self.assertEqual(self._checkpoint_reviews(service, run_id), [])
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")

    def test_malformed_json_leaves_run_running_no_decision(self):
        reviewer = MalformedOracle("reviewer")
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: "overseer.checkpoint_incomplete"
            in self._event_kinds(service, run_id)))
        self.assertEqual(self._checkpoint_reviews(service, run_id), [])
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")

    def test_not_on_track_empty_concerns_is_incomplete(self):
        reviewer = StubOracle("reviewer", [INCOMPLETE])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: "overseer.checkpoint_incomplete"
            in self._event_kinds(service, run_id)))
        # off-track with no concerns is an unfinished review, not a verdict
        self.assertEqual(self._checkpoint_reviews(service, run_id), [])
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")

    # -- cap + idempotence ------------------------------------------------
    def test_two_checkpoint_cap_holds_across_polls(self):
        reviewer = StubOracle("reviewer", [ON_TRACK, ON_TRACK])
        service, mission_id, run_id = self._start(
            BIG_SCRIPT, {"reviewer": reviewer})  # delta 160 crosses 40% and 75%
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: len(self._checkpoint_reviews(service, run_id)) >= 2))
        thresholds = sorted(r["checkpoint_threshold"]
                            for r in self._checkpoint_reviews(service, run_id))
        self.assertEqual(thresholds, [40, 75])
        # keep polling: no third review, no third model call
        self._poll_cycles(service, mission_id)
        self.assertEqual(len(self._checkpoint_reviews(service, run_id)), 2)
        self.assertEqual(len(reviewer.prompts), 2)

    def test_idempotent_across_polls_at_same_threshold(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})  # delta 120: only 40% crosses
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))))
        self._poll_cycles(service, mission_id)
        self.assertEqual(len(self._checkpoint_reviews(service, run_id)), 1)
        self.assertEqual(len(reviewer.prompts), 1)

    # -- observe-only trajectory prefix scoring ---------------------------
    # A separate, additive GradeScorer channel alongside the model-authored
    # on/off-track Review above: reuses the Best-of-N context-first prompt
    # pattern, makes at most one aggregate scorer call per reached
    # checkpoint, and never influences run control, Decisions,
    # notifications, or the checkpoint Review recorded alongside it.

    def test_trajectory_score_recorded_when_scorer_available(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})  # delta 120: only 40% crosses
        scorer = FakeGradeScorer()
        service.review_scorer = scorer
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._trajectory_scores(service, run_id))))
        scores = self._trajectory_scores(service, run_id)
        self.assertEqual(len(scores), 1)
        score = scores[0]
        self.assertEqual(score["checkpoint_threshold"], 40)
        self.assertEqual(score["mission_id"], mission_id)
        self.assertEqual(score["run_id"], run_id)
        self.assertEqual(score["expected_score"], 1.0)
        self.assertEqual(score["scorer_identity"]["model"], scorer.model)
        self.assertTrue(score["prompt_digest"])
        self.assertTrue(score["observed_prefix_digest"])
        self.assertGreaterEqual(score["observed_prefix_lines"], 120)
        self.assertIn("line_delta", score["stats"])
        self.assertEqual(scorer.calls, 1)
        prompt = scorer.prompts[0]
        self.assertIn("write a file under src", prompt)  # mission context
        self.assertIn("src has content", prompt)  # every success criterion
        self.assertIn("--- untracked: src/mid.txt ---", prompt)  # executor output
        self.assertLess(
            prompt.index("Executor output observed so far"),
            prompt.index("Grade how well it is tracking"))  # grading request at the tail

    def test_trajectory_score_unavailable_when_no_scorer_configured(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        # No review_scorer.json exists under this hermetic state root, so
        # service.review_scorer is already ScorerUnavailable, unpatched.
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: "overseer.checkpoint_trajectory_unavailable"
            in self._event_kinds(service, run_id)))
        self.assertEqual(self._trajectory_scores(service, run_id), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")
        before = self._event_kinds(service, run_id).count(
            "overseer.checkpoint_trajectory_unavailable")
        self._poll_cycles(service, mission_id)
        after = self._event_kinds(service, run_id).count(
            "overseer.checkpoint_trajectory_unavailable")
        self.assertEqual(before, after)

    def test_trajectory_score_scorer_exception_records_no_evidence(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        scorer = ExplodingScorer(RuntimeError("boom"))
        service.review_scorer = scorer
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: "overseer.checkpoint_trajectory_unavailable"
            in self._event_kinds(service, run_id)))
        self.assertEqual(self._trajectory_scores(service, run_id), [])
        self.assertEqual(scorer.calls, 1)
        self._poll_cycles(service, mission_id)
        self.assertEqual(scorer.calls, 1)  # the threshold is never retried

    def test_trajectory_score_two_thresholds_each_score_once(self):
        reviewer = StubOracle("reviewer", [ON_TRACK, ON_TRACK])
        service, mission_id, run_id = self._start(
            BIG_SCRIPT, {"reviewer": reviewer})  # delta 160 crosses 40% and 75%
        scorer = FakeGradeScorer()
        service.review_scorer = scorer
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: len(self._trajectory_scores(service, run_id)) >= 2))
        thresholds = sorted(s["checkpoint_threshold"]
                            for s in self._trajectory_scores(service, run_id))
        self.assertEqual(thresholds, [40, 75])
        self._poll_cycles(service, mission_id)
        self.assertEqual(len(self._trajectory_scores(service, run_id)), 2)
        self.assertEqual(scorer.calls, 2)

    def test_trajectory_score_idempotent_across_polls_and_reconstruction(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})  # delta 120: only 40% crosses
        scorer = FakeGradeScorer()
        service.review_scorer = scorer
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._trajectory_scores(service, run_id))))
        self._poll_cycles(service, mission_id)
        self.assertEqual(len(self._trajectory_scores(service, run_id)), 1)
        self.assertEqual(scorer.calls, 1)
        # A freshly constructed service sharing the SAME durable graph reads
        # the same idempotence fact from graph evidence, not the first
        # service's in-memory state.
        second = self.make_service(
            oracle_transports={"stub": StubOracle("stub", []),
                               "reviewer": StubOracle("reviewer", [])},
            engines={"stub": StubEngine(MID_SCRIPT)},
        )
        second_scorer = FakeGradeScorer()
        second.review_scorer = second_scorer
        run = self.graph.require(run_id)
        payload = dict(self.graph.require(mission_id).payload)
        second._checkpoint_trajectory_score(
            mission_id, run, payload, 40, LiveDiff(
                line_delta=999, diff_text="reconstruction-check",
                files=[], lines_added=0, lines_removed=0, untracked_lines=0))
        self.assertEqual(second_scorer.calls, 0)
        self.assertEqual(len(self._trajectory_scores(second, run_id)), 1)

    def test_trajectory_score_has_no_control_effect(self):
        reviewer = StubOracle("reviewer", [OFF_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        scorer = FakeGradeScorer()
        service.review_scorer = scorer
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: bool(self._checkpoint_reviews(service, run_id))
            and bool(self._trajectory_scores(service, run_id))))
        # the trajectory score succeeded ...
        self.assertEqual(len(self._trajectory_scores(service, run_id)), 1)
        # ... but every existing off-track effect is exactly as it is
        # without any scorer configured at all (see the plain off-track
        # test above): one Decision, the same blocked text, RUNNING state,
        # the same checkpoint Review outcome, and a live executor.
        decisions = self._cancel_decisions(service)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(set(decisions[0]["options"]), {"cancel_run", "let_finish"})
        view = service.show(mission_id)
        self.assertEqual(view["state"], "RUNNING")
        self.assertIn("checkpoint off-track", view["blocked_reason"])
        self.assertIn("excluded", view["blocked_reason"])
        reviews = self._checkpoint_reviews(service, run_id)
        self.assertEqual(len(reviews), 1)
        self.assertFalse(reviews[0]["on_track"])
        handle = service.registry.get(run_id)
        self.assertIsNotNone(handle)
        self.assertIsNone(handle.outcome())
        self.assertTrue(handle.supervisor_alive())

    def test_policy_off_records_event_without_decision_or_review(self):
        """checkpoint.mid_run_reviews=False: audit Event only, no Decision."""
        set_value("checkpoint.mid_run_reviews", False, "test-checkpoint",
                  graph=self.graph)
        reviewer = StubOracle("reviewer", [OFF_TRACK])
        service, mission_id, run_id = self._start(
            MID_SCRIPT, {"reviewer": reviewer})
        self.assertTrue(self._poll_until(
            service, mission_id,
            lambda: "overseer.checkpoint_observed"
            in self._event_kinds(service, run_id)))
        self.assertEqual(self._checkpoint_reviews(service, run_id), [])
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertEqual(reviewer.prompts, [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")
        # Idempotent: further polls do not re-emit the same threshold Event.
        before = self._event_kinds(service, run_id).count(
            "overseer.checkpoint_observed")
        self._poll_cycles(service, mission_id)
        after = self._event_kinds(service, run_id).count(
            "overseer.checkpoint_observed")
        self.assertEqual(before, after)

    # -- wedged-idle detection --------------------------------------------
    # The executor's process-group CPU time can only be read via the real
    # `ps` binary, which some contained/sandboxed hosts (including this
    # mission's own verification host) refuse to exec at all -- that read
    # fails closed to "no sample this poll" rather than crash, so these
    # tests patch the CPU reader at the seam `service.py` calls it through
    # to get deterministic, fast, ps-independent coverage of the
    # detection wiring itself.

    def test_wedged_idle_raises_single_decision_naming_evidence(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")  # must never fire
        service, mission_id, run_id = self._start(
            WEDGED_SCRIPT, {"reviewer": reviewer})
        handle = service.registry.get(run_id)
        self.assertIsNotNone(handle)
        with patch("agentos.detectors.idle_window_seconds", return_value=0.0), \
             patch("agentos.service.executor_cpu_sample",
                   return_value=(handle.supervisor_pid, 1.5)):
            fired = self._poll_until(
                service, mission_id, lambda: bool(self._cancel_decisions(service)))
            self.assertTrue(fired, "wedged-idle decision never raised")
            decisions = self._cancel_decisions(service)
            self.assertEqual(len(decisions), 1)
            decision = decisions[0]
            self.assertEqual(set(decision["options"]), {"cancel_run", "let_finish"})
            self.assertIn(run_id, decision["why_now"])
            self.assertIn(mission_id, decision["why_now"])
            self.assertIn("stdout", decision["why_now"])
            self.assertIn("0 bytes", decision["why_now"])
            view = service.show(mission_id)
            self.assertEqual(view["state"], "RUNNING")
            self.assertIn("wedged-idle", view["blocked_reason"])
            # judgment only -- the run itself is never touched
            self.assertIsNone(handle.outcome())
            self.assertTrue(handle.supervisor_alive())
            # further polls raise no second decision for this run
            self._poll_cycles(service, mission_id)
            self.assertEqual(len(self._cancel_decisions(service)), 1)
        self.assertEqual(reviewer.prompts, [])

    def test_wedged_idle_cpu_advancing_never_triggers(self):
        """Output genuinely flat (never echoes), CPU mocked as steadily
        advancing: not exactly (0, 0), so never wedged -- a model that is
        still thinking (CPU busy, no output yet) must never be flagged."""
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            WEDGED_SCRIPT, {"reviewer": reviewer})
        handle = service.registry.get(run_id)
        self.assertIsNotNone(handle)
        counter = {"cpu": 0.0}

        def advancing_cpu(_pid):
            counter["cpu"] += 0.2
            return (handle.supervisor_pid, counter["cpu"])

        with patch("agentos.detectors.idle_window_seconds", return_value=0.0), \
             patch("agentos.service.executor_cpu_sample", side_effect=advancing_cpu):
            self._poll_cycles(service, mission_id)
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")

    def test_wedged_idle_output_advancing_never_triggers(self):
        """CPU mocked as exactly flat, output genuinely growing (real echoes
        from the provider process): not exactly (0, 0), so never wedged --
        a streaming response must never be flagged mid-stream.

        The sample interval is widened to comfortably exceed the script's
        0.05s echo cadence (rather than 0, as the other wedged-idle tests
        use): sampling faster than real progress is produced would let two
        samples land inside the same echo gap and read as a false (0, 0)
        window -- exactly the failure mode WEDGED_IDLE_SAMPLE_INTERVAL_SECONDS
        exists to prevent, so this is the one test that must exercise it.
        """
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            STREAMING_SCRIPT, {"reviewer": reviewer}, max_diff_lines=0)
        handle = service.registry.get(run_id)
        self.assertIsNotNone(handle)
        with patch("agentos.detectors.idle_window_seconds", return_value=0.15), \
             patch("agentos.service.executor_cpu_sample",
                   return_value=(handle.supervisor_pid, 1.5)):
            # Provider output marker, not a wall-clock window: wait until
            # the streaming script has emitted a known line. The 0.15s
            # sample interval remains the duration-policy under test —
            # it must exceed the script's 0.05s echo cadence.
            def streamed():
                service.poll(mission_id=mission_id)
                try:
                    text = handle.paths.stdout.read_text()
                except OSError:
                    text = ""
                return "line5" in text or None

            wait_until(
                streamed,
                describe=lambda: (
                    "provider never reached the line5 stdout marker"),
                evidence=lambda: {
                    "run_id": run_id,
                    "stdout_path": str(handle.paths.stdout),
                    "stdout_exists": handle.paths.stdout.exists(),
                })
        self.assertEqual(self._cancel_decisions(service), [])
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")
        self.assertGreater(handle.paths.stdout.stat().st_size, 0)

    def test_wedged_idle_cancel_run_returns_to_approved_then_readmits(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            WEDGED_SCRIPT, {"reviewer": reviewer})
        handle = service.registry.get(run_id)
        approval_decision_id = service._mission_row(mission_id)["decision_id"]
        with patch("agentos.detectors.idle_window_seconds", return_value=0.0), \
             patch("agentos.service.executor_cpu_sample",
                   return_value=(handle.supervisor_pid, 1.5)):
            self.assertTrue(self._poll_until(
                service, mission_id, lambda: bool(self._cancel_decisions(service))))
        decision = self._cancel_decisions(service)[0]
        view = service.answer_decision(
            decision_id=decision["decision_id"], choice="cancel_run",
            approver="tester")
        outcome = handle.wait(timeout_seconds=5)
        self.assertEqual(outcome["status"], "cancelled")
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(view["state"], "APPROVED")
        self.assertIsNone(view["blocked_reason"])
        self.assertEqual(view["decision_id"], approval_decision_id)
        self.assertEqual(view["run_id"], run_id)

        events = [
            node for _, node in service.graph.neighbors(
                run_id, edge_type="produced", direction="out")
            if node.type == "Event"
        ]
        self.assertIn("run.cancelled", [node.payload.get("kind") for node in events])
        transitions = [
            node for _, node in service.graph.neighbors(
                mission_id, edge_type="produced", direction="out")
            if (node.type == "Event"
                and node.payload.get("kind") == "workflow.transition"
                and node.payload.get("trigger") == "retry_run")
        ]
        self.assertEqual(len(transitions), 1)
        transition = transitions[0].payload
        self.assertEqual(transition["actor"], "tester")
        self.assertEqual(transition["prior_state"], "RUNNING")
        self.assertEqual(transition["state"], "APPROVED")
        self.assertEqual(transition["detail"], {
            "decision_id": decision["decision_id"],
            "choice": "cancel_run",
            "cancelled_run_id": run_id,
        })
        # The cancelled run's launch reservation resolved to that run and
        # its capacity claim was released.
        with service.graph.transaction() as tx:
            claim = tx.conn.execute(
                "SELECT r.status,c.status AS claim_status FROM launch_reservations r"
                " JOIN capacity_claims c ON c.workspace_id=r.workspace_id"
                " AND c.reservation_id=r.reservation_id"
                " WHERE r.workspace_id=%s AND r.project_id=%s"
                " AND r.mission_id=%s AND r.run_id=%s",
                (tx.scope.workspace, tx.project, mission_id, run_id),
            ).fetchone()
        self.assertIsNotNone(claim)
        self.assertEqual(claim["status"], "resolved")
        self.assertEqual(claim["claim_status"], "released")

        started = service.dispatch_queued()
        self.assertIn(mission_id, started)
        fresh_run_id = service._mission_row(mission_id)["run_id"]
        self.assertNotEqual(fresh_run_id, run_id)
        fresh_handle = service.registry.get(fresh_run_id)
        self.assertIsNotNone(fresh_handle)
        self._running.append((service, fresh_run_id))
        with patch("agentos.detectors.idle_window_seconds", return_value=0.0), \
             patch("agentos.service.executor_cpu_sample",
                   return_value=(fresh_handle.supervisor_pid, 2.5)):
            self.assertTrue(self._poll_until(
                service, mission_id,
                lambda: bool(self._open_wedged_decisions_for_run(
                    service, mission_id, fresh_run_id))))

    def test_stale_wedged_idle_decision_cannot_cancel_current_run(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            WEDGED_SCRIPT, {"reviewer": reviewer})
        handle = service.registry.get(run_id)
        stale = service.graph.put_node(
            "Decision", {
                "kind": "wedged_idle", "run_id": "an-older-run",
                "options": ["cancel_run", "let_finish"],
            }, {"creator": "overseer", "mission": mission_id},
        )
        service.graph.put_edge(stale.id, mission_id, "decides")

        with self.assertRaisesRegex(ServiceError, "wedged_idle.run_changed"):
            service.answer_decision(
                decision_id=stale.id, choice="cancel_run", approver="tester")
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")
        self.assertTrue(handle.supervisor_alive())
        self.assertIsNone(handle.outcome())
        self.assertEqual(service.graph.neighbors(
            stale.id, edge_type="answers", direction="in"), [])

        answered = service.graph.put_node(
            "Decision", {
                "kind": "wedged_idle", "run_id": run_id,
                "options": ["cancel_run", "let_finish"],
            }, {"creator": "overseer", "mission": mission_id},
        )
        service.graph.put_edge(answered.id, mission_id, "decides")
        prior = service.graph.put_node(
            "Answer", {"choice": "let_finish", "approver": "tester"},
            {"creator": "tester"},
        )
        service.graph.put_edge(prior.id, answered.id, "answers")
        with self.assertRaisesRegex(ServiceError, "decision.already_answered"):
            service.answer_decision(
                decision_id=answered.id, choice="cancel_run", approver="tester")
        self.assertEqual(service.show(mission_id)["state"], "RUNNING")
        self.assertTrue(handle.supervisor_alive())

    def test_mission_cancel_still_cancels_mission_and_supervisor(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            WEDGED_SCRIPT, {"reviewer": reviewer})
        handle = service.registry.get(run_id)

        view = service.cancel(mission_id)

        outcome = handle.wait(timeout_seconds=5)
        self.assertEqual(outcome["status"], "cancelled")
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(view["state"], "CANCELLED")

    def test_wedged_idle_let_finish_clears_blocked_and_keeps_running(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")
        service, mission_id, run_id = self._start(
            WEDGED_SCRIPT, {"reviewer": reviewer})
        handle = service.registry.get(run_id)
        with patch("agentos.detectors.idle_window_seconds", return_value=0.0), \
             patch("agentos.service.executor_cpu_sample",
                   return_value=(handle.supervisor_pid, 1.5)):
            self.assertTrue(self._poll_until(
                service, mission_id, lambda: bool(self._cancel_decisions(service))))
        decision = self._cancel_decisions(service)[0]
        service.answer_decision(
            decision_id=decision["decision_id"], choice="let_finish",
            approver="tester")
        view = service.show(mission_id)
        self.assertEqual(view["state"], "RUNNING")
        self.assertIsNone(view["blocked_reason"])
        self.assertTrue(handle.supervisor_alive())
        self.assertIsNone(handle.outcome())


class CheckpointVerdictOutcomeTests(unittest.TestCase):
    """CheckpointVerdict's explicit ``outcome`` tag (PR642 WP 4.1 / R16a),
    exercised directly against ``checkpoint_review`` -- the parsed on/off-
    track verdict path is tagged ``completed``; the no-transports and
    all-reviewers-failed no-op paths are both tagged ``unavailable``."""

    def _call(self, review_transports):
        return checkpoint_review(
            mission=proposal()["mission"], worktree_path=".",
            live_diff="diff", live_stats={},
            review_transports=review_transports,
        )

    def test_on_track_verdict_is_tagged_completed(self):
        reviewer = StubOracle("reviewer", [ON_TRACK])
        verdict = self._call([reviewer])
        self.assertEqual(verdict.outcome, CheckpointOutcome.COMPLETED)
        self.assertTrue(verdict.on_track)
        self.assertEqual(verdict.reviewer_engine, "reviewer")

    def test_off_track_verdict_is_tagged_completed(self):
        reviewer = StubOracle("reviewer", [OFF_TRACK])
        verdict = self._call([reviewer])
        self.assertEqual(verdict.outcome, CheckpointOutcome.COMPLETED)
        self.assertFalse(verdict.on_track)
        self.assertEqual(verdict.reviewer_engine, "reviewer")

    def test_no_transports_configured_is_tagged_unavailable(self):
        verdict = self._call([])
        self.assertEqual(verdict.outcome, CheckpointOutcome.UNAVAILABLE)
        self.assertIsNone(verdict.reviewer_engine)

    def test_all_reviewers_failed_is_tagged_unavailable(self):
        reviewer = FailingOracle("reviewer", "oracle.boom")
        verdict = self._call([reviewer])
        self.assertEqual(verdict.outcome, CheckpointOutcome.UNAVAILABLE)
        self.assertIsNone(verdict.reviewer_engine)


if __name__ == "__main__":
    unittest.main()
