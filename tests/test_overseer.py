"""GateVerdict/CheckpointVerdict's explicit ``outcome`` tag (PR642 WP 4.1 /
R16a): both dataclasses reject at construction time any field combination
inconsistent with their declared tag. This proves the constructor invariant
for every tag, and exhaustively maps every reachable return site in
``gate()`` and ``checkpoint_review()`` to the tag it must produce.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agentos.manifest import generate_manifest
from agentos.oracle.transport import OracleError
from agentos.overseer import (
    CheckpointOutcome, CheckpointVerdict, GateOutcome, GateVerdict,
    MAX_REVIEW_AUDIT_ITEMS, VerdictInvariantError, _format_choices_audit,
    checkpoint_review, gate,
)


class _StubTransport:
    """A reviewer transport that returns one scripted JSON reply."""

    def __init__(self, engine_id, payload):
        self.engine_id = engine_id
        self.payload = payload

    def run_turn(self, **kwargs):
        return SimpleNamespace(message=json.dumps(self.payload))


class _FailingTransport:
    """A reviewer transport whose turn always errors."""

    def __init__(self, engine_id="reviewer", error=None):
        self.engine_id = engine_id
        self._error = error or RuntimeError("transport failure")

    def run_turn(self, **kwargs):
        raise self._error


class _PromptCapturingTransport:
    """An approving reviewer that records the exact packet it was handed."""

    def __init__(self, engine_id="reviewer"):
        self.engine_id = engine_id
        self.prompts = []

    def run_turn(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        return SimpleNamespace(message=json.dumps(
            {"approve": True, "blockers": [], "notes": "ok",
             "reviewed_criteria": []}))


def _real_diff_repo():
    """A minimal real git repo with one committed, non-binary change."""
    tmp = tempfile.TemporaryDirectory()
    repo = Path(tmp.name)

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True,
            text=True,
        )

    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@t")
    (repo / "a.txt").write_text("x")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").stdout.strip()
    (repo / "a.txt").write_text("y")
    git("add", "-A")
    git("commit", "-qm", "head")
    head = git("rev-parse", "HEAD").stdout.strip()
    return tmp, repo, base, head


# ---------------------------------------------------------------------------
# Constructor invariants: GateVerdict
# ---------------------------------------------------------------------------

class GateVerdictConstructorTests(unittest.TestCase):
    def test_approved_positive_path(self):
        verdict = GateVerdict.approved(
            notes="ok", reviewer_engine="claude", fallback_from=[])
        self.assertEqual(verdict.outcome, GateOutcome.APPROVED)
        self.assertTrue(verdict.approve)
        self.assertEqual(verdict.blockers, [])

    def test_approved_rejects_inspection_failure(self):
        """Named invalid state: approved-with-inspection-failure."""
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=True, blockers=[], notes="ok", drift_reasons=[],
                reviewer_engine="claude", fallback_from=[],
                inspection_failure={"code": "x"},
                outcome=GateOutcome.APPROVED,
            )

    def test_approved_rejects_blockers(self):
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=True, blockers=["oops"], notes="ok", drift_reasons=[],
                reviewer_engine="claude", fallback_from=[],
                outcome=GateOutcome.APPROVED,
            )

    def test_approved_rejects_missing_reviewer_engine(self):
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=True, blockers=[], notes="ok", drift_reasons=[],
                reviewer_engine=None, fallback_from=[],
                outcome=GateOutcome.APPROVED,
            )

    def test_reviewer_blocked_positive_path(self):
        verdict = GateVerdict.reviewer_blocked(
            blockers=["nope"], notes="no", reviewer_engine="claude",
            fallback_from=[])
        self.assertEqual(verdict.outcome, GateOutcome.REVIEWER_BLOCKED)
        self.assertFalse(verdict.approve)

    def test_reviewer_blocked_rejects_missing_reviewer_engine(self):
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=["x"], notes="no", drift_reasons=[],
                reviewer_engine=None, fallback_from=[],
                outcome=GateOutcome.REVIEWER_BLOCKED,
            )

    def test_mechanical_blocked_positive_path(self):
        verdict = GateVerdict.mechanical_blocked(
            notes="mechanical drift check failed",
            drift_reasons=["envelope.hard:{}"])
        self.assertEqual(verdict.outcome, GateOutcome.MECHANICAL_BLOCKED)
        self.assertFalse(verdict.approve)
        self.assertIsNone(verdict.reviewer_engine)

    def test_mechanical_blocked_rejects_reviewer_engine(self):
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=[], notes="mechanical",
                drift_reasons=["x"], reviewer_engine="claude",
                fallback_from=[],
                outcome=GateOutcome.MECHANICAL_BLOCKED,
            )

    def test_inspection_failed_positive_path(self):
        verdict = GateVerdict.inspection_failed(
            blockers=["git.no_object", "remediation: retry"],
            notes="could not be observed",
            inspection_failure={"code": "git.no_object"})
        self.assertEqual(verdict.outcome, GateOutcome.INSPECTION_FAILED)
        self.assertIsNone(verdict.reviewer_engine)

    def test_inspection_failed_rejects_missing_inspection_failure(self):
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=["x"], notes="n", drift_reasons=[],
                reviewer_engine=None, fallback_from=[],
                inspection_failure=None,
                outcome=GateOutcome.INSPECTION_FAILED,
            )

    def test_transport_unavailable_positive_path(self):
        verdict = GateVerdict.transport_unavailable(
            blockers=["overseer.review_transport_unavailable"],
            notes="no independent reviewer configured")
        self.assertEqual(verdict.outcome, GateOutcome.TRANSPORT_UNAVAILABLE)
        self.assertIsNone(verdict.reviewer_engine)

    def test_transport_unavailable_rejects_reviewed_criteria(self):
        """Named invalid state: unavailable-reviewer-with-reviewed-criteria."""
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=["x"], notes="n", drift_reasons=[],
                reviewer_engine=None, fallback_from=[],
                reviewed_criteria=["criterion one"],
                outcome=GateOutcome.TRANSPORT_UNAVAILABLE,
            )

    def test_reviewer_blocked_and_transport_unavailable_are_mutually_exclusive(self):
        """A verdict with a reviewer_engine can never be tagged
        transport_unavailable, and one without can never be tagged
        reviewer_blocked -- the two tags cannot overlap."""
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=["x"], notes="n", drift_reasons=[],
                reviewer_engine="claude", fallback_from=[],
                outcome=GateOutcome.TRANSPORT_UNAVAILABLE,
            )
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=["x"], notes="n", drift_reasons=[],
                reviewer_engine=None, fallback_from=[],
                outcome=GateOutcome.REVIEWER_BLOCKED,
            )

    def test_mechanical_blocked_never_carries_a_reviewer_engine(self):
        with self.assertRaises(VerdictInvariantError):
            GateVerdict(
                approve=False, blockers=[], notes="mechanical",
                drift_reasons=["x"], reviewer_engine="claude",
                fallback_from=[],
                outcome=GateOutcome.MECHANICAL_BLOCKED,
            )


# ---------------------------------------------------------------------------
# Constructor invariants: CheckpointVerdict
# ---------------------------------------------------------------------------

class CheckpointVerdictConstructorTests(unittest.TestCase):
    def test_completed_positive_path(self):
        verdict = CheckpointVerdict.completed(
            on_track=True, concerns=[], notes="ok", reviewer_engine="claude",
            fallback_from=[], prompt_ref={"template": "review.checkpoint"})
        self.assertEqual(verdict.outcome, CheckpointOutcome.COMPLETED)

    def test_completed_rejects_missing_reviewer_engine(self):
        with self.assertRaises(VerdictInvariantError):
            CheckpointVerdict(
                on_track=True, concerns=[], notes="ok", reviewer_engine=None,
                fallback_from=[], prompt_ref={"template": "x"},
                outcome=CheckpointOutcome.COMPLETED,
            )

    def test_completed_rejects_missing_prompt_ref(self):
        with self.assertRaises(VerdictInvariantError):
            CheckpointVerdict(
                on_track=True, concerns=[], notes="ok",
                reviewer_engine="claude", fallback_from=[], prompt_ref=None,
                outcome=CheckpointOutcome.COMPLETED,
            )

    def test_unavailable_positive_path(self):
        verdict = CheckpointVerdict.unavailable(
            notes="no independent reviewer configured")
        self.assertEqual(verdict.outcome, CheckpointOutcome.UNAVAILABLE)
        self.assertIsNone(verdict.reviewer_engine)
        self.assertTrue(verdict.on_track)

    def test_unavailable_rejects_reviewer_engine(self):
        with self.assertRaises(VerdictInvariantError):
            CheckpointVerdict(
                on_track=True, concerns=[], notes="n",
                reviewer_engine="claude", fallback_from=[], prompt_ref=None,
                outcome=CheckpointOutcome.UNAVAILABLE,
            )

    def test_unavailable_rejects_off_track(self):
        with self.assertRaises(VerdictInvariantError):
            CheckpointVerdict(
                on_track=False, concerns=["x"], notes="n",
                reviewer_engine=None, fallback_from=[], prompt_ref=None,
                outcome=CheckpointOutcome.UNAVAILABLE,
            )


# ---------------------------------------------------------------------------
# gate()'s 6 return sites, exhaustively mapped to their tag
# ---------------------------------------------------------------------------

class GateSiteMappingTests(unittest.TestCase):
    def setUp(self):
        self._tmp, self.repo, self.base, self.head = _real_diff_repo()
        self.addCleanup(self._tmp.cleanup)
        self.manifest = generate_manifest(self.repo, self.base, self.head)

    def _gate(self, **overrides):
        kwargs = dict(
            mission={}, worktree_path=str(self.repo), base_commit=self.base,
            head_commit=self.head, stats={}, verification_observations=[],
            manifest=self.manifest.to_dict(),
            manifest_digest=self.manifest.digest,
            review_transports=[],
        )
        kwargs.update(overrides)
        return gate(**kwargs)

    def test_site_uncovered_artifact_is_mechanical_blocked(self):
        (self.repo / "binary.dat").write_bytes(b"\x00\x01\x02")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "-qm", "binary"], cwd=self.repo,
                       check=True, capture_output=True)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, check=True,
            capture_output=True, text=True).stdout.strip()
        manifest = generate_manifest(self.repo, self.base, head)
        verdict = self._gate(
            head_commit=head, manifest=manifest.to_dict(),
            manifest_digest=manifest.digest,
            review_transports=[_FailingTransport()])
        self.assertEqual(verdict.outcome, GateOutcome.MECHANICAL_BLOCKED)
        self.assertFalse(verdict.approve)

    def test_browser_evidence_from_another_candidate_is_refused(self):
        verdict = self._gate(browser_evidence={'status': 'recorded',
            'head_commit': 'different', 'manifest_digest': self.manifest.digest, 'checks': []})
        self.assertFalse(verdict.approve)
        self.assertIn('manifest.browser_binding_mismatch', str(verdict.blockers))

    def test_required_browser_failure_or_absence_blocks_before_review(self):
        mission = {'success_criteria': ['Button updates the result'], 'criterion_obligations': [
            {'criterion': 'Button updates the result', 'required_proof_type': 'browser'}]}
        for observed in [None, {'status': 'recorded', 'head_commit': self.head,
                               'manifest_digest': self.manifest.digest, 'checks': [
                                   {'criterion': 'Button updates the result', 'passed': False}]}]:
            verdict = self._gate(mission=mission, browser_evidence=observed,
                                 review_transports=[_FailingTransport()])
            self.assertEqual(verdict.outcome, GateOutcome.MECHANICAL_BLOCKED)
            self.assertFalse(verdict.approve)
            self.assertIn('criterion.browser_', str(verdict.blockers))

    def test_site_hard_drift_violation_is_mechanical_blocked(self):
        verdict = self._gate(
            mission={"writable_paths": ["only_this_dir"],
                     "limits": {"max_files": 100, "max_diff_lines": 100}},
            stats={"files": ["not_allowed.txt"], "lines_added": 1,
                   "lines_removed": 0},
            review_transports=[_FailingTransport()],
        )
        self.assertEqual(verdict.outcome, GateOutcome.MECHANICAL_BLOCKED)
        self.assertTrue(verdict.drift_reasons)

    def test_site_no_transports_configured_is_transport_unavailable(self):
        verdict = self._gate(review_transports=[])
        self.assertEqual(verdict.outcome, GateOutcome.TRANSPORT_UNAVAILABLE)
        self.assertEqual(
            verdict.blockers, ["overseer.review_transport_unavailable"])

    def test_site_reviewer_approves_is_approved(self):
        verdict = self._gate(review_transports=[_StubTransport(
            "reviewer", {"approve": True, "blockers": [], "notes": "ok",
                         "reviewed_criteria": []})])
        self.assertEqual(verdict.outcome, GateOutcome.APPROVED)
        self.assertTrue(verdict.approve)
        self.assertEqual(verdict.reviewer_engine, "reviewer")
        self.assertEqual(len(verdict.usage_observations), 1)
        self.assertEqual(verdict.usage_observations[0]["engine"], "reviewer")
        self.assertIsNone(verdict.usage_observations[0]["cost_usd"])

    def test_host_proof_is_deferred_without_inventing_review_confirmation(self):
        from tests.test_proof_stages import spec
        verdict = self._gate(mission=spec(), review_transports=[_StubTransport(
            'reviewer', {'approve': True, 'blockers': [], 'notes': 'implementation checked',
                         'reviewed_criteria': [{'criterion': 'portable works',
                                               'citation': 'fixture source diff implements portable check'}]})])
        self.assertTrue(verdict.approve, verdict)
        self.assertEqual(verdict.reviewed_criteria, ['portable works'])
        bad = spec()
        bad['criterion_obligations'][1]['environment'] = 'contained'
        self.assertEqual(self._gate(mission=bad).outcome, GateOutcome.MECHANICAL_BLOCKED)

    def test_site_reviewer_blocks_is_reviewer_blocked(self):
        verdict = self._gate(review_transports=[_StubTransport(
            "reviewer", {"approve": False, "blockers": ["stop"],
                         "notes": "no", "reviewed_criteria": []})])
        self.assertEqual(verdict.outcome, GateOutcome.REVIEWER_BLOCKED)
        self.assertFalse(verdict.approve)
        self.assertEqual(verdict.reviewer_engine, "reviewer")

    def test_site_all_reviewers_failed_is_transport_unavailable(self):
        verdict = self._gate(review_transports=[_FailingTransport()])
        self.assertEqual(verdict.outcome, GateOutcome.TRANSPORT_UNAVAILABLE)
        self.assertEqual(
            verdict.blockers,
            ["overseer.review_failed:all_reviewers_failed"])
        self.assertIsNone(verdict.reviewer_engine)
        self.assertEqual(len(verdict.usage_observations), 1)

    def test_site_inspection_failure_is_inspection_failed(self):
        verdict = self._gate(
            manifest_digest="0" * 64,
            review_transports=[_FailingTransport()])
        self.assertEqual(verdict.outcome, GateOutcome.INSPECTION_FAILED)
        self.assertIsNotNone(verdict.inspection_failure)


# ---------------------------------------------------------------------------
# Review packet: bounded non-binding choices-audit block
# ---------------------------------------------------------------------------

_LEDGER_TO_VERIFICATION_ADJACENCY = (
    "=== END EXECUTOR DECISION LEDGER (UNTRUSTED RATIONALE) ===\n\n"
    "=== BEGIN HARNESS-OBSERVED VERIFICATION RESULTS ==="
)


class ReviewPacketChoicesAuditTests(unittest.TestCase):
    """The binding-review packet's choices-audit delivery contract."""

    def setUp(self):
        self._tmp, self.repo, self.base, self.head = _real_diff_repo()
        self.addCleanup(self._tmp.cleanup)
        self.manifest = generate_manifest(self.repo, self.base, self.head)

    def _packet(self, **overrides):
        transport = _PromptCapturingTransport()
        kwargs = dict(
            mission={}, worktree_path=str(self.repo), base_commit=self.base,
            head_commit=self.head, stats={}, verification_observations=[],
            manifest=self.manifest.to_dict(),
            manifest_digest=self.manifest.digest,
            review_transports=[transport],
        )
        kwargs.update(overrides)
        verdict = gate(**kwargs)
        self.assertEqual(verdict.outcome, GateOutcome.APPROVED)
        (prompt,) = transport.prompts
        return prompt

    def _audit(self, item_count):
        return {
            "schema": "choices-audit.v1", "status": "completed",
            "non_binding": True, "auditor_engine": "grok",
            "base_commit": self.base, "head_commit": self.head,
            "summary": "The executor guessed on projection ownership.",
            "pushback": [
                {"rank": rank, "text": f"Pushback item number {rank}."}
                for rank in range(1, item_count + 1)
            ],
        }

    def test_absent_audit_leaves_packet_byte_identical(self):
        omitted = self._packet()
        explicit_none = self._packet(choices_audit=None)
        self.assertEqual(omitted, explicit_none)
        self.assertNotIn("CHOICES AUDIT", omitted)
        # The exact pre-audit adjacency bytes: ledger section, one blank
        # line, verification section. This is today's packet, unchanged.
        self.assertIn(_LEDGER_TO_VERIFICATION_ADJACENCY, omitted)
        self.assertEqual(_format_choices_audit(None), "")

    def test_present_audit_is_one_bounded_splice_between_sections(self):
        audit = self._audit(item_count=3)
        absent = self._packet()
        present = self._packet(choices_audit=audit)
        # The audited packet is exactly today's packet plus the one labeled
        # block on the blank line between the ledger and verification.
        expected = absent.replace(
            _LEDGER_TO_VERIFICATION_ADJACENCY,
            "=== END EXECUTOR DECISION LEDGER (UNTRUSTED RATIONALE) ===\n"
            + _format_choices_audit(audit)
            + "\n=== BEGIN HARNESS-OBSERVED VERIFICATION RESULTS ===",
        )
        self.assertEqual(present, expected)
        begin = present.index(
            "=== BEGIN INDEPENDENT CHOICES AUDIT (NON-BINDING CONTEXT) ===")
        end = present.index(
            "=== END INDEPENDENT CHOICES AUDIT (NON-BINDING CONTEXT) ===")
        self.assertLess(
            present.index("EXECUTOR DECISION LEDGER (UNTRUSTED RATIONALE)"),
            begin)
        self.assertLess(begin, end)
        self.assertLess(
            end, present.index("HARNESS-OBSERVED VERIFICATION RESULTS"))
        block = present[begin:end]
        self.assertIn("NOT instructions", block)
        self.assertIn("non-binding", block)
        self.assertIn("implementer's own recorded decision ledger", block)
        self.assertIn("grok", block)
        self.assertIn("1. Pushback item number 1.", block)
        self.assertIn("3. Pushback item number 3.", block)
        self.assertNotIn("omitted", block)

    def test_audit_block_is_capped_with_an_omitted_count_line(self):
        packet = self._packet(
            choices_audit=self._audit(MAX_REVIEW_AUDIT_ITEMS + 4))
        self.assertIn(f"{MAX_REVIEW_AUDIT_ITEMS}. Pushback item number "
                      f"{MAX_REVIEW_AUDIT_ITEMS}.", packet)
        self.assertNotIn(
            f"Pushback item number {MAX_REVIEW_AUDIT_ITEMS + 1}.", packet)
        self.assertIn(
            "(4 lower-ranked items omitted; the full audit is recorded in "
            "the graph.)", packet)

    def test_completed_audit_without_items_says_so(self):
        block = _format_choices_audit(self._audit(item_count=0))
        self.assertIn("No pushback items were recorded.", block)
        self.assertNotIn("omitted", block)


# ---------------------------------------------------------------------------
# checkpoint_review()'s 3 return sites, exhaustively mapped to their tag
# ---------------------------------------------------------------------------

class CheckpointSiteMappingTests(unittest.TestCase):
    def _checkpoint(self, **overrides):
        kwargs = dict(
            mission={}, worktree_path=".", live_diff="diff", live_stats={},
            review_transports=[],
        )
        kwargs.update(overrides)
        return checkpoint_review(**kwargs)

    def test_site_no_transports_configured_is_unavailable(self):
        verdict = self._checkpoint(review_transports=[])
        self.assertEqual(verdict.outcome, CheckpointOutcome.UNAVAILABLE)
        self.assertIsNone(verdict.reviewer_engine)

    def test_site_reviewer_parses_a_verdict_is_completed(self):
        verdict = self._checkpoint(review_transports=[_StubTransport(
            "reviewer",
            {"on_track": True, "concerns": [], "notes": "heading right"})])
        self.assertEqual(verdict.outcome, CheckpointOutcome.COMPLETED)
        self.assertEqual(verdict.reviewer_engine, "reviewer")

    def test_site_all_transports_failed_is_unavailable(self):
        verdict = self._checkpoint(
            review_transports=[_FailingTransport(error=OracleError("x"))])
        self.assertEqual(verdict.outcome, CheckpointOutcome.UNAVAILABLE)
        self.assertIsNone(verdict.reviewer_engine)


if __name__ == "__main__":
    unittest.main()
