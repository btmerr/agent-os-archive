"""The private trust view projects bound deployment evidence and leaks nothing."""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import claims, trust_view
from agentos.release_checks import landing_receipt_path
from agentos.trust_view import (
    STALE_AFTER_SECONDS, TRUST_SCHEMA, render_html, trust_snapshot,
)


NOW = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
EPOCH = NOW.timestamp()
COMMIT, TREE, OTHER = "a" * 40, "b" * 40, "c" * 40
SECTIONS = {"schema", "candidate", "deployment", "release_checks", "probes",
            "exceptions", "boundaries", "certification", "access", "freshness"}
OBSERVATION_KEYS = {"class", "status", "reason", "observed_at", "age_seconds",
                    "bound_to", "evidence"}
TOKEN_URL = "https://x-access-token:ghs_TOKENVALUE123@github.com/owner/agentos.git"
SECRETS = ("/srv/private/checkout", "/srv/private/agentos/.git",
           "/Users/owner/src/agentos", TOKEN_URL, "ghs_TOKENVALUE123",
           "hunter2-detail-secret", "/Users/owner/private_module.py")
RECEIPT_REF = f"verification-evidence/landing/{COMMIT}/gate-receipt.json"
SCRIPT = re.compile(
    r'<script type="application/json" id="trust-snapshot">(.*?)</script>', re.S)


class TrustFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path: Path, value) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def deploy(self, **extra) -> None:
        self.write(self.root / "continuous-deploy.json", {
            "schema": "agentos.deployment.v1", "deployed_commit": COMMIT,
            "proved_at": EPOCH - 600, "checkout": SECRETS[0], "git_common_dir": SECRETS[1],
            "source_repository": SECRETS[2], "remote": {"name": "origin", "url": TOKEN_URL},
            **extra})

    def receipt(self, *, head=COMMIT, tree=TREE, passed=True, failed=()) -> None:
        covered = ["test_alpha", "test_beta"] if passed else []
        executed = [{"check": name, "exit_code": 0, "passed": True}
                    for name in ("test_alpha", "test_beta")]
        executed += [{"check": name, "exit_code": 1, "passed": False} for name in failed]
        self.write(landing_receipt_path(self.root, COMMIT), {
            "schema": "agentos.landing-gate-receipt.v2", "executed_checks": executed,
            "binding": {"head_commit": head, "tree": tree, "base_commit": OTHER,
                        "python": "/Users/owner/.venv/bin/python3"},
            "result": {"passed": passed, "covered_checks": covered,
                       "recorded_at": EPOCH - 900}})

    def watchdog(self, *, age=30, live_proof=None) -> None:
        context = {} if live_proof is None else {"live_proof": live_proof}
        self.write(self.root / "infra-watchdog" / "status.json",
                   {"schema": "agentos.infra-watchdog-status.v1", "at": EPOCH - age,
                    "findings": {}, "context": context})

    def snapshot(self) -> dict:
        return trust_snapshot(self.root, now=NOW)

    def served(self) -> tuple[str, dict]:
        sent = {}
        request = SimpleNamespace(
            _send_text=lambda body, kind: sent.update(html=body, kind=kind),
            _send_json=lambda value: sent.update(json=json.loads(json.dumps(value))))
        service = SimpleNamespace(state_root=self.root)
        with mock.patch.object(trust_view, "_clock", return_value=NOW):
            trust_view.get_trust_page(request, service, None, None)
            trust_view.get_trust_json(request, service, None, None)
        self.assertEqual(sent["kind"], "text/html; charset=utf-8")
        return sent["html"], sent["json"]


def observations(snapshot: dict) -> list[dict]:
    found = [snapshot[key] for key in ("candidate", "deployment", "release_checks", "probes")]
    found += snapshot["release_checks"]["checks"] + snapshot["probes"]["probes"]
    failed = snapshot["exceptions"]["failed_candidate"]
    return found + ([failed] if failed else [])


class ReleaseBindingTest(TrustFixture):
    def test_snapshot_has_every_section_and_reads_only_the_state_root(self):
        self.deploy()
        self.receipt()
        self.watchdog(live_proof={"checked": 0, "results": []})
        read_paths = []
        original = Path.read_text

        def recording(path, *args, **kwargs):
            read_paths.append(Path(path).resolve())
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", recording):
            snapshot = self.snapshot()
        self.assertEqual(set(snapshot), SECTIONS)
        self.assertEqual(snapshot["schema"], TRUST_SCHEMA)
        self.assertEqual(len(read_paths), 3)
        root = self.root.resolve()
        self.assertTrue(all(path.is_relative_to(root) for path in read_paths), read_paths)

    def test_green_receipt_bound_to_deployment_is_verified(self):
        self.deploy()
        self.receipt()
        release = self.snapshot()["release_checks"]
        self.assertEqual((release["status"], release["reason"]), ("verified", "gate_passed"))
        self.assertEqual(release["covered_checks"], ["test_alpha", "test_beta"])
        self.assertEqual(release["executed_checks"], ["test_alpha", "test_beta"])
        self.assertEqual(release["bound_to"], {"commit": COMMIT, "tree": TREE})
        self.assertEqual([row["check"] for row in release["checks"]],
                         ["test_alpha", "test_beta"])
        self.assertEqual(self.snapshot()["freshness"]["verdict"], "verified")
        self.assertEqual(self.snapshot()["candidate"]["status"], "verified")

    def test_receipt_for_another_head_or_tree_is_stale(self):
        for head, tree, attested in ((OTHER, TREE, {}), (COMMIT, OTHER, {"deployed_tree": TREE})):
            with self.subTest(head=head, tree=tree):
                self.deploy(**attested)
                self.receipt(head=head, tree=tree)
                snapshot = self.snapshot()
                release = snapshot["release_checks"]
                self.assertEqual((release["status"], release["reason"]),
                                 ("stale", "deployment_changed"))
                self.assertEqual(release["covered_checks"], [])
                self.assertEqual({row["status"] for row in release["checks"]}, {"stale"})
                self.assertEqual(snapshot["freshness"]["verdict"], "stale")
                self.assertEqual(snapshot["freshness"]["worst_reason"], "deployment_changed")

    def test_missing_receipt_is_unknown_coverage(self):
        self.deploy()
        snapshot = self.snapshot()
        self.assertEqual(
            (snapshot["release_checks"]["status"], snapshot["release_checks"]["reason"]),
            ("unknown", "coverage_missing"))
        self.assertEqual(snapshot["release_checks"]["evidence"], RECEIPT_REF)
        self.assertEqual(snapshot["freshness"]["verdict"], "unknown")

    def test_red_receipt_or_red_check_fails_the_verdict(self):
        for passed, failed, reason in ((False, (), "gate_failed"),
                                       (True, ("test_gamma",), "check_failed")):
            with self.subTest(reason=reason):
                self.deploy()
                self.receipt(passed=passed, failed=failed)
                snapshot = self.snapshot()
                self.assertEqual(snapshot["release_checks"]["reason"], reason)
                self.assertEqual(snapshot["freshness"]["verdict"], "failed")

    def test_missing_attestation_is_unknown_everywhere(self):
        snapshot = self.snapshot()
        self.assertEqual(snapshot["deployment"]["reason"], "deployment_unattested")
        self.assertEqual(snapshot["release_checks"]["status"], "unknown")
        self.assertEqual(snapshot["freshness"]["verdict"], "unknown")


class ProbeTest(TrustFixture):
    def test_missing_unreadable_or_blockless_watchdog_is_probe_unavailable(self):
        status = self.root / "infra-watchdog" / "status.json"
        for case in ("missing", "unreadable", "no_live_proof"):
            with self.subTest(case=case):
                if case == "unreadable":
                    self.write(status, "{not json")
                elif case == "no_live_proof":
                    self.watchdog()
                probes = self.snapshot()["probes"]
                self.assertEqual((probes["status"], probes["reason"]),
                                 ("unknown", "probe_unavailable"))
                self.assertEqual(probes["evidence"], "infra-watchdog/status.json")

    def test_old_watchdog_tick_is_stale_and_does_not_gate_the_verdict(self):
        self.deploy()
        self.receipt()
        self.watchdog(age=STALE_AFTER_SECONDS + 1, live_proof={"checked": 0, "results": []})
        snapshot = self.snapshot()
        self.assertEqual(snapshot["probes"]["status"], "stale")
        self.assertEqual(snapshot["probes"]["age_seconds"], STALE_AFTER_SECONDS + 1)
        self.assertEqual(snapshot["freshness"]["verdict"], "verified")

    def test_probe_results_are_bound_to_the_deployed_commit(self):
        self.deploy()
        self.watchdog(live_proof={"checked": 2, "results": [
            {"mission_id": "m1", "probe_digest": "sha256:" + "d" * 64,
             "deployed_commit": COMMIT, "signal": "passed"},
            {"mission_id": "m2", "probe_digest": "sha256:" + "e" * 64,
             "deployed_commit": OTHER, "signal": "passed", "reason": SECRETS[5]}]})
        probes = self.snapshot()["probes"]
        self.assertEqual([row["status"] for row in probes["probes"]], ["verified", "stale"])
        self.assertEqual(probes["status"], "stale")
        self.assertEqual({row["class"] for row in probes["probes"]}, {"informational"})
        self.assertNotIn(SECRETS[5], json.dumps(probes))


class ProjectionTest(TrustFixture):
    def seed_everything(self) -> None:
        self.deploy(failed_candidate={
            "commit": OTHER, "detail": f"gate red: {SECRETS[5]} at {SECRETS[0]}",
            "failed_at": EPOCH - 120, "failed_modules": ["tests.test_gamma", SECRETS[6]],
            "wedged_modules": []}, host_load_deferral={"commit": OTHER, "first_at": EPOCH})
        self.receipt()
        self.watchdog(live_proof={"checked": 1, "results": [
            {"mission_id": "m1", "probe_digest": "sha256:" + "d" * 64,
             "deployed_commit": COMMIT, "signal": "failed", "http_status": 500}]})

    def test_every_observation_is_bound_timed_and_cites_relative_evidence(self):
        self.seed_everything()
        snapshot = self.snapshot()
        for observation in observations(snapshot):
            with self.subTest(observation=observation["class"], reason=observation["reason"]):
                self.assertLessEqual(OBSERVATION_KEYS, set(observation))
                self.assertIn(observation["status"], {"verified", "failed", "stale", "unknown"})
                self.assertEqual(set(observation["bound_to"]), {"commit", "tree"})
                self.assertIsInstance(observation["age_seconds"], int)
                self.assertFalse(Path(observation["evidence"]).is_absolute())
                self.assertTrue((self.root / observation["evidence"]).is_file())
        self.assertEqual(snapshot["release_checks"]["evidence"], RECEIPT_REF)
        self.assertEqual(snapshot["deployment"]["age_seconds"], 600)
        self.assertNotIn(str(self.root), json.dumps(snapshot))

    def test_page_embeds_exactly_the_served_json(self):
        self.seed_everything()
        page, served = self.served()
        self.assertEqual(json.loads(SCRIPT.search(page).group(1)), served)
        self.assertEqual(served["freshness"]["generated_at"], "2026-10-27T12:00:00Z")
        self.assertIn('href="/api/v1/trust"', page)
        self.assertIn(f'Verdict: {served["freshness"]["verdict"]}', page)
        for key in ("candidate", "deployment", "release_checks", "probes", "boundaries"):
            self.assertIn(f'<section id="{key}"><p><b class="{served[key]["status"]}">', page)
        self.assertIn(f"<code>{RECEIPT_REF}</code>", page)
        self.assertIn("<code>infra-watchdog/status.json</code>", page)
        access = re.search(r'<section id="access">(.*?)</section>', page, re.S).group(1)
        self.assertIn("Visibility private", access)
        self.assertIn("public sharing not_enabled", access)

    def test_page_escapes_values_and_the_embedded_snapshot(self):
        snapshot = self.snapshot()
        snapshot["release_checks"]["reason"] = "<img src=x onerror=alert(1)></script>"
        page = render_html(snapshot)
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)
        self.assertEqual(json.loads(SCRIPT.search(page).group(1)), snapshot)

    def test_private_paths_remote_urls_and_failure_detail_never_leave(self):
        self.seed_everything()
        page, served = self.served()
        for text in (json.dumps(served), page):
            for secret in SECRETS:
                self.assertNotIn(secret, text)
        deployment = served["deployment"]
        self.assertEqual(set(deployment) - OBSERVATION_KEYS,
                         {"deployed_commit", "proved_at", "failed_candidate"})
        self.assertEqual(deployment["failed_candidate"], {
            "commit": OTHER, "failed_at": "2026-10-27T11:58:00Z",
            "failed_modules": ["tests.test_gamma"]})
        self.assertEqual(served["exceptions"]["failed_candidate"]["age_seconds"], 120)
        self.assertEqual(served["exceptions"]["host_load_deferral"], {"present": True})


class AccessAndClassificationTest(TrustFixture):
    def test_both_routes_are_private_browser_routes_and_no_other_mentions_trust(self):
        from agentos import server
        def pattern(matcher) -> str:
            if isinstance(matcher, str):
                return matcher
            return getattr(matcher, "pattern", None) or f"{matcher.contains}*{matcher.suffix}"

        trust_rows = [row for row in server._GET_ROUTES + server._POST_ROUTES
                      if "trust" in pattern(row[1])]
        self.assertEqual(trust_rows, [
            ("GET", "/trust", trust_view.get_trust_page, server._AUTH_BROWSER),
            ("GET", "/api/v1/trust", trust_view.get_trust_json, server._AUTH_BROWSER)])
        self.assertEqual(list(inspect.signature(trust_snapshot).parameters),
                         ["state_root", "now"])
        access = self.snapshot()["access"]
        self.assertEqual((access["visibility"], access["public_sharing"]),
                         ("private", "not_enabled"))

    def test_sections_are_classified_and_boundaries_come_from_claims(self):
        self.deploy()
        self.receipt()
        snapshot = self.snapshot()
        self.assertEqual({row["class"] for row in snapshot["release_checks"]["checks"]},
                         {"release_check"})
        self.assertEqual(snapshot["release_checks"]["class"], "release_check")
        boundaries = snapshot["boundaries"]
        self.assertEqual({snapshot["probes"]["class"], boundaries["class"]}, {"informational"})
        self.assertEqual(
            {row["term"]: (row["mechanism"], row["observed"]) for row in boundaries["terms"]},
            {term: (entry["mechanism"], entry["observed"])
             for term, entry in claims.LEXICON.items()})
        engines = {row["engine"]: {key: value for key, value in row.items() if key != "engine"}
                   for row in boundaries["engines"]}
        self.assertEqual(list(engines), ["claude", "grok", "kimi", "muse", "opencode"])
        for engine, row in engines.items():
            self.assertEqual(row, {"class": "informational", **claims.engine_claim(engine)})
        certification = snapshot["certification"]
        self.assertEqual(certification["status"], "none")
        self.assertIn("No compliance certification is claimed", certification["statement"])
        page = render_html(snapshot)
        for heading in ("Release checks (release check)", "Probes (informational)",
                        "Boundaries (informational)", "Certification"):
            self.assertIn(f"<h2>{heading}", page)


if __name__ == "__main__":
    unittest.main()
