"""Dual-channel tool-result contract: bounded compact projection, explicit
omitted-count markers, secret sanitization, and digest binding checks."""

import unittest

from agentos.tool_result import (
    MAX_BLOCKERS_PER_RUN,
    MAX_OBSERVATIONS_PER_RUN,
    MAX_RUNS,
    MAX_TEXT_CHARS,
    OBSERVATION_RECEIPT_SCHEMA_VERSION,
    compact_evidence_pack,
    create_observation_receipt,
    observation_receipt_digest,
    pack_digest_of,
    sanitized_evidence_reference,
    select_observation_receipts,
    truncate_list,
    truncate_text,
    validate_observation_receipt,
    verify_binding,
    verify_observation_binding,
)
from agentos.ids import content_digest

SECRET_GH = "ghp_" + "a1B2c3D4" * 4  # GitHub token family
SECRET_AWS = "AKIA" + "0123456789ABCDEF"  # AWS access key id
SECRET_BEARER = "Bearer " + "x9Y8z7W6" * 4  # bearer header value


def make_receipt(
    *, semantic="authenticated", ended=100.0, head="head-1",
    complete=True, truncated=False, omitted=0, source_available=True,
    transport="succeeded",
):
    candidate_digest = content_digest({"candidate": "codex"})
    return create_observation_receipt(
        source_digest=content_digest({"source": "engine probe"}),
        operation_digest=content_digest({"operation": "auth"}),
        candidate="codex", candidate_digest=candidate_digest,
        actor="agentos", placement="local_process",
        repository_identity="repo-1", base="base-1", observed_head=head,
        containment_digest=content_digest({"sandbox": "probe"}),
        capability_digest=content_digest({"engine": "codex"}),
        started_at=ended - 1, ended_at=ended, exit_status=0,
        transport_status=transport, semantic_status=semantic,
        complete=complete, truncated=truncated, omitted_count=omitted,
        max_age_seconds=30, max_clock_skew_seconds=2,
        evidence_reference=sanitized_evidence_reference(
            "bounded result", label="engine probe"),
        source_available=source_available,
    )


def selected_candidate(head="head-1"):
    return {
        "candidate": "codex",
        "candidate_digest": content_digest({"candidate": "codex"}),
        "repository": {"observed_head": head},
    }


def _run(run_id, engine, *, observations=1, blockers=(), approve=True):
    return {
        "id": run_id,
        "payload": {"engine": engine},
        "usage": {"tokens": 100, "cost_usd": 0.01},
        "evidence": [{
            "id": f"{run_id}-ev",
            "payload": {
                "passed": True,
                "observations": [
                    {"argv": ["python3", "-m", "unittest", f"tests.t{i}"],
                     "exit_code": 0}
                    for i in range(observations)
                ],
            },
        }],
        "reviews": [{
            "id": f"{run_id}-rv",
            "payload": {
                "approve": approve,
                "reviewer_engine": "claude",
                "shadow": False,
                "blockers": list(blockers),
            },
        }],
        "pull_requests": [],
    }


def make_pack(*, mission_id="01MPACK", goal="ship the thing", why="it matters",
              runs=None):
    pack = {
        "format": "agentos-evidence-pack",
        "format_version": 1,
        "generated_at": "2026-08-07T00:00:00+00:00",
        "mission": {
            "id": mission_id,
            "state": "MERGED",
            "canonical_state": "MERGED",
            "displayed_state": "MERGED",
            "engine_mix": {"execution": "codex/gpt-5.6",
                           "review": "claude/opus-5"},
            "payload": {"goal": goal, "why": why},
        },
        "runs": runs if runs is not None else [_run("01MRUN1", "codex")],
        "usage": {"observed_tokens": 1234, "observed_cost_usd": 0.42,
                  "record_count": 3},
        "integrity": {"chain": {"healthy": True}},
    }
    pack["pack_digest"] = pack_digest_of(pack)
    return pack


class TruncationTest(unittest.TestCase):
    def test_oversized_list_carries_explicit_omitted_count(self):
        result = truncate_list(list(range(10)), 4)
        self.assertEqual(result["items"], [0, 1, 2, 3])
        self.assertEqual(result["total"], 10)
        self.assertEqual(result["omitted_count"], 6)
        self.assertTrue(result["truncated"])

    def test_in_limit_list_reports_zero_omitted(self):
        result = truncate_list(["a", "b"], 5)
        self.assertEqual(result["items"], ["a", "b"])
        self.assertEqual(result["omitted_count"], 0)
        self.assertFalse(result["truncated"])

    def test_long_text_is_marked_never_silently_cut(self):
        text = "x" * (MAX_TEXT_CHARS + 50)
        result = truncate_text(text)
        self.assertTrue(result.startswith("x" * MAX_TEXT_CHARS))
        self.assertIn("truncated", result)
        self.assertIn("50 characters omitted", result)

    def test_short_text_passes_through_unmarked(self):
        self.assertEqual(truncate_text("short"), "short")


class CompactEvidencePackTest(unittest.TestCase):
    def test_compact_shape_references_digest_and_mission(self):
        pack = make_pack()
        compact = compact_evidence_pack(pack)
        self.assertEqual(compact["format"], "agentos-tool-result")
        self.assertEqual(compact["kind"], "evidence_pack")
        self.assertEqual(compact["mission_id"], "01MPACK")
        self.assertEqual(compact["pack_digest"], pack["pack_digest"])
        self.assertEqual(compact["canonical_state"], "MERGED")
        self.assertEqual(compact["displayed_state"], "MERGED")
        self.assertEqual(compact["engine_mix"],
                         {"execution": "codex/gpt-5.6",
                          "review": "claude/opus-5"})
        self.assertEqual(compact["usage"]["observed_tokens"], 1234)
        self.assertEqual(compact["usage"]["observed_cost_usd"], 0.42)
        self.assertEqual(compact["rich_endpoint"],
                         "/missions/01MPACK/evidence-pack")
        # The compact projection must not carry the rich-only bulk.
        self.assertNotIn("integrity", compact)
        self.assertNotIn("events", compact)

    def test_oversized_runs_and_observations_are_capped_with_counts(self):
        runs = [_run(f"01MRUN{i}", "codex", observations=9)
                for i in range(MAX_RUNS + 3)]
        compact = compact_evidence_pack(make_pack(runs=runs))
        self.assertEqual(compact["runs"]["total"], MAX_RUNS + 3)
        self.assertEqual(len(compact["runs"]["items"]), MAX_RUNS)
        self.assertEqual(compact["runs"]["omitted_count"], 3)
        self.assertTrue(compact["runs"]["truncated"])
        observations = compact["runs"]["items"][0]["observations"]
        self.assertEqual(len(observations["items"]), MAX_OBSERVATIONS_PER_RUN)
        self.assertEqual(observations["total"], 9)
        self.assertEqual(observations["omitted_count"],
                         9 - MAX_OBSERVATIONS_PER_RUN)

    def test_oversized_blockers_are_capped_with_counts(self):
        blockers = [f"blocker {i}" for i in range(MAX_BLOCKERS_PER_RUN + 2)]
        compact = compact_evidence_pack(make_pack(
            runs=[_run("01MRUN1", "codex", blockers=blockers, approve=False)]))
        run = compact["runs"]["items"][0]
        self.assertEqual(run["blockers"]["total"], MAX_BLOCKERS_PER_RUN + 2)
        self.assertEqual(run["blockers"]["omitted_count"], 2)
        self.assertEqual(run["verdicts"][0]["approve"], False)

    def test_free_text_fields_are_secret_sanitized(self):
        goal = f"rotate token {SECRET_GH} now"
        why = f"aws key {SECRET_AWS} leaked"
        blocker = f"header says {SECRET_BEARER}"
        compact = compact_evidence_pack(make_pack(
            goal=goal, why=why,
            runs=[_run("01MRUN1", "codex", blockers=[blocker],
                       approve=False)]))
        rendered = repr(compact)
        for secret in (SECRET_GH, SECRET_AWS, SECRET_BEARER.split()[-1]):
            self.assertNotIn(secret, rendered)
        self.assertIn("[REDACTED]", compact["goal"])
        self.assertIn("[REDACTED]", compact["why"])
        self.assertIn("[REDACTED]", compact["runs"]["items"][0]
                      ["blockers"]["items"][0])

    def test_long_free_text_is_truncated_with_marker(self):
        compact = compact_evidence_pack(make_pack(goal="g" * 1000))
        self.assertIn("characters omitted", compact["goal"])

    def test_empty_pack_still_projects_without_crashing(self):
        compact = compact_evidence_pack({})
        self.assertEqual(compact["format"], "agentos-tool-result")
        self.assertIsNone(compact["mission_id"])
        self.assertEqual(compact["runs"]["total"], 0)


class VerifyBindingTest(unittest.TestCase):
    def test_untampered_rich_pack_matches(self):
        pack = make_pack()
        compact = compact_evidence_pack(pack)
        result = verify_binding(compact, pack)
        self.assertTrue(result["matches"])
        self.assertEqual(result["referenced_digest"], pack["pack_digest"])
        self.assertEqual(result["recomputed_digest"], pack["pack_digest"])

    def test_generated_at_is_excluded_from_the_digest(self):
        pack = make_pack()
        compact = compact_evidence_pack(pack)
        regenerated = dict(pack, generated_at="2030-01-01T00:00:00+00:00")
        self.assertTrue(verify_binding(compact, regenerated)["matches"])

    def test_tampered_rich_pack_is_detected_not_accepted(self):
        pack = make_pack()
        compact = compact_evidence_pack(pack)
        tampered = make_pack()
        tampered["mission"]["payload"]["goal"] = "rewritten after approval"
        tampered["usage"]["observed_cost_usd"] = 0.01
        result = verify_binding(compact, tampered)
        self.assertFalse(result["matches"])
        self.assertEqual(result["referenced_digest"], pack["pack_digest"])
        self.assertNotEqual(result["recomputed_digest"], pack["pack_digest"])

    def test_digest_algorithm_matches_evidence_pack_convention(self):
        # Same recipe as agentos/evidence.py: content digest of the pack minus
        # the per-call generated_at (and minus the stored digest field itself,
        # which evidence.py adds only after computing the digest).
        from agentos.ids import content_digest
        pack = make_pack()
        self.assertEqual(
            pack_digest_of(pack),
            content_digest({key: value for key, value in pack.items()
                            if key not in ("generated_at", "pack_digest")}))


class ObservationReceiptTest(unittest.TestCase):
    def test_valid_receipt_exposes_complete_versioned_contract(self):
        receipt = make_receipt()
        self.assertEqual(
            receipt["schema_version"], OBSERVATION_RECEIPT_SCHEMA_VERSION)
        for field in (
            "source_digest", "operation_digest", "candidate",
            "candidate_digest", "actor", "placement", "repository",
            "containment_digest", "capability_digest", "started_at",
            "ended_at", "exit_status", "transport_status",
            "semantic_status", "completeness", "freshness_rule",
            "evidence_reference", "receipt_digest",
        ):
            self.assertIn(field, receipt)
        self.assertTrue(validate_observation_receipt(receipt)["valid"])
        self.assertTrue(verify_observation_binding(receipt)["matches"])
        self.assertEqual(
            select_observation_receipts(
                [receipt], candidate=selected_candidate(), now=101),
            "current",
        )

    def test_expiration_head_drift_and_clock_skew_are_stale(self):
        receipt = make_receipt()
        cases = (
            (selected_candidate(), 131),
            (selected_candidate("head-2"), 101),
            (selected_candidate(), 97),
        )
        for candidate, now in cases:
            with self.subTest(candidate=candidate, now=now):
                self.assertEqual(
                    select_observation_receipts(
                        [receipt], candidate=candidate, now=now),
                    "stale",
                )

    def test_competing_current_claims_conflict_in_any_order(self):
        authenticated = make_receipt(semantic="authenticated")
        rejected = make_receipt(semantic="not_authenticated")
        for rows in ([authenticated, rejected], [rejected, authenticated]):
            self.assertEqual(
                select_observation_receipts(
                    rows, candidate=selected_candidate(), now=101),
                "conflicting",
            )

    def test_unavailable_source_and_missing_receipts_are_unavailable(self):
        unreachable = make_receipt(
            source_available=False, transport="unavailable")
        self.assertEqual(
            select_observation_receipts(
                [unreachable], candidate=selected_candidate(), now=101),
            "unavailable",
        )
        self.assertEqual(
            select_observation_receipts(
                [], candidate=selected_candidate(), now=101),
            "unavailable",
        )

    def test_incomplete_or_truncated_receipt_is_invalid_for_selection(self):
        receipt = make_receipt(
            complete=False, truncated=True, omitted=10)
        self.assertTrue(validate_observation_receipt(receipt)["valid"])
        self.assertEqual(
            select_observation_receipts(
                [receipt], candidate=selected_candidate(), now=101),
            "invalid",
        )

    def test_malformed_version_timing_and_digest_tampering_are_invalid(self):
        base = make_receipt()
        cases = []
        unsupported = dict(base, schema_version="observation-receipt.v99")
        unsupported["receipt_digest"] = observation_receipt_digest(unsupported)
        cases.append(unsupported)
        impossible = dict(base, started_at=102.0)
        impossible["receipt_digest"] = observation_receipt_digest(impossible)
        cases.append(impossible)
        cases.append(dict(base, operation_digest=content_digest("tampered")))
        for receipt in cases:
            with self.subTest(errors=validate_observation_receipt(receipt)["errors"]):
                self.assertEqual(
                    select_observation_receipts(
                        [receipt], candidate=selected_candidate(), now=101),
                    "invalid",
                )

    def test_evidence_reference_redacts_and_never_embeds_evidence(self):
        secret = SECRET_GH
        reference = sanitized_evidence_reference(
            "provider said " + secret + " " + ("x" * 500),
            label="token " + secret,
        )
        self.assertNotIn(secret, repr(reference))
        self.assertIn("[REDACTED]", reference["label"])
        self.assertTrue(reference["truncated"])
        self.assertGreater(reference["omitted_count"], 0)
        self.assertIn("characters omitted", reference["truncation_marker"])


if __name__ == "__main__":
    unittest.main()
