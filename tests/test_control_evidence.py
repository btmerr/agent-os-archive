"""Customer controls traced to evidence for a period (roadmap E29, first slice)."""

from datetime import datetime, timezone
from contextlib import nullcontext, redirect_stdout
import copy
import io
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import audit_package, control_evidence as controls, security_findings
from agentos.cli import main
from agentos.ids import content_digest
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase
from tests.support import requires_ssh_keygen

START = datetime(2026, 10, 1, tzinfo=timezone.utc)
END = datetime(2026, 11, 1, tzinfo=timezone.utc)
CONTROLS = [{"id": "C1", "title": "Approved before run", "rule": "approved_before_run"},
            {"id": "C2", "title": "Independent review", "rule": "independently_reviewed"},
            {"id": "C3", "title": "Verified", "rule": "verification_recorded"},
            {"id": "C4", "title": "Pen test yearly", "rule": "annual_pen_test"},
            {"id": "C5", "title": "Exceptions bounded", "rule": "exceptions_time_bound"}]


def pack(mission_id, *, state="MERGED", created="2026-10-10T00:00:00Z", approved=True,
         reviewer="claude", evidence=True):
    digest = content_digest(mission_id)
    return {"mission": {"id": mission_id, "digest": digest, "state": state, "created_at": created},
            "pack_digest": content_digest(mission_id),
            "approval": {"decision": {"id": f"{mission_id}-card", "created_at": "2026-10-10T01:00:00Z",
                                      "payload": {"mission_digest": digest}},
                         "answer": {"id": f"{mission_id}-answer",
                                    "created_at": "2026-10-10T02:00:00Z",
                                    "payload": {"choice": "approve" if approved else "reject", "digest": digest}}},
            "runs": [{"id": f"{mission_id}-run", "created_at": "2026-10-10T03:00:00Z", "payload": {"engine": "codex"},
                      "reviews": [{"id": f"{mission_id}-review", "payload": {"reviewer_engine": reviewer}}],
                      "evidence": [{"id": f"{mission_id}-evidence"}] if evidence else []}]}


class ControlEvidenceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Resolved: the audit CLI resolves --repo, and macOS reports /tmp as /private/tmp.
        self.state = self.configure_native_state()
        self.packs = [pack("m-good"), pack("m-self-review", reviewer="codex"),
                      pack("m-unapproved", approved=False, state="FAILED"),
                      pack("m-unverified", evidence=False), pack("m-old", created="2026-09-01T00:00:00Z")]

    def result(self):
        return controls.evaluate(CONTROLS, self.packs, start=START, end=END, state_dir=self.state,
                                 now=time.time(), repository_root="/repo")

    def cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = main(["audit", *map(str, args)])
        return status, json.loads(output.getvalue())

    def report_graph(self, packs_by_root):
        packs = {item["mission"]["id"]: item for items in packs_by_root.values() for item in items}

        def rows(*, repository_root, **kwargs):
            return [{"mission_id": item["mission"]["id"], "state": item["mission"]["state"]}
                    for item in packs_by_root[repository_root]]

        graph = SimpleNamespace(mission_rows=mock.Mock(side_effect=rows),
                                get=lambda mission_id: SimpleNamespace(id=mission_id,
                                    created_at=packs[mission_id]["mission"]["created_at"]))
        self.enterContext(mock.patch("agentos.report_graph.open_report_graph", return_value=nullcontext(graph)))
        read_pack = self.enterContext(mock.patch("agentos.evidence.evidence_pack",
                                     side_effect=lambda graph, mission_id, **kwargs: packs[mission_id]))
        return graph, read_pack

    def controls_cli(self, root, *args):
        path = self.state / "controls.json"
        path.write_text(json.dumps(CONTROLS[:3]))
        return self.cli("controls", "--repo", root, "--controls", path,
                        "--from", "2026-10-01", "--to", "2026-11-01", *args)

    def test_repository_and_period_scope_through_real_cli(self):
        root, other = str(self.state / "repo"), str(self.state / "other")
        graph, read_pack = self.report_graph({root: [pack("m-good"), pack("m-start", created=START.isoformat()),
                                            pack("m-end", created=END.isoformat()), self.packs[-1]],
                                      other: [pack("m-other")]})
        status, result = self.controls_cli(root)
        self.assertEqual(status, 0)
        self.assertEqual(result["builds_in_period"], 2)
        self.assertEqual(result["scope"], {"period": result["period"], "repository_root": root,
                         "builds": [{"mission_id": name, "pack_digest": content_digest(name)}
                                    for name in ("m-good", "m-start")], "truncated": False})
        graph.mission_rows.assert_called_once_with(mission_id=None, states=None, repository_root=root,
                                                   bound=None, limit=None, tolerate_missing=True)
        self.assertEqual(read_pack.call_count, 2)
        self.assertTrue(controls.verify_scope(result)["ok"])

    def test_more_than_500_matching_builds_marks_scope_not_met(self):
        root = str(self.state / "repo")
        _, read_pack = self.report_graph({root: [pack(f"m-{number}") for number in range(501)]})
        status, result = self.controls_cli(root)
        self.assertEqual(status, 1)
        self.assertEqual(result["builds_in_period"], 500)
        self.assertEqual(len(result["scope"]["builds"]), 500)
        self.assertTrue(result["scope"]["truncated"])
        self.assertIn("scope.truncated", result["not_met"])
        self.assertEqual(read_pack.call_count, 500)
        self.assertFalse(controls.verify_scope(result)["ok"])

    def test_exactly_500_builds_does_not_report_truncation(self):
        root = str(self.state / "repo")
        self.report_graph({root: [pack(f"m-{number}") for number in range(500)]
                          + [pack("m-old", created="2026-09-01T00:00:00Z")]})
        status, result = self.controls_cli(root)
        self.assertEqual(status, 0)
        self.assertFalse(result["scope"]["truncated"])
        self.assertTrue(controls.verify_scope(result)["ok"])

    def test_every_claim_traces_to_nodes_and_every_gap_is_named(self):
        rows = {row["id"]: row for row in self.result()["controls"]}
        self.assertEqual(self.result()["builds_in_period"], 4)
        self.assertEqual(rows["C1"]["omissions"], [{"mission_id": "m-unapproved",
                                                    "reason": "ran without a recorded approval answer"}])
        self.assertIn({"mission_id": "m-good", "nodes": ["m-good-card", "m-good-answer"]}, rows["C1"]["evidence"])
        self.assertEqual([o["mission_id"] for o in rows["C2"]["omissions"]], ["m-self-review"])
        self.assertEqual([o["mission_id"] for o in rows["C3"]["omissions"]], ["m-unverified"])

    def test_approval_checks_each_digest_and_each_runs_chronology(self):
        for target in ("mission", "decision", "answer", "second_run", "decision_time"):
            with self.subTest(target=target):
                value = pack("m-binding")
                if target == "mission":
                    value["mission"]["digest"] = "invalid"
                elif target in ("decision", "answer"):
                    field = "mission_digest" if target == "decision" else "digest"
                    value["approval"][target]["payload"][field] = content_digest("other")
                elif target == "second_run":
                    value["runs"].append({"id": "earlier", "created_at": "2026-10-10T01:30:00Z"})
                else:
                    value["approval"]["decision"]["created_at"] = "2026-10-10T04:00:00Z"
                result = controls.evaluate(CONTROLS[:1], [value], start=START, end=END)
                self.assertEqual(result["controls"][0]["status"], "omissions")
                self.assertTrue(result["controls"][0]["omissions"][0]["reason"])

    def test_missing_or_invalid_approval_evidence_never_claims_met(self):
        for target in ("decision", "answer", "run"):
            for invalid in (None, "", "not-a-date", "2026-10-10T01:00:00", 123):
                with self.subTest(target=target, invalid=invalid):
                    value = pack("m-missing")
                    node = value["runs"][0] if target == "run" else value["approval"][target]
                    node["created_at"] = invalid
                    self.assertFalse(controls.approved_before_run(value)[0])
        for field, invalid in (("approval", None), ("approval", []), ("runs", None),
                               ("runs", [None]), ("runs", [{}]), ("mission", {})):
            with self.subTest(field=field, invalid=invalid):
                self.assertFalse(controls.approved_before_run({**pack("m"), field: invalid})[0])
        for target, field in (("decision", "mission_digest"), ("answer", "digest")):
            value = pack("m")
            del value["approval"][target]["payload"][field]
            self.assertFalse(controls.approved_before_run(value)[0])

    def test_valid_order_offsets_equal_precision_and_no_runs(self):
        value = pack("m-valid")
        value["runs"].append({"id": "later", "created_at": "2026-10-10T04:00:00Z"})
        value["approval"]["answer"]["created_at"] = "2026-10-10T04:00:00+01:00"
        self.assertEqual(controls.approved_before_run(value), (True, ["m-valid-card", "m-valid-answer"]))
        value["runs"] = []
        value["approval"] = None
        self.assertIsNone(controls.approved_before_run(value))

    def test_an_unknown_rule_is_unsupported_never_met(self):
        row = {row["id"]: row for row in self.result()["controls"]}["C4"]
        self.assertEqual(row["status"], "unsupported")
        self.assertIn("C4", self.result()["not_met"])

    def test_security_rules_read_the_exception_ledger(self):
        self.assertEqual({row["id"]: row for row in self.result()["controls"]}["C5"]["status"], "met")

    def test_met_security_controls_cite_the_rows_they_checked(self):
        from agentos.security_triage import record_finding
        now = time.time()
        finding = {"fingerprint": "a" * 24, "severity": "low", "scanner": "test",
                   "rule": "test", "path": "app.py", "revision": "head", "evidence": {"sha256": "digest"}}
        record_finding(self.state, finding, now=now)
        exception = security_findings.record_exception(self.state, "b" * 24, reason="repair scheduled",
                                                        approver="owner", days=30, now=now)
        definitions = [{"id": "findings", "rule": "no_open_blocking_findings"}, CONTROLS[-1]]
        result = controls.evaluate(definitions, [], start=START, end=END, state_dir=self.state, now=now)
        findings, exceptions = result["controls"]
        self.assertEqual(findings["status"], "met")
        self.assertEqual(findings["evidence"], [{"finding": "a" * 24, "status": "unknown", "severity": "low"}])
        self.assertEqual(exceptions["status"], "met")
        self.assertEqual(exceptions["evidence"], [{"exception": "b" * 24, "recorded_at": exception["recorded_at"],
                                                  "expires_at": exception["expires_at"]}])
        self.assertEqual(controls.search(result, "a" * 24), [findings])
        self.assertEqual(controls.search(result, "b" * 24), [exceptions])

    def test_security_offenders_still_produce_omissions(self):
        from agentos.security_triage import record_finding
        record_finding(self.state, {"fingerprint": "a" * 24, "severity": "high", "scanner": "test",
                                   "rule": "test", "path": "app.py", "revision": "head",
                                   "evidence": {"sha256": "digest"}})
        (self.state / security_findings.EXCEPTIONS_FILE).write_text(json.dumps({"exceptions": [
            {"fingerprint": "b" * 24, "recorded_at": 1, "expires_at": 92 * 86400}]}))
        definitions = [{"id": "findings", "rule": "no_open_blocking_findings"}, CONTROLS[-1]]
        result = controls.evaluate(definitions, [], start=START, end=END, state_dir=self.state)
        for row, fingerprint in zip(result["controls"], ("a" * 24, "b" * 24)):
            self.assertEqual(row["status"], "omissions")
            self.assertEqual(row["omissions"], [{"finding": fingerprint}])

    def test_verify_scope_rejects_missing_build_count_mismatch_and_truncation(self):
        original = self.result()
        self.assertTrue(controls.verify_scope(original)["ok"])
        for change in ("missing", "count", "truncated", "digest", "duplicate", "period", "no_scope"):
            with self.subTest(change=change):
                result = copy.deepcopy(original)
                if change == "missing":
                    result["scope"]["builds"].pop(0)
                    result["builds_in_period"] -= 1  # citations must fail even with a matching count
                elif change == "count":
                    result["builds_in_period"] += 1
                elif change == "truncated":
                    result["scope"]["truncated"] = True
                elif change == "digest":
                    result["scope"]["builds"][0]["pack_digest"] = None
                elif change == "duplicate":
                    result["scope"]["builds"][1] = result["scope"]["builds"][0]
                elif change == "period":
                    result["scope"]["period"] = {"from": START.isoformat(), "to": START.isoformat()}
                else:
                    del result["scope"]
                self.assertFalse(controls.verify_scope(result)["ok"])

    def test_search_through_real_cli_is_offline_and_includes_evidence_and_omissions(self):
        fixture = Path(__file__).parent / "fixtures" / "control_evidence_result.json"
        result = json.loads(fixture.read_text())
        package = self.state / "package"
        package.mkdir()
        (package / "control-evidence.json").write_text(json.dumps(result))
        with mock.patch("agentos.report_graph.open_report_graph", side_effect=AssertionError("database opened")), \
             mock.patch("agentos.paths.state_root", side_effect=AssertionError("state opened")):
            for source in (fixture, package):
                for term, expected in (("m-good", ["C1", "C2"]), ("m-self-review", ["C2"]),
                                       ("node-approval", ["C1"]), ("C2", ["C2"]),
                                       ("f" * 24, ["C3"]), ("absent", [])):
                    with self.subTest(source=source, term=term):
                        status, found = self.cli("search", source, term)
                        self.assertEqual(status, 0 if expected else 1)
                        self.assertEqual([row["id"] for row in found["controls"]], expected)
        self.assertEqual(controls.search(result, ""), [])

    @requires_ssh_keygen
    def test_the_result_exports_as_a_signed_package(self):
        out = self.state / "export"
        controls.export(self.result(), out, state_dir=self.state)
        report = audit_package.verify(out, audit_package.public_key(self.state))
        self.assertTrue(report["integrity"]["ok"])
        self.assertTrue(report["scope"]["ok"])
        self.assertTrue(report["ok"])
        self.assertEqual(json.loads((out / "control-evidence.json").read_text())["schema"], controls.SCHEMA)

    @requires_ssh_keygen
    def test_verify_cli_checks_scope_even_for_signed_inconsistent_results(self):
        trust = self.state / "trusted.pub"
        trust.write_text(audit_package.public_key(self.state))
        for change in ("untouched", "missing", "count", "truncated"):
            with self.subTest(change=change):
                result = self.result()
                if change == "missing":
                    result["scope"]["builds"].pop(0)
                    result["builds_in_period"] -= 1
                elif change == "count":
                    result["builds_in_period"] += 1
                elif change == "truncated":
                    result["scope"]["truncated"] = True
                out = self.state / change
                controls.export(result, out, state_dir=self.state)
                status, report = self.cli("verify", out, "--trust", trust)
                self.assertTrue(report["integrity"]["ok"])
                self.assertEqual(report["scope"]["ok"], change == "untouched")
                self.assertEqual(status, 0 if change == "untouched" else 1)

    def test_the_controls_file_must_name_ids(self):
        bad = self.state / "controls.json"
        bad.write_text(json.dumps([{"rule": "approved_before_run"}]))
        with self.assertRaisesRegex(ValueError, "controls.invalid"):
            controls.load_controls(bad)


class RealEvidencePackTest(NativeCase):
    """approved_before_run over a real evidence pack read from a disposable PostgreSQL project."""

    def test_real_evidence_pack_does_not_certify_late_or_wrong_digest_approval(self):
        from agentos.evidence import evidence_pack
        graph = self.graph
        for name, at, wrong in (("valid", "01:00", False), ("late", "03:00", False),
                                ("wrong", "01:00", True)):
            with self.subTest(name=name):
                mission = graph.put_node("Mission", {"goal": f"fixture {name}", "engine": "codex"},
                                         {"creator": "fixture"})
                digest = content_digest("wrong") if wrong else mission.digest
                with mock.patch("agentos.storage.graph.utc_now", return_value="2026-10-10T00:00:00Z"):
                    decision = graph.put_node("Decision", {"options": ["approve"], "mission_digest": digest},
                                              {"creator": "fixture"})
                graph.put_edge(decision.id, mission.id, "decides")
                with mock.patch("agentos.storage.graph.utc_now", return_value=f"2026-10-10T{at}:00Z"):
                    answer = graph.put_node("Answer", {"choice": "approve", "digest": digest}, {"creator": "owner"})
                graph.put_edge(answer.id, decision.id, "answers")
                with mock.patch("agentos.storage.graph.utc_now", return_value="2026-10-10T02:00:00Z"):
                    run = graph.put_node("Run", {"engine": "codex"}, {"creator": "fixture"})
                graph.put_edge(mission.id, run.id, "executed_as")
                observed = evidence_pack(graph, mission.id, mission_state="RUNNING")
                self.assertEqual(controls.approved_before_run(observed)[0], name == "valid")


if __name__ == "__main__":
    unittest.main()
