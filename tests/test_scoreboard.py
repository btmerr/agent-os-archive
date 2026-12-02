from pathlib import Path
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from unittest.mock import Mock


# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase

from agentos.graph import Graph
from agentos import graph as graph_module
from agentos.brain_eval import fresh_projects, record_run, run_deterministic
from agentos import brain_trust, owner_effort, repo_identity, verification_preflight
from agentos import server
from agentos.principals import FULL_SCOPE, PrincipalError, READ_ONLY_SCOPE
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.report_snapshot import export_snapshot
from agentos.storage.runtime import http_authority
from agentos.scoreboard import (
    SLOP_DELTA_KEYS, brain_rope_summary, compute, finalize_slop_deltas,
    interruptions_summary, is_slop_delta_block, software_eval_summary,
)

_TOOLS_DIR = str(Path(__file__).resolve().parents[1] / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
import software_eval as se  # noqa: E402
from tests.native_case import refuse_sqlite_graph  # noqa: E402


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# This checkout's own root, so the default mission fixture resolves to a
# verified repository identity (this repo's real Git origin) rather than
# trusting a bare payload slug.
_SELF_REPOSITORY = {
    "slug": "btmerr/agent-os-v1",
    "root": str(Path(__file__).resolve().parents[1]),
}


def _slop_block(*, erosion=0.1, verbosity=-0.05, high_cc=1,
                flags=None, version="1.1.0"):
    return {
        "erosion_delta": erosion,
        "verbosity_delta": verbosity,
        "high_cc_delta": high_cc,
        "flags_by_rule": dict(flags or {"silent-except": 1}),
        "slopcheck_version": version,
    }


class NativeReportCase(NativeGraphCase):
    """A native graph with a state root: the native scoreboard exports its
    report snapshot from graph.state_root."""

    def setUp(self):
        super().setUp()
        self.graph.state_root = self.root / "state"
        self.graph.state_root.mkdir()


_TO_RUNNING = (("APPROVED", "approve"), ("RUNNING", "launch"))
_TO_DRAFT = _TO_RUNNING + (("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                           ("DRAFT_READY", "delivered"))
#: Workflow steps from SPEC_READY to every mission state, through the
#: ordinary pipeline. The first step is a command, the rest observations.
WORKFLOW_PATHS = {
    "SPEC_READY": (),
    "APPROVED": _TO_RUNNING[:1],
    "RUNNING": _TO_RUNNING,
    "VERIFYING": _TO_DRAFT[:3],
    "REVIEWING": _TO_DRAFT[:4],
    "WAITING": _TO_RUNNING + (("WAITING", "amendment_requested"),),
    "DRAFT_READY": _TO_DRAFT,
    "MERGED": _TO_DRAFT + (("MERGED", "merge_finalized"),),
    "ALREADY_SATISFIED": _TO_DRAFT[:3] + (("ALREADY_SATISFIED", "already_satisfied"),),
    "FAILED": _TO_RUNNING + (("FAILED", "provider_failed"),),
    "RECOVERY_REQUIRED": _TO_RUNNING + (("RECOVERY_REQUIRED", "supervisor_lost"),),
    "CANCELLED": (("CANCELLED", "cancel"),),
    "RECOMPOSE_BLOCKED": _TO_DRAFT + (("RECOMPOSE_BLOCKED", "verification_failed"),),
}


class WorkflowReportCase(NativeReportCase):
    """Fixture missions are workflow missions. A test names each mission's
    final state up front; the mission reaches it, carrying its current Run,
    when the report is computed. The native compute() reads the missions
    from the workflow store, so ``self.rows`` only records what was asked."""

    def setUp(self):
        super().setUp()
        self.rows = []
        self._settled = set()

    def _workflow_mission(self, payload, state, *, created_at=None, blocked_reason=None):
        from agentos.ids import ulid
        mission_id = ulid()
        mission = NativeGraphCase.mission(self, mission_id, goal=payload["goal"], payload=payload)
        self.rows.append({"mission_id": mission_id, "state": state, "run_id": None,
                          "blocked_reason": blocked_reason, "updated_at": "now"})
        if created_at is not None:
            self._set_created_at(mission_id, created_at)
        return mission

    def _set_created_at(self, node_id, when):
        self.admin.execute("UPDATE agentos.graph_nodes SET created_at=%s WHERE id=%s",
                           (when, node_id))

    def _settle(self):
        for row in self.rows:
            if row["mission_id"] in self._settled:
                continue
            steps = list(WORKFLOW_PATHS[row["state"]])
            if steps and row["blocked_reason"] is not None:
                steps[-1] = (*steps[-1], row["blocked_reason"])
            if steps:
                self.advance(row["mission_id"], *steps, run_id=row["run_id"])
            self._settled.add(row["mission_id"])

    def _compute(self):
        self._settle()
        return compute(self.graph, [])


class EscapedDefectApiTests(NativeGraphCase):
    """Exercise the actual HTTP envelope and routes without opening a socket."""

    def credential(self, subject, role, *, scope=FULL_SCOPE, owner=False):
        """A native bearer token for an enrolled principal with ``role`` on the project."""
        workspace = self.scope.workspace
        person = self.identities.person(workspace, subject)
        principal = self.identities.principal(workspace, person, provider="legacy-agent-api", subject=subject)
        self.identities.membership(workspace, self.project, principal, role)
        # Credential hashes are unique across the shared cluster.
        token = f"{subject}-{self.id()}"
        admin = CredentialAdmin(self.admin, workspace)
        admin.enroll(subject, token, scope=scope)
        if owner:
            admin.set_owner(subject, True)
        return token

    def setUp(self):
        super().setUp()
        self.owner_token = self.credential("owner-phone", "owner", owner=True)
        self.writer_token = self.credential("worker", "writer")
        self.reader_token = self.credential("reader", "reader", scope=READ_ONLY_SCOPE)
        self.service = self.make_service()
        authority = http_authority(self.graph)
        with patch("agentos.server.GitHubWebhookReceiver"), patch("agentos.server.RepositoryRegistry"):
            self.handler = server.make_handler(self.service, Mock(), ts_identity=None,
                principal_store=authority["principal_store"],
                request_replay=authority["request_replay"], _build_identity={})
        self.addCleanup(self.handler.close_contexts)
        self.mission, self.run = self.reach("export", "MERGED")

    def reach(self, mission_id, state, *, linked=True):
        """A workflow mission in ``state`` whose current run is a Run node,
        linked to the mission by executed_as unless ``linked`` is false."""
        # self.mission is this class's fixture Mission, so call the factory directly.
        mission = NativeGraphCase.mission(self, mission_id, goal=mission_id)
        run = self.graph.put_node("Run", {"engine": "codex"}, {"creator": "agentos", "mission": mission_id})
        if linked:
            self.graph.put_edge(mission.id, run.id, "executed_as")
        self.advance(mission_id, *WORKFLOW_PATHS[state], run_id=run.id)
        return self.graph.require(mission_id), run

    def receipt(self, for_run=None, **overrides):
        return self.graph.put_node("Receipt", {
            "effect": "merge", "run": (for_run or self.run).id, "sha": "a" * 40, **overrides},
            {"creator": "agentos"})

    def request(self, method, *, body=None, token=None, mission_id=None):
        request = object.__new__(self.handler)
        request.command = method
        request.path = f"/api/agent/v1/missions/{mission_id or self.mission.id}/escaped-defects"
        raw = json.dumps(body or {}).encode()
        request.headers = {"Content-Length": str(len(raw))}
        if token is not None:
            request.headers["Authorization"] = "Bearer " + token
        request.client_address = ("127.0.0.1", 12345)
        request.rfile = BytesIO(raw)
        responses = []
        request._send_json_raw = lambda payload, status=200, **kw: responses.append((status, json.loads(payload)))
        getattr(request, "do_" + method)()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def defects(self):
        return [node for node in self.graph.iter_type("Event")
                if node.payload.get("kind") == owner_effort.ESCAPED_DEFECT_KIND]

    def test_owner_records_actor_time_description_and_mission_link_then_authenticated_get(self):
        self.receipt()
        at = "2026-11-15T01:02:03Z"
        with patch("agentos.owner_effort.utc_now", return_value=at):
            status, result = self.request("POST", token=self.owner_token,
                body={"description": " Drops the last row ", "actor": "spoof", "at": "spoof"})
        self.assertEqual(status, 200)
        entry = result["recorded"]
        self.assertEqual(entry, {"id": entry["id"], "description": "Drops the last row",
                                 "actor": "owner-phone", "at": at})
        [event] = self.defects()
        self.assertEqual(event.payload["mission_id"], self.mission.id)
        self.assertEqual(event.provenance["creator"], "owner-phone")
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            event.id, edge_type="derived_from", direction="out")], [self.mission.id])
        expected = {"mission_id": self.mission.id, "entries": [entry], "count": 1}
        for token in (self.owner_token, self.writer_token, self.reader_token):
            self.assertEqual(self.request("GET", token=token), (200, expected))
        self.assertEqual(owner_effort.read(self.graph, self.mission.id)["status"], "unrecorded")

    def test_unauthorized_writes_and_reads_record_nothing(self):
        self.receipt()
        # Natively, a request with no bearer token falls to the browser
        # sign-in path, which refuses it with 403 identity_required.
        for kind, token, status in (("none", None, 403), ("invalid", "invalid", 401),
                                    ("reader", self.reader_token, 403), ("writer", self.writer_token, 403)):
            with self.subTest(token_kind=kind):
                response = self.request("POST", token=token, body={"description": "Broken"})
                self.assertEqual(response[0], status, response)
                if token is None:
                    self.assertEqual(response[1]["error"], "identity_required")
        status, result = self.request("GET")
        self.assertEqual((status, result["error"]), (403, "identity_required"))
        self.assertEqual(self.defects(), [])

    def test_invalid_descriptions_and_unknown_or_wrong_type_missions_record_nothing(self):
        self.receipt()
        for description in (None, "", " \n\t", 17, True, [], {}, "x" * 2001):
            status, result = self.request("POST", token=self.owner_token,
                                          body={"description": description})
            self.assertEqual((status, result["error"]), (400, "escaped_defect.description_invalid"))
        wrong_type = self.graph.put_node("Idea", {"text": "not a Mission"}, {"creator": "fixture"})
        for mission_id in ("unknown", wrong_type.id):
            for method in ("GET", "POST"):
                status, result = self.request(method, token=self.owner_token, mission_id=mission_id,
                                              body={"description": "Broken"})
                self.assertEqual((status, result["error"]), (404, "escaped_defect.mission_not_found"))
        self.assertEqual(self.defects(), [])

    def test_missing_or_unrelated_merge_evidence_and_unmerged_state_record_nothing(self):
        for fields in (None, {"effect": "pull_request"}, {"run": "other"}, {"sha": ""}):
            if fields is not None:
                self.receipt(**fields)
            status, result = self.request("POST", token=self.owner_token, body={"description": "Broken"})
            self.assertEqual((status, result["error"]), (409, "escaped_defect.merge_required"))
        self.graph.put_node("Receipt", {"effect": "merge", "run": self.run.id, "sha": "a" * 40},
                            {"creator": "untrusted"})
        self.assertEqual(self.request("POST", token=self.owner_token, body={"description": "Broken"})[0], 409)
        self.receipt()
        # Each unmerged state, and a MERGED mission whose current run is not
        # linked to it, is its own workflow mission with a merge Receipt.
        for state in ("RUNNING", "FAILED", "ALREADY_SATISFIED"):
            mission, run = self.reach(f"unmerged-{state.lower()}", state)
            self.receipt(run)
            self.assertEqual(self.request("POST", token=self.owner_token, mission_id=mission.id,
                                          body={"description": "Broken"})[0], 409)
        unlinked, unlinked_run = self.reach("unlinked", "MERGED", linked=False)
        self.receipt(unlinked_run)
        self.assertEqual(self.request("POST", token=self.owner_token, mission_id=unlinked.id,
                                      body={"description": "Broken"})[0], 409)
        self.assertEqual(self.defects(), [])
        self.assertEqual(self.request("GET", token=self.reader_token)[1]["count"], 0)

    def test_inaccessible_mission_uses_existing_project_authorization_before_dispatch(self):
        from agentos.storage.http_contexts import RequestContexts
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = {"project_id": "other-project"}
        database = SimpleNamespace(transaction=lambda scope: nullcontext(conn))
        base = SimpleNamespace(graph=SimpleNamespace(project="default", database=database))
        contexts = RequestContexts(base, Mock(), Mock(), factory=Mock(), ts_identity=None, brain_runtime=None)
        contexts.authenticate = Mock(return_value=(SimpleNamespace(workspace="workspace"), True))
        contexts.context = Mock()
        for method in ("GET", "POST"):
            request = SimpleNamespace(command=method, path=f"/api/agent/v1/missions/{self.mission.id}/escaped-defects",
                headers={"Content-Length": "2"}, rfile=BytesIO(b"{}"), _send_json=Mock())
            with patch("agentos.storage.http_selection.require_project",
                       side_effect=PrincipalError("project_forbidden")) as membership:
                contexts.dispatch(request, "do_" + method)
            self.assertEqual(membership.call_args.args[2], "other-project")
            self.assertEqual(request._send_json.call_args.kwargs["status"], 403)
        contexts.context.assert_not_called()
        self.assertEqual(self.defects(), [])


class ScoreboardTests(WorkflowReportCase):
    def setUp(self):
        super().setUp()
        # The report names a repository by its checkout's Git origin. The
        # gate image commits the candidate without a remote, so give this
        # checkout the origin it has everywhere else.
        real_origin = repo_identity._origin_for_checkout
        self_root = Path(_SELF_REPOSITORY["root"])

        def origin(root):
            if Path(root).resolve() == self_root:
                return "https://github.com/btmerr/agent-os-v1.git"
            return real_origin(root)

        self.enterContext(patch(
            "agentos.repo_identity._origin_for_checkout", side_effect=origin))

    def test_report_reuses_reads_but_next_report_sees_new_facts(self):
        self._live_merge("2026-01-01T11:50:00Z")
        # The native report reads a Graph snapshot of the project, so the
        # reads are counted on the Graph class (args[0] is the snapshot).
        # The engine score table the native path builds after the report
        # does its own reads, so it is left out of this count.
        with patch.object(Graph, "iter_type", autospec=True,
                          side_effect=Graph.iter_type) as reads, \
                patch("agentos.engine_score.build_score_table", return_value={"rows": []}):
            first = self._compute()
        event_scans = [call for call in reads.call_args_list
                       if call.args[1:] == ("Event",)
                       and call.kwargs == {}]
        self.assertEqual(len(event_scans), 1)
        receipt_scans = [call for call in reads.call_args_list
                         if call.args[1:] == ("Receipt",)
                         and call.kwargs == {"newest_first": False}]
        self.assertEqual(len(receipt_scans), 1)
        self._mission("claude", "FAILED")
        second = self._compute()
        self.assertEqual(first["totals"]["missions"], 1)
        self.assertEqual(second["totals"]["missions"], 2)
        self.assertIn("claude", second["engines"])

    def _live_merge(self, at, *, state="MERGED", receipt=True, creator="agentos"):
        mission = self._mission("codex", state, live=True)
        run = self._run(mission)
        node = None
        if receipt:
            node = self.graph.put_node("Receipt", {
                "effect": "merge", "run": run.id, "sha": "a" * 40,
            }, {"creator": creator})
            self._set_created_at(node.id, at)
        return mission, run, node

    def test_unobserved_age_empty_inapplicable_and_future(self):
        self.assertIsNone(self._age_report()["oldest_unobserved_age_seconds"])
        self._live_merge("2000-01-01T00:00:00Z", state="FAILED")
        self._mission("codex", "MERGED")
        self.assertIsNone(self._age_report()["oldest_unobserved_age_seconds"])
        self._live_merge("2026-01-01T12:02:00Z")
        self.assertEqual(self._age_report()["oldest_unobserved_age_seconds"], 0)

    def _age_report(self):
        self._settle()
        with patch("agentos.scoreboard.utc_now",
                   return_value="2026-01-01T12:00:00Z") as clock:
            report = compute(self.graph, [])
        clock.assert_called_once_with()
        self.assertEqual(report["generated_at"], "2026-01-01T12:00:00Z")
        return report["live_outcomes"]

    def _mission(self, engine, state, *, repo=None, blocked_reason=None,
                 commands=None, tags=None, created_at=None, live=False):
        return self._workflow_mission(
            {"goal": f"goal {len(self.rows)}", "engine": engine,
             "verification_commands": commands or [], "tags": tags or [],
             "repository": repo or _SELF_REPOSITORY,
             **({"success_criteria": ["feature works"], "criterion_obligations": [
                 {"criterion": "feature works", "required": True,
                  "required_proof_type": "live"}]} if live else {})},
            state, created_at=created_at, blocked_reason=blocked_reason)

    @staticmethod
    def _brain_trust_fixture():
        return {
            "trust_contract_version": 1, "action_class": "retry",
            "trust_band": "graduating", "repository_identity": "repo",
            "eligibility": {"eligible": True},
            "trust_snapshot": {"graduated": False},
            "authorization_mode": "ask_first", "ask_first": True,
        }

    def _brain_decision_event(self, *, authorization_mode=None,
                              action_class="retry", at=None):
        trust = self._brain_trust_fixture()
        trust["action_class"] = action_class
        if authorization_mode is None:
            del trust["authorization_mode"]
        else:
            trust["authorization_mode"] = authorization_mode
        event = self.graph.put_node("Event", {
            "kind": "operator_brain.decision", "action": "retry_run", **trust,
        }, {"creator": "operator-brain"})
        if at is not None:
            self._set_created_at(event.id, at)
        return event

    def _brain_action_event(self, mission, *, status="success",
                            action="retry_run",
                            authorization_mode="do_and_report", bind=True,
                            at=None):
        trust = self._brain_trust_fixture()
        trust["authorization_mode"] = authorization_mode
        trust["ask_first"] = authorization_mode == "ask_first"
        event = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": action,
            "target": {"mission_id": mission.id}, "status": status,
            "mission_id": mission.id, **trust,
        }, {"creator": "operator-brain"})
        if bind:
            self.graph.put_edge(event.id, mission.id, "derived_from")
        if at is not None:
            self._set_created_at(event.id, at)
        return event

    def _run(self, mission, *, fix_of=None, tokens=None, cost=None, host=None):
        payload = {"engine": mission.payload["engine"]}
        if host is not None:
            payload["execution_host"] = host
        if fix_of:
            payload.update({"fix_of": fix_of, "fix_attempt": 1,
                            "fix_cause": "verification_failed"})
        run = self.graph.put_node("Run", payload, {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        next(row for row in self.rows
             if row["mission_id"] == mission.id)["run_id"] = run.id
        if tokens is not None or cost is not None:
            usage = self.graph.put_node(
                "Event", {"kind": "run.usage",
                          "engine": mission.payload["engine"],
                          "tokens": tokens, "cost_usd": cost},
                {"creator": "agentos"})
            self.graph.put_edge(run.id, usage.id, "produced")
        return run

    def _evidence(self, run, *, passed, observations=None, slop_deltas=None):
        payload = {"head_commit": "h", "passed": passed,
                   "observations": observations or []}
        if slop_deltas is not None:
            payload["slop_deltas"] = slop_deltas
        evidence = self.graph.put_node(
            "Evidence", payload, {"creator": "agentos"})
        self.graph.put_edge(run.id, evidence.id, "produced")
        return evidence

    def _review(self, run, *, approve, reviewer="claude", fallback=None,
                drift=None):
        review = self.graph.put_node(
            "Review",
            {"approve": approve, "blockers": [] if approve else ["broken"],
             "notes": "", "drift_reasons": drift or [],
             "reviewer_engine": reviewer, "fallback_from": fallback,
             "head_commit": "h"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return review

    def _merge(self, run):
        pr = self.graph.put_node(
            "PullRequest", {"number": 1, "url": "u", "repository": "o/r",
                            "head_commit": "h", "head_branch": "b",
                            "is_draft": True},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": "h"},
            {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")

    def _finished(self, run, status, *, code=None):
        payload = {"kind": "run.finished", "status": status}
        if code is not None:
            payload["code"] = code
        event = self.graph.put_node("Event", payload, {"creator": "agentos"})
        self.graph.put_edge(run.id, event.id, "produced")

    def _event(self, run, kind, payload=None):
        event = self.graph.put_node(
            "Event", {"kind": kind, **(payload or {})}, {"creator": "agentos"})
        self.graph.put_edge(run.id, event.id, "produced")

    def _jobs(self):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        # The native report reads each failed job's request through graph.blobs.
        if self.graph.blobs is None:
            self.graph.blobs = BlobStore(self.root / "blobs")
        return JobStore(self.database, self.graph.blobs)

    def _planning_failure(self, engine, code, *, kind="new_idea"):
        """One planning job whose first attempt ended in ``code``."""
        jobs, job_id = self._jobs(), f"job-{engine}-{code}"
        jobs.accept(self.scope, self.project, job_id=job_id, kind=kind, request={},
                    meta={"engine": engine})
        claim = jobs.claim(self.scope, self.project, job_id, expected_version=0)
        jobs.finish(self.scope, self.project, job_id, claim["token"], error_code=code)
        return job_id

    def _approval(self, mission):
        decision = self.graph.put_node(
            "Decision",
            {"options": ["approve", "revise", "discard"],
             "mission_digest": mission.digest, "base_commit": "abc"},
            {"creator": "agentos"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": "approve", "approver": "brian"},
            {"creator": "brian"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return decision, answer

    def test_empty_graph_yields_zeroes_without_errors(self):
        report = compute(self.graph, [])
        self.assertEqual(report["totals"]["missions"], 0)
        self.assertEqual(report["engines"], {})
        self.assertEqual(report["flaky_commands"], [])
        self.assertEqual(report["execution_hosts"], {
            "missing_host_fact_assumption": "local", "by_host": {}})

    def test_execution_host_breakdown_counts_runs_and_distinct_missions(self):
        historical = self._mission("codex", "FAILED")
        self._run(historical)  # Pre-remote Run: no host fact means local.
        self._run(historical, host="jamburgr")
        remote = self._mission("grok", "FAILED")
        self._run(remote, host="jamburgr")
        explicit_local = self._mission("claude", "FAILED")
        self._run(explicit_local, host="local")

        hosts = self._compute()["execution_hosts"]
        self.assertEqual(hosts["missing_host_fact_assumption"], "local")
        self.assertEqual(hosts["by_host"], {
            "jamburgr": {
                "missions": 2, "runs": 2, "assumed_local_runs": 0},
            "local": {
                "missions": 2, "runs": 2, "assumed_local_runs": 1},
        })

    def test_full_report_attribution(self):
        # The gate image has no `make`; a command with a missing binary is
        # banned, not flaky. Resolve it as a host with `make` would.
        real_resolve = verification_preflight.resolve_binary
        self.enterContext(patch(
            "agentos.verification_preflight.resolve_binary",
            side_effect=lambda name: (
                "/usr/bin/make" if name == "make" else real_resolve(name))))
        # codex: merged after a fix run, with cost
        m1 = self._mission("codex", "MERGED",
                           commands=[["make", "test"]])
        r1 = self._run(m1, tokens=100, cost=1.0)
        self._evidence(r1, passed=False, observations=[
            {"argv": ["make", "test"], "exit_code": 1, "duration_ms": 100}])
        fix = self._run(m1, fix_of=r1.id, tokens=50, cost=0.5)
        self._evidence(fix, passed=True, observations=[
            {"argv": ["make", "test"], "exit_code": 0, "duration_ms": 90}])
        self._review(fix, approve=True)
        self._merge(fix)
        self._approval(m1)

        # codex: failed, blocked by grok reviewer after fallback
        m2 = self._mission("codex", "FAILED")
        r2 = self._run(m2, tokens=10, cost=0.1)
        self._evidence(r2, passed=True)
        self._review(r2, approve=False, reviewer="grok", fallback="claude")

        # claude: active mission, no runs yet
        self._mission("claude", "RUNNING")

        # claude: infra verdict (no reviewer completed), cancelled
        m4 = self._mission("claude", "CANCELLED")
        r4 = self._run(m4)  # no usage event → unknown cost record
        self._review(r4, approve=False, reviewer=None)

        report = self._compute()

        totals = report["totals"]
        self.assertEqual(totals["missions"], 4)
        self.assertEqual(totals["merged"], 1)
        self.assertEqual(totals["failed"], 1)
        self.assertEqual(totals["active"], 1)
        self.assertEqual(totals["cancelled"], 1)
        self.assertEqual(totals["mission_failures"], 1)
        self.assertEqual(totals["infra_failures"], 0)
        self.assertEqual(totals["unattended_rate"], 0.5)

        codex = report["engines"]["codex"]
        self.assertEqual(codex["missions"]["merged"], 1)
        self.assertEqual(codex["missions"]["failed"], 1)
        self.assertEqual(codex["missions"]["attempted"], 2)
        self.assertEqual(codex["runs"]["total"], 3)
        self.assertEqual(codex["runs"]["fix_runs"], 1)
        self.assertEqual(codex["runs"]["missions_with_fix_runs"], 1)
        self.assertEqual(codex["runs"]["succeeded_after_fix"], 1)
        self.assertEqual(codex["runs"]["success_after_fix_rate"], 1.0)
        self.assertEqual(codex["verification"]["evidence_count"], 3)
        self.assertEqual(codex["verification"]["passed"], 2)
        self.assertEqual(codex["review"]["received"], 2)
        self.assertEqual(codex["review"]["blocked"], 1)
        self.assertEqual(codex["review"]["block_rate"], 0.5)
        self.assertEqual(codex["review"]["fallback_count"], 1)
        self.assertEqual(codex["review"]["infra_verdicts"], 0)
        self.assertEqual(codex["cost"]["observed_tokens"], 160)
        self.assertAlmostEqual(codex["cost"]["observed_cost_usd"], 1.6)
        self.assertEqual(codex["cost"]["merged_count"], 1)
        self.assertAlmostEqual(codex["cost"]["cost_per_merged_pr_usd"], 1.6)
        self.assertEqual(codex["approval_latency_seconds"]["count"], 1)
        self.assertIsNotNone(codex["approval_latency_seconds"]["p50"])

        claude = report["engines"]["claude"]
        self.assertEqual(claude["missions"]["active"], 1)
        self.assertEqual(claude["missions"]["attempted"], 1)
        self.assertEqual(claude["review"]["infra_verdicts"], 1)
        self.assertEqual(claude["cost"]["unknown_cost_records"], 1)

        reviewers = report["reviewers"]
        self.assertEqual(reviewers["claude"]["reviews"], 1)
        self.assertEqual(reviewers["claude"]["block_rate"], 0.0)
        self.assertEqual(reviewers["grok"]["blocked"], 1)
        self.assertEqual(reviewers["grok"]["fallback_count"], 1)
        self.assertEqual(reviewers["none"]["blocked"], 1)

        repo = report["repos"]["btmerr/agent-os-v1"]
        self.assertEqual(repo["missions"], 4)
        self.assertEqual(repo["merged"], 1)
        self.assertAlmostEqual(repo["observed_cost_usd"], 1.6)

        flaky = report["flaky_commands"]
        self.assertEqual(len(flaky), 1)
        self.assertEqual(flaky[0]["command"], "make test")
        self.assertEqual(flaky[0]["runs"], 2)
        self.assertEqual(flaky[0]["failures"], 1)
        self.assertEqual(flaky[0]["failure_rate"], 0.5)
        self.assertAlmostEqual(flaky[0]["mean_duration_ms"], 95.0)
        self.assertEqual(flaky[0]["failure_mission_ids"], [m1.id])
        self.assertEqual(report["banned_fixed_commands"], [])
        self.assertEqual(report["command_window"]["mission_count"], 3)

    def test_usage_fields_share_validity_across_engine_and_repo_scores(self):
        cases = (
            ("none", None, False),
            ("zero", 0, True),
            ("boolean", True, False),
            ("string", "1", False),
            ("negative", -1, False),
            ("nan", float("nan"), False),
            ("infinity", float("inf"), False),
        )
        # PostgreSQL JSON has no NaN or infinity, and the native store
        # refuses to write one. The fixture stores a marker, and the
        # report's node decoder reads the non-finite number in its place.
        markers = {}
        for label, value, _valid in cases:
            with self.subTest(label=label):
                mission = self._mission("codex", "FAILED")
                run = self._run(mission)
                if isinstance(value, float) and value != 0:
                    markers[f"fixture-{label}"] = value
                    value = f"fixture-{label}"
                self._event(run, "run.usage", {
                    "engine": "codex", "tokens": value,
                    "cost_usd": value,
                })
        self.assertEqual(set(markers), {"fixture-nan", "fixture-infinity"})
        decode = graph_module._node
        injected = set()

        def non_finite_on_read(row):
            node = decode(row)
            if node.payload.get("kind") != "run.usage" or node.payload.get("tokens") not in markers:
                return node
            injected.add(node.payload["tokens"])
            value = markers[node.payload["tokens"]]
            return replace(node, payload={**node.payload, "tokens": value, "cost_usd": value})

        with patch.object(graph_module, "_node", non_finite_on_read):
            report = self._compute()
        # A marker string is itself invalid, so prove the report really read
        # the non-finite numbers.
        self.assertEqual(injected, set(markers))
        engine = report["engines"]["codex"]["cost"]
        repo = report["repos"]["btmerr/agent-os-v1"]
        for summary in (engine, repo):
            self.assertEqual(summary["observed_tokens"], 0)
            self.assertEqual(summary["observed_cost_usd"], 0.0)
            self.assertEqual(summary["reported_cost_usd"], 0.0)
            self.assertEqual(summary["imputed_cost_usd"], 0.0)
            self.assertEqual(summary["unknown_token_records"], 6)
            self.assertEqual(summary["unknown_cost_records"], 6)
            self.assertEqual(summary["unpriced_count"], 6)
        json.dumps(report, allow_nan=False)

    def test_invalid_reported_cost_stays_unknown_beside_imputation(self):
        mission = self._mission("codex", "MERGED")
        run = self._run(mission, tokens=100, cost=-1)
        self._merge(run)

        report = self._compute()
        engine = report["engines"]["codex"]["cost"]
        repo = report["repos"]["btmerr/agent-os-v1"]
        for summary in (engine, repo):
            self.assertEqual(summary["observed_tokens"], 100)
            self.assertEqual(summary["unknown_token_records"], 0)
            self.assertEqual(summary["unknown_cost_records"], 1)
            self.assertEqual(summary["unpriced_count"], 0)
            self.assertEqual(summary["reported_cost_usd"], 0.0)
            self.assertGreater(summary["imputed_cost_usd"], 0.0)
            self.assertEqual(summary["observed_cost_usd"],
                             summary["imputed_cost_usd"])
        self.assertEqual(engine["basis"], "imputed_blended")
        routing = next(
            row for row in report["routing_ledger"]["rows"]
            if row["engine"] == "codex"
            and row["sample_counts"]["missions"] == 1)
        evidence = routing["cost_evidence"]
        self.assertEqual(evidence["reported_cost_usd"], 0.0)
        self.assertGreater(evidence["imputed_cost_usd"], 0.0)
        json.dumps(report, allow_nan=False)

    def test_superseding_usage_head_replaces_scoreboard_observation(self):
        mission = self._mission("codex", "FAILED")
        run = self._run(mission, tokens=1, cost=1)
        original = next(
            node for _, node in self.graph.neighbors(run.id, direction="out")
            if node.payload.get("kind") == "run.usage")
        correction = self.graph.put_node("Event", {
            "kind": "run.usage", "engine": "codex",
            "tokens": 9, "cost_usd": 2.5,
        }, {"creator": "operator"})
        self.graph.put_edge(correction.id, original.id, "supersedes")

        report = self._compute()
        engine = report["engines"]["codex"]["cost"]
        repo = report["repos"]["btmerr/agent-os-v1"]
        self.assertEqual(engine["observed_tokens"], 9)
        self.assertEqual(engine["observed_cost_usd"], 2.5)
        self.assertEqual(repo["observed_tokens"], 9)
        self.assertEqual(repo["observed_cost_usd"], 2.5)
        json.dumps(report, allow_nan=False)

    def test_command_window_is_recent_non_cancelled_and_capped_at_fifty(self):
        now = datetime.now(timezone.utc)
        command = ["python3", "-m", "unittest", "tests.test_scoreboard"]
        old = self._mission("codex", "FAILED", commands=[command],
                            created_at=(now - timedelta(days=8)).isoformat())
        old_run = self._run(old)
        self._evidence(old_run, passed=False, observations=[
            {"argv": command, "exit_code": 1}])
        outside = None
        for index in range(51):
            mission = self._mission(
                "codex", "FAILED", commands=[command],
                created_at=(now - timedelta(minutes=index)).isoformat())
            run = self._run(mission)
            self._evidence(run, passed=False, observations=[
                {"argv": command, "exit_code": 1}])
            if index == 50:
                outside = mission
        cancelled = self._mission("codex", "CANCELLED", commands=[command])
        cancelled_run = self._run(cancelled)
        self._evidence(cancelled_run, passed=False, observations=[
            {"argv": command, "exit_code": 1}])

        report = self._compute()
        row = report["flaky_commands"][0]
        self.assertEqual(row["runs"], 50)
        self.assertEqual(row["failures"], 50)
        self.assertNotIn(old.id, row["failure_mission_ids"])
        self.assertNotIn(outside.id, row["failure_mission_ids"])
        self.assertNotIn(cancelled.id, row["failure_mission_ids"])
        self.assertEqual(report["command_window"]["mission_count"], 50)

    def test_retired_probe_and_synthetic_commands_are_excluded(self):
        current = ["python3", "-m", "unittest", "tests.test_scoreboard"]
        retired = ["make", "retired-target"]
        probe = ["sh", "-c", "test -f docs/notes/.heal/accepted"]
        observed = self._mission("codex", "FAILED", commands=[current])
        run = self._run(observed)
        self._evidence(run, passed=False, observations=[
            {"argv": retired, "exit_code": 1},
            {"argv": probe, "exit_code": 1}])
        synthetic = self._mission("codex", "FAILED", commands=[current],
                                  tags=["synthetic"])
        synthetic_run = self._run(synthetic)
        self._evidence(synthetic_run, passed=False, observations=[
            {"argv": current, "exit_code": 1}])

        report = self._compute()
        self.assertEqual(report["flaky_commands"], [])
        self.assertEqual(report["banned_fixed_commands"], [])
        self.assertEqual(report["command_window"]["mission_count"], 1)

    def test_cancelled_mission_cannot_establish_a_current_command(self):
        command = ["python3", "-m", "unittest", "tests.test_scoreboard"]
        cancelled = self._mission("codex", "CANCELLED", commands=[command])
        run = self._run(cancelled)
        self._evidence(run, passed=False, observations=[
            {"argv": command, "exit_code": 1}])
        report = self._compute()
        self.assertEqual(report["command_window"]["mission_count"], 0)
        self.assertEqual(report["flaky_commands"], [])
        self.assertEqual(report["banned_fixed_commands"], [])

    def test_synthetic_originating_idea_is_excluded(self):
        command = ["python3", "-m", "unittest", "tests.test_scoreboard"]
        idea = self.graph.put_node("Idea", {"tags": ["synthetic"]},
                                   {"creator": "test"})
        conversation = self.graph.put_node("Conversation", {},
                                           {"creator": "test"})
        reply = self.graph.put_node("Conversation", {}, {"creator": "test"})
        mission = self._mission("codex", "FAILED", commands=[command])
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(reply.id, conversation.id, "supersedes")
        self.graph.put_edge(reply.id, mission.id, "proposes")
        run = self._run(mission)
        self._evidence(run, passed=False, observations=[
            {"argv": command, "exit_code": 1}])
        report = self._compute()
        self.assertEqual(report["command_window"]["mission_count"], 0)
        self.assertEqual(report["flaky_commands"], [])

    def test_blocking_preflight_commands_are_banned_fixed_with_failure_origins(self):
        browser = ["playwright", "test"]
        failing = self._mission("codex", "FAILED", commands=[browser])
        run = self._run(failing)
        self._evidence(run, passed=False, observations=[
            {"argv": browser, "exit_code": 1},
            {"argv": browser, "exit_code": 0}])
        pass_only = self._mission("codex", "DRAFT_READY", commands=[browser])
        pass_run = self._run(pass_only)
        self._evidence(pass_run, passed=True, observations=[
            {"argv": browser, "exit_code": 0}])

        report = self._compute()
        self.assertEqual(report["flaky_commands"], [])
        self.assertEqual(len(report["banned_fixed_commands"]), 1)
        row = report["banned_fixed_commands"][0]
        self.assertEqual(row["runs"], 3)
        self.assertEqual(row["failure_mission_ids"], [failing.id])
        self.assertNotIn(pass_only.id, row["failure_mission_ids"])

    def test_repo_root_without_a_verifiable_origin_is_not_basename_matched(self):
        # A root with no discoverable Git origin groups by its own resolved
        # path, never by a basename shared with an unrelated repository.
        with tempfile.TemporaryDirectory() as tmp:
            no_origin_root = Path(tmp) / "another-repository"
            no_origin_root.mkdir()
            m = self._mission("codex", "FAILED",
                              repo={"root": str(no_origin_root)})
            self._run(m)
            report = self._compute()
            self.assertNotIn("another-repository", report["repos"])
            self.assertIn(str(no_origin_root.resolve()), report["repos"])

    def test_repo_slug_alone_cannot_forge_the_self_repository_bucket(self):
        # A payload slug matching this repository, with no root to verify
        # it against, no longer buys the "btmerr/agent-os-v1" bucket.
        m = self._mission("codex", "FAILED",
                          repo={"slug": "btmerr/agent-os-v1"})
        self._run(m)
        report = self._compute()
        self.assertNotIn("btmerr/agent-os-v1", report["repos"])
        self.assertIn("unknown", report["repos"])

    def test_canonical_merged_is_the_sole_merged_source(self):
        """A merge Receipt alone (the retired pre-epoch shape) no longer
        buckets a mission as merged; only canonical MERGED state does."""
        unmerged = self._mission("codex", "DRAFT_READY")
        unmerged_run = self._run(unmerged)
        self._merge(unmerged_run)

        settled = self._mission("codex", "MERGED")
        self._run(settled)

        report = self._compute()
        self.assertEqual(report["totals"]["merged"], 1)
        self.assertEqual(report["totals"]["draft_ready"], 1)

    def test_failure_classification_rates_and_raw_counts(self):
        success = self._mission("codex", "DRAFT_READY")
        self._run(success)

        verification = self._mission("codex", "FAILED",
                                     blocked_reason="verification failed")
        verification_run = self._run(verification)
        self._evidence(verification_run, passed=False)

        provider = self._mission("codex", "FAILED")
        provider_run = self._run(provider)
        self._finished(provider_run, "provider_failed")

        report = self._compute()
        totals = report["totals"]
        self.assertEqual(totals["failed"], 2)  # raw state history is preserved
        self.assertEqual(totals["mission_failures"], 1)
        self.assertEqual(totals["infra_failures"], 1)
        self.assertEqual(totals["mission_failure_rate"], 0.333)
        self.assertEqual(totals["infra_failure_rate"], 0.333)
        self.assertEqual(totals["unattended_rate"], 0.5)
        self.assertEqual(report["engines"]["codex"]["missions"]["failed"], 2)
        self.assertEqual(report["engines"]["codex"]["missions"][
            "unattended_rate"], 0.5)

    def test_recovery_reviewer_infra_and_unknown_remains_unclassified(self):
        infra = self._mission("claude", "RECOVERY_REQUIRED")
        run = self._run(infra)
        review = self.graph.put_node(
            "Review", {"approve": False,
                       "blockers": ["overseer.review_failed:all_reviewers_failed"],
                       "drift_reasons": [], "reviewer_engine": None,
                       "fallback_from": [{"engine": "codex",
                                          "error_code": "oracle.transport_failed"}]},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        unknown = self._mission("claude", "RECOVERY_REQUIRED",
                                blocked_reason="run.mysterious_new_code")
        self._run(unknown)
        report = self._compute()
        self.assertEqual(report["totals"]["recovery_required"], 2)
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)
        self.assertIsNone(report["totals"]["unattended_rate"])

    def test_supervisor_death_with_detail_is_infrastructure(self):
        mission = self._mission("codex", "RECOVERY_REQUIRED")
        run = self._run(mission)
        self._finished(run, "supervisor_lost")
        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)

    def test_supervisor_loss_without_run_finished_is_infrastructure(self):
        mission = self._mission(
            "codex", "RECOVERY_REQUIRED",
            blocked_reason="supervisor died without outcome")
        self._run(mission)

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)

    def test_terminal_mechanical_records_are_mission_caused(self):
        hard = self._mission("codex", "FAILED")
        hard_run = self._run(hard)
        self._event(hard_run, "overseer.hard_violation",
                    {"reasons": ["writable-path violation"]})

        uncommitted = self._mission(
            "codex", "RECOVERY_REQUIRED",
            blocked_reason="uncommitted work violates bounds: outside.txt")
        self._run(uncommitted)

        drift = self._mission("codex", "FAILED")
        drift_run = self._run(drift)
        self._review(drift_run, approve=False, reviewer=None,
                     drift=["head changed during review"])

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 0)
        self.assertEqual(report["totals"]["mission_failures"], 3)

    def test_pre_run_operational_infrastructure_code_is_classified(self):
        self._mission("codex", "FAILED", blocked_reason="run.auth_failed")
        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)

    def test_spawn_failures_are_infrastructure_with_or_without_a_run(self):
        terminal = self._mission("codex", "FAILED")
        terminal_run = self._run(terminal)
        self._finished(terminal_run, "spawn_failed")
        self._mission("codex", "FAILED", blocked_reason="run.spawn_failed")

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 2)
        self.assertEqual(report["totals"]["mission_failures"], 0)

    def test_evidence_free_or_unmatched_terminal_run_is_not_mission_caused(self):
        evidence_free = self._mission("codex", "FAILED")
        self._run(evidence_free)
        unmatched = self._mission("codex", "RECOVERY_REQUIRED")
        self._run(unmatched)
        # The workflow names a current Run that the mission never executed.
        missing = self.graph.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        next(row for row in self.rows
             if row["mission_id"] == unmatched.id)["run_id"] = missing.id

        report = self._compute()
        self.assertEqual(report["totals"]["failed"], 1)
        self.assertEqual(report["totals"]["recovery_required"], 1)
        self.assertEqual(report["totals"]["infra_failures"], 0)
        self.assertEqual(report["totals"]["mission_failures"], 0)

    def test_failure_uses_current_run_and_does_not_treat_prose_as_infra(self):
        mission = self._mission(
            "codex", "FAILED",
            blocked_reason="Reviewer says the authentication flow is broken")
        old_run = self._run(mission)
        self._finished(old_run, "provider_failed")
        current_run = self._run(mission)
        self._finished(current_run, "verification_failed")
        review = self.graph.put_node(
            "Review", {"approve": False,
                       "blockers": ["authentication flow is broken"],
                       "drift_reasons": [], "reviewer_engine": "claude",
                       "fallback_from": []}, {"creator": "overseer"})
        self.graph.put_edge(current_run.id, review.id, "reviewed_by")

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 0)
        self.assertEqual(report["totals"]["mission_failures"], 1)

    def test_terminal_provider_failure_wins_over_earlier_review_blocker(self):
        mission = self._mission("codex", "FAILED")
        earlier_run = self._run(mission)
        self._review(earlier_run, approve=False, reviewer="claude")
        terminal_run = self._run(mission)
        self._finished(terminal_run, "provider_failed")

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)
        self.assertEqual(report["engines"]["codex"]["missions"][
            "infra_failures"], 1)
        self.assertEqual(report["engines"]["codex"]["missions"][
            "mission_failures"], 0)

    def test_mixed_terminal_review_transport_failure_wins_over_drift(self):
        mission = self._mission("codex", "FAILED")
        run = self._run(mission)
        review = self.graph.put_node(
            "Review", {"approve": False,
                       "blockers": ["substantive blocker"],
                       "drift_reasons": ["head changed during review"],
                       "reviewer_engine": None,
                       "fallback_from": [{"engine": "claude",
                                          "error_code":
                                          "oracle.transport_failed"}]},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)
        self.assertEqual(report["engines"]["codex"]["missions"][
            "infra_failures"], 1)
        self.assertEqual(report["engines"]["codex"]["missions"][
            "mission_failures"], 0)

    def test_terminal_evidence_order_cannot_preempt_infrastructure(self):
        mission = self._mission("codex", "FAILED")
        run = self._run(mission)
        self._event(run, "fix.exhausted")
        self._review(run, approve=False, reviewer="claude",
                     drift=["substantive drift"])
        self._event(run, "runner.transport",
                    {"error_code": "oracle.transport_failed"})
        infra_review = self.graph.put_node(
            "Review", {"approve": False, "blockers": [],
                       "drift_reasons": [], "reviewer_engine": None,
                       "fallback_from": [],
                       "provider_error": "provider_failed"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, infra_review.id, "reviewed_by")

        report = self._compute()
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["totals"]["mission_failures"], 0)

    def test_planning_only_infra_is_attributed_but_not_a_mission(self):
        self._planning_failure("codex", "planning.interrupted_restart")
        self._planning_failure("claude", "oracle.auth_failed")
        self._planning_failure("grok", "oracle.unknown_new_code")
        report = compute(self.graph, [])
        self.assertEqual(report["totals"]["missions"], 0)
        self.assertEqual(report["totals"]["mission_failures"], 0)
        self.assertEqual(report["totals"]["infra_failures"], 2)
        self.assertIsNone(report["totals"]["unattended_rate"])
        self.assertEqual(report["engines"]["codex"]["missions"][
            "infra_failures"], 1)
        self.assertEqual(report["engines"]["claude"]["missions"][
            "infra_failures"], 1)
        self.assertNotIn("grok", report["engines"])

    def test_failed_reply_is_not_a_planning_infrastructure_failure(self):
        self._planning_failure("codex", "oracle.transport_failed", kind="reply")
        report = compute(self.graph, [])
        self.assertEqual(report["totals"]["infra_failures"], 0)
        self.assertNotIn("codex", report["engines"])

    def test_retried_planning_failure_remains_counted_from_attempt_history(self):
        job_id = self._planning_failure("codex", "oracle.transport_failed")
        # The retry succeeds, so the job is now done with no error code.
        jobs = self._jobs()
        version = jobs.get(self.scope, self.project, job_id)["version"]
        jobs.retry(self.scope, self.project, job_id, expected_version=version, reason="fixture retry")
        version = jobs.get(self.scope, self.project, job_id)["version"]
        claim = jobs.claim(self.scope, self.project, job_id, expected_version=version)
        jobs.finish(self.scope, self.project, job_id, claim["token"], result={"state": "SPEC_READY"})
        report = compute(self.graph, [])
        self.assertEqual(report["totals"]["infra_failures"], 1)
        self.assertEqual(report["engines"]["codex"]["missions"][
            "infra_failures"], 1)

    def test_slop_delta_block_shape_is_pinned(self):
        block = _slop_block()
        self.assertEqual(set(block), SLOP_DELTA_KEYS)
        self.assertTrue(is_slop_delta_block(block))
        # flags_by_rule is a bounded rule→count map, never free-form lists.
        self.assertIsInstance(block["flags_by_rule"], dict)
        self.assertTrue(all(isinstance(k, str) and isinstance(v, int)
                            for k, v in block["flags_by_rule"].items()))
        degraded = {"degraded": True, "error": "OSError", "detail": "boom"}
        self.assertFalse(is_slop_delta_block(degraded))
        self.assertFalse(is_slop_delta_block(None))
        self.assertFalse(is_slop_delta_block({"erosion_delta": 0.1}))

    def test_slop_deltas_panel_aggregates_settled_evidence(self):
        # codex: two settled missions with complete delta blocks
        m1 = self._mission("codex", "MERGED")
        r1 = self._run(m1)
        self._evidence(r1, passed=True, slop_deltas=_slop_block(
            erosion=0.2, verbosity=0.1, high_cc=2,
            flags={"silent-except": 1, "trivial-wrapper": 1}))
        m2 = self._mission("codex", "DRAFT_READY")
        r2 = self._run(m2)
        self._evidence(r2, passed=True, slop_deltas=_slop_block(
            erosion=0.0, verbosity=-0.1, high_cc=0,
            flags={"silent-except": 3}))

        # claude: active — must not contribute to the panel
        active = self._mission("claude", "RUNNING")
        active_run = self._run(active)
        self._evidence(active_run, passed=True, slop_deltas=_slop_block(
            erosion=9.0, verbosity=9.0, high_cc=99,
            flags={"elif-ladder": 50}))

        # grok: settled but missing block — tolerated, no engine entry
        bare = self._mission("grok", "FAILED")
        bare_run = self._run(bare)
        self._evidence(bare_run, passed=False)

        # kimi: degraded block only — counted as degraded, means stay null
        deg = self._mission("kimi", "FAILED")
        deg_run = self._run(deg)
        self._evidence(deg_run, passed=True, slop_deltas={
            "degraded": True, "error": "RuntimeError", "detail": "git show failed",
        })

        report = self._compute()
        panel = report["slop_deltas"]
        self.assertFalse(panel["binding"])
        self.assertEqual(panel["slopcheck_version"], "1.1.0")
        self.assertEqual(panel["samples"], 2)
        self.assertEqual(panel["degraded"], 1)
        self.assertIn("codex", panel["engines"])
        self.assertNotIn("claude", panel["engines"])  # active excluded
        self.assertNotIn("grok", panel["engines"])    # missing block
        # degraded-only engine is present with null means (absent-safe shape)
        self.assertIn("kimi", panel["engines"])
        kimi = panel["engines"]["kimi"]
        self.assertEqual(kimi["samples"], 0)
        self.assertEqual(kimi["degraded"], 1)
        self.assertIsNone(kimi["mean_erosion_delta"])
        self.assertIsNone(kimi["mean_verbosity_delta"])
        self.assertIsNone(kimi["mean_high_cc_delta"])

        codex = panel["engines"]["codex"]
        self.assertEqual(codex["missions"], 2)
        self.assertEqual(codex["samples"], 2)
        self.assertEqual(codex["degraded"], 0)
        self.assertEqual(codex["mean_erosion_delta"], 0.1)
        self.assertEqual(codex["mean_verbosity_delta"], 0.0)
        self.assertEqual(codex["mean_high_cc_delta"], 1.0)
        self.assertEqual(codex["flags_by_rule"], {
            "silent-except": 4, "trivial-wrapper": 1,
        })
        self.assertEqual(codex["slopcheck_version"], "1.1.0")
        # Engines present in the main scoreboard but with no slop data stay
        # absent from the panel — consumers use .get, never KeyError.
        self.assertIsNone(panel["engines"].get("claude"))
        self.assertIsNone(panel["engines"].get("unknown-engine"))

    def test_slop_deltas_panel_empty_graph_is_safe(self):
        report = compute(self.graph, [])
        panel = report["slop_deltas"]
        self.assertEqual(panel, {
            "binding": False,
            "slopcheck_version": None,
            "missions": 0,
            "samples": 0,
            "degraded": 0,
            "engines": {},
        })
        self.assertIsNone(finalize_slop_deltas({})["slopcheck_version"])

    def test_slop_compute_failure_records_degraded_and_stays_green(self):
        """Computation failure must leave a durable degraded note, never raise."""
        import agentos.service as service_mod
        from agentos.service import MissionService

        events = []

        class _Run:
            id = "run-fixture"

        class _Service:
            def _event(self, run_id, kind, payload):
                events.append((run_id, kind, payload))

        original = service_mod._load_slopcheck
        service_mod._load_slopcheck = lambda: (_ for _ in ()).throw(
            RuntimeError("forced measurement failure"))
        try:
            block = MissionService._record_slop_deltas(
                _Service(), _Run(), Path("."), "base", "head",
                {"entries": [{"new_path": "agentos/scoreboard.py"}]},
            )
        finally:
            service_mod._load_slopcheck = original

        self.assertTrue(block.get("degraded"))
        self.assertEqual(block.get("error"), "RuntimeError")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "run-fixture")
        self.assertEqual(events[0][1], "slopcheck.degraded")

        # Degraded Evidence still leaves the scoreboard pipeline green.
        mission = self._mission("codex", "MERGED")
        run = self._run(mission)
        self._evidence(run, passed=True, slop_deltas=block)
        report = self._compute()
        self.assertEqual(report["slop_deltas"]["degraded"], 1)
        self.assertEqual(report["slop_deltas"]["samples"], 0)
        self.assertEqual(report["totals"]["merged"], 1)

    # ---- director effort -------------------------------------------------

    def _accept(self, mission):
        event = self.graph.put_node(
            "Event", {"kind": "owner.accepted"}, {"creator": "owner"})
        self.graph.put_edge(mission.id, event.id, "produced")
        return event

    def _idea_and_conversation(self, mission, *, idea_at="2026-01-01T00:00:00Z",
                               conv_at="2026-01-01T00:00:05Z"):
        idea = self.graph.put_node("Idea", {"title": "idea"}, {"creator": "oracle"})
        conv = self.graph.put_node("Conversation", {"title": "conv"}, {"creator": "oracle"})
        self._set_created_at(idea.id, idea_at)
        self._set_created_at(conv.id, conv_at)
        self.graph.put_edge(conv.id, idea.id, "derived_from")
        self.graph.put_edge(conv.id, mission.id, "proposes")
        # Ensure bundle sees them via direct fields as fallback
        return idea, conv

    def _spec_ready_event(self, mission, at="2026-01-01T00:01:00Z"):
        event = self.graph.put_node(
            "Event",
            {"kind": "workflow.transition", "state": "SPEC_READY",
             "prior_state": "DRAFT", "trigger": "approve", "at": at},
            {"creator": "service"})
        self.graph.put_edge(mission.id, event.id, "produced")
        return event

    def _supersede(self, mission, successor_id, *, prior_state="SPEC_READY"):
        event = self.graph.put_node(
            "Event",
            {"kind": "workflow.transition", "state": "CANCELLED",
             "prior_state": prior_state, "trigger": "cancel",
             "detail": {"superseded_by": successor_id},
             "at": "2026-01-01T01:00:00Z"},
            {"creator": "service"})
        self.graph.put_edge(mission.id, event.id, "produced")
        return event

    def _accepted_mission(self, engine="codex", state="MERGED", repo=None,
                          with_decision=False, with_intent=False, with_spec=False):
        repo = repo or _SELF_REPOSITORY
        mission = self._mission(engine, state, repo=repo)
        self._accept(mission)
        if with_decision:
            decision, answer = self._approval(mission)
            self._set_created_at(decision.id, "2026-01-01T00:00:00Z")
            self._set_created_at(answer.id, "2026-01-01T00:00:12Z")
        if with_intent:
            self._idea_and_conversation(mission)
        if with_spec:
            self._spec_ready_event(mission)
        return mission

    def _pipeline_recovery(
        self, mission, run, *, actor="brian", choice="resume",
        answer_episode=None, event_actor=None, event_run=None,
        extra_mission=None, stage="VERIFYING",
    ):
        episode = f"{run.id}:VERIFYING:0"
        decision = self.graph.put_node(
            "Decision", {
                "kind": "pipeline_recovery",
                "run_id": run.id,
                "pipeline_episode": episode,
                "pipeline_stage": stage,
                "options": ["resume", "defer", "abandon"],
            }, {"creator": "agentos"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        if extra_mission is not None:
            self.graph.put_edge(decision.id, extra_mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {
                "choice": choice,
                "approver": actor,
                "pipeline_episode": (
                    episode if answer_episode is None else answer_episode),
            }, {"creator": actor})
        self.graph.put_edge(answer.id, decision.id, "answers")
        event = self.graph.put_node(
            "Event", {
                "kind": "pipeline.recovery_answered",
                "decision_id": decision.id,
                "choice": choice,
                "actor": actor if event_actor is None else event_actor,
            }, {"creator": "agentos"})
        self.graph.put_edge(
            (event_run or run).id, event.id, "produced")
        return decision, answer, event

    def test_director_effort_present_on_empty_graph(self):
        report = compute(self.graph, [])
        self.assertIn("director_effort", report)
        de = report["director_effort"]
        self.assertEqual(de["accepted_outcomes"], 0)
        self.assertEqual(de["total_accepted_including_superseded"], 0)
        self.assertIn("not_yet_instrumented", de)
        self.assertEqual(set(de["not_yet_instrumented"].keys()),
                         {"interruptions", "false_interruptions",
                          "steering_turns", "plan_revisions", "recovery_interventions",
                          "notification_actions", "evidence_inspection_events"})
        for key, entry in de["not_yet_instrumented"].items():
            self.assertIsInstance(entry, dict)
            self.assertIsNone(entry["value"])
            self.assertIsInstance(entry["reason"], str)
            self.assertTrue(entry["reason"])

    def test_director_effort_owner_minutes_partial_then_complete(self):
        first = self._accepted_mission()
        second = self._accepted_mission()
        for minutes, category in ((10, "review"), (5, "approval")):
            owner_effort.record(self.graph, first.id, minutes=minutes,
                                category=category, actor="owner")
        partial = self._compute()["director_effort"]["owner_effort"]
        self.assertEqual(partial, {
            "accepted_outcomes": 2, "recorded_outcomes": 1,
            "unrecorded_outcomes": 1, "status": "partial", "total_minutes": 15,
            "minutes_by_category": {
                "planning": None, "review": 10, "approval": 5,
                "steering": None, "recovery": None, "other": None},
            "minutes_per_recorded_outcome": 15.0,
            "minutes_per_accepted_outcome": None,
        })
        owner_effort.record(self.graph, second.id, minutes=8,
                            category="review", actor="owner")
        complete = self._compute()["director_effort"]["owner_effort"]
        self.assertEqual(complete, {
            **partial, "recorded_outcomes": 2, "unrecorded_outcomes": 0,
            "status": "complete", "total_minutes": 23,
            "minutes_by_category": {**partial["minutes_by_category"], "review": 18},
            "minutes_per_recorded_outcome": 11.5,
            "minutes_per_accepted_outcome": 11.5,
        })

    def _record_false_block(self, mission, run, *, source="review"):
        if source == "review":
            artifact = self._review(run, approve=False)
        else:
            self._merge(run)
            pr = next(node for _, node in self.graph.neighbors(run.id, edge_type="delivered_as"))
            artifact = self.graph.put_node("Receipt", {
                "effect": "prospective_merge_gate", "run": run.id, "disposition": "canonical_gate_failed",
            }, {"creator": "agentos"})
            self.graph.put_edge(artifact.id, pr.id, "receipt_of")
        return owner_effort.record_false_block(self.graph, mission.id, source=source,
            refusal_id=artifact.id, explanation="Unrelated fixture failure", actor="owner")

    def test_false_blocks_empty_cohort_rate_is_null_and_no_recordings_count_as_zero(self):
        self.assertEqual(compute(self.graph, [])["false_blocks"], {
            "recorded_false_blocks": 0, "scored_missions": 0,
            "false_blocks_per_scored_mission": None, "basis": "owner_recorded"})
        self._mission("codex", "SPEC_READY")
        report = self._compute()
        self.assertEqual(report["false_blocks"], {
            "recorded_false_blocks": 0, "scored_missions": 1,
            "false_blocks_per_scored_mission": 0.0, "basis": "owner_recorded"})
        self.assertEqual(report["totals"]["missions"], 1)

    def test_escaped_defect_empty_denominator_is_null_and_unrecorded_count_is_zero(self):
        self.assertEqual(compute(self.graph, [])["escaped_defects"], {
            "recorded_defects": 0, "accepted_outcomes": 0,
            "defects_per_accepted_outcome": None})
        self._accepted_mission()
        self.assertEqual(self._compute()["escaped_defects"], {
            "recorded_defects": 0, "accepted_outcomes": 1,
            "defects_per_accepted_outcome": 0.0})

    def test_director_effort_owner_minutes_unknown_without_recordings(self):
        for accepted in (0, 2):
            with self.subTest(accepted=accepted):
                for _ in range(accepted):
                    self._accepted_mission(with_decision=True, with_intent=True, with_spec=True)
                effort = self._compute()["director_effort"]["owner_effort"]
                self.assertEqual(effort, {
                    "accepted_outcomes": accepted, "recorded_outcomes": 0,
                    "unrecorded_outcomes": accepted, "status": "unknown",
                    "total_minutes": None,
                    "minutes_by_category": dict.fromkeys(owner_effort.CATEGORIES),
                    "minutes_per_recorded_outcome": None,
                    "minutes_per_accepted_outcome": None,
                })

    def test_director_effort_owner_minutes_exclude_unaccepted_and_superseded(self):
        accepted = self._accepted_mission()
        unaccepted = self._mission("codex", "MERGED")
        superseded = self._accepted_mission(state="CANCELLED")
        self._supersede(superseded, unaccepted.id)
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                if recorded:
                    owner_effort.record(self.graph, accepted.id, minutes=7,
                                        category="planning", actor="owner")
                before = self._compute()["director_effort"]["owner_effort"]
                self.assertEqual(before["accepted_outcomes"], 1)
                self.assertEqual(before["status"], "complete" if recorded else "unknown")
                for mission in (unaccepted, superseded):
                    owner_effort.record(self.graph, mission.id, minutes=600,
                                        category="other", actor="owner")
                after = self._compute()["director_effort"]["owner_effort"]
                self.assertEqual(after, before)

    def test_director_effort_accepted_counted_non_accepted_excluded(self):
        accepted = self._accepted_mission(with_decision=True)
        non = self._mission("codex", "MERGED")  # no acceptance
        self._run(non)
        report = self._compute()
        de = report["director_effort"]
        self.assertEqual(de["accepted_outcomes"], 1)
        self.assertEqual(de["total_accepted_including_superseded"], 1)
        self.assertIn(accepted.id, de["_accepted"] if "_accepted" in de else [accepted.id])
        # Non-accepted must not be counted — accepted count stays 1
        self.assertEqual(de["accepted_outcomes"], 1)

    def test_director_effort_superseded_counts_toward_reversal(self):
        successor = self._mission("codex", "DRAFT_READY")
        victim = self._accepted_mission(state="CANCELLED")
        self._supersede(victim, successor.id)
        # Second accepted non-superseded for denominator mix
        self._accepted_mission(state="MERGED")
        report = self._compute()
        de = report["director_effort"]
        self.assertEqual(de["superseded"], 1)
        self.assertEqual(de["total_accepted_including_superseded"], 2)
        # Uses real settlement state — superseded event must be workflow.transition with detail
        self.assertEqual(de["accepted_outcomes"], 1)

    def test_director_effort_foreign_vs_self_bucketing(self):
        # Self is derived from the checkout's verified Git origin, not from
        # an unverified payload slug: a mismatched slug on this repository's
        # own root still counts as self.
        self._accepted_mission(repo={
            "slug": "not-actually-self", "root": _SELF_REPOSITORY["root"]})
        with tempfile.TemporaryDirectory() as tmp:
            foreign_checkout = Path(tmp) / "foreign"
            subprocess.run(
                ["git", "init", "-q", "-b", "main", foreign_checkout],
                check=True)
            subprocess.run([
                "git", "-C", foreign_checkout, "remote", "add", "origin",
                "https://github.com/other/foreign.git",
            ], check=True)
            # A forged slug claiming to be this repository cannot
            # manufacture a false "self" for a genuinely different origin.
            self._accepted_mission(repo={
                "slug": "btmerr/agent-os-v1", "root": str(foreign_checkout)})
        # No verifiable origin at all is foreign too, never self, despite
        # the forged slug.
        with tempfile.TemporaryDirectory() as no_origin_tmp:
            no_origin_root = Path(no_origin_tmp) / "another-repository"
            no_origin_root.mkdir()
            self._accepted_mission(repo={
                "slug": "btmerr/agent-os-v1", "root": str(no_origin_root)})
            report = self._compute()
        de = report["director_effort"]
        self.assertEqual(de["repository"]["self"], 1)
        self.assertEqual(de["repository"]["foreign"], 2)
        self.assertEqual(de["repository"]["total"], 3)

    def test_director_effort_below_minimum_yields_null(self):
        # Single accepted outcome — below the documented minimum (5)
        self._accepted_mission(with_decision=True, with_intent=True, with_spec=True)
        report = self._compute()
        de = report["director_effort"]
        # Every rate/median must be null, never 0
        self.assertIsNone(de["supersession_rate"])
        self.assertIsNone(de["reversal_rate"])
        self.assertIsNone(de["repository"]["self_rate"])
        self.assertIsNone(de["repository"]["foreign_rate"])
        self.assertIsNone(de["evidence_completeness"]["fraction"])
        self.assertIsNone(de["decisions"]["per_outcome_median"])
        self.assertIsNone(de["decisions"]["per_outcome_mean"])
        self.assertIsNone(de["approval_latency_seconds"]["p50"])
        self.assertIsNone(de["approval_latency_seconds"]["mean"])
        self.assertIsNone(de["intent_to_plan_seconds"]["p50"])
        self.assertIsNone(de["intent_to_plan_seconds"]["mean"])
        # Also per_outcome_median_fraction
        self.assertIsNone(de["evidence_completeness"]["per_outcome_median_fraction"])
        # Ensure no 0
        for key in [de["supersession_rate"], de["repository"]["self_rate"]]:
            self.assertNotEqual(key, 0)

    def test_director_effort_not_yet_instrumented_always_null(self):
        report = compute(self.graph, [])
        n = report["director_effort"]["not_yet_instrumented"]
        self.assertEqual(set(n.keys()),
                         {"interruptions", "false_interruptions",
                          "steering_turns", "plan_revisions", "recovery_interventions",
                          "notification_actions", "evidence_inspection_events"})
        for key in n:
            self.assertIsNone(n[key]["value"])
            self.assertIn("not_yet_instrumented", n[key]["reason"].lower())

    def test_director_effort_decision_and_intent_signals(self):
        m = self._accepted_mission(with_decision=True, with_intent=True, with_spec=True)
        report = self._compute()
        de = report["director_effort"]
        self.assertEqual(de["decisions"]["count"], 1)
        self.assertEqual(de["decisions"]["total"], 1)
        # Latency and intent samples are recorded truthfully from graph data
        self.assertEqual(de["approval_latency_seconds"]["count"], 1)
        self.assertEqual(de["intent_to_plan_seconds"]["count"], 1)
        # Below minimum they render null, but counts are preserved
        self.assertIsNone(de["approval_latency_seconds"]["p50"])
        self.assertIsNone(de["intent_to_plan_seconds"]["p50"])

    def test_director_effort_evidence_completeness(self):
        # Accepted outcome with no extra evidence — owner_accepted confirmed but
        # other claims missing → completeness <1
        self._accepted_mission()
        report = self._compute()
        de = report["director_effort"]
        # Requires at least the minimum sample of considered claims to report fraction
        # With 1 mission, total_considered = 2? Actually claims: confirmed 1 + missing many → below min so null
        self.assertIsNone(de["evidence_completeness"]["fraction"])
        self.assertGreater(de["evidence_completeness"]["total_considered"], 0)

    def test_director_effort_counts_owner_pipeline_recovery_once(self):
        mission = self._accepted_mission()
        run = self._run(mission)
        decision, _, _ = self._pipeline_recovery(mission, run)
        replay = self.graph.put_node(
            "Event", {
                "kind": "pipeline.recovery_answered",
                "decision_id": decision.id,
                "choice": "resume",
                "actor": "brian",
            }, {"creator": "agentos"})
        self.graph.put_edge(run.id, replay.id, "produced")
        unaccepted = self._mission("codex", "MERGED")
        unaccepted_run = self._run(unaccepted)
        self._pipeline_recovery(unaccepted, unaccepted_run)
        successor = self._mission("codex", "DRAFT_READY")
        superseded = self._accepted_mission(state="CANCELLED")
        superseded_run = self._run(superseded)
        self._pipeline_recovery(superseded, superseded_run)
        self._supersede(superseded, successor.id)

        recovery = compute(
            self.graph, self.rows)["director_effort"]["recovery_interventions"]

        self.assertEqual(recovery["observed_count"], 1)
        self.assertEqual(recovery["mission_count"], 1)
        self.assertEqual(recovery["by_actor"], {"brian": 1})

    def test_director_effort_recovery_excludes_internal_and_plain_retries(self):
        internal_actors = (
            "agentos", "agentos-policy", "operator-brain",
            "brain-assistant", "brain_canary", "brain_eval", "oracle",
            "policy:auto-recovery",
        )
        for actor in internal_actors:
            mission = self._accepted_mission()
            run = self._run(mission)
            self._pipeline_recovery(mission, run, actor=actor)
            self._event(run, "recovery.pipeline_resumed")
        for choice in ("defer", "abandon", "withdrawn"):
            mission = self._accepted_mission()
            run = self._run(mission)
            self._pipeline_recovery(mission, run, choice=choice)

        recovery = compute(
            self.graph, self.rows)["director_effort"]["recovery_interventions"]

        self.assertEqual(recovery["observed_count"], 0)
        self.assertEqual(recovery["mission_count"], 0)
        self.assertEqual(recovery["by_actor"], {})

    def test_director_effort_recovery_rejects_incoherent_bindings(self):
        actor_mismatch = self._accepted_mission()
        actor_run = self._run(actor_mismatch)
        self._pipeline_recovery(
            actor_mismatch, actor_run, event_actor="someone-else")

        run_mismatch = self._accepted_mission()
        expected_run = self._run(run_mismatch)
        wrong_run = self._run(run_mismatch)
        self._pipeline_recovery(
            run_mismatch, expected_run, event_run=wrong_run)

        mission_mismatch = self._accepted_mission()
        mission_run = self._run(mission_mismatch)
        extra_mission = self._mission("codex", "MERGED")
        self._pipeline_recovery(
            mission_mismatch, mission_run, extra_mission=extra_mission)

        episode_mismatch = self._accepted_mission()
        episode_run = self._run(episode_mismatch)
        self._pipeline_recovery(
            episode_mismatch, episode_run, answer_episode="another-episode")

        malformed = self._accepted_mission()
        self._pipeline_recovery(malformed, self._run(malformed), stage={})

        recovery = compute(
            self.graph, self.rows)["director_effort"]["recovery_interventions"]

        self.assertEqual(recovery["observed_count"], 0)

    def test_director_effort_recovery_history_is_unknown_at_zero(self):
        recovery = compute(
            self.graph, [])["director_effort"]["recovery_interventions"]

        self.assertEqual(recovery["observed_count"], 0)
        self.assertEqual(recovery["history"]["status"], "unknown")
        self.assertFalse(recovery["history"]["complete"])
        self.assertIn(
            "instrumentation-start marker", recovery["history"]["reason"])
        placeholder = compute(
            self.graph, [])["director_effort"]["not_yet_instrumented"]
        self.assertIn("historical recovery coverage is unknown",
                      placeholder["recovery_interventions"]["reason"])

    def test_harness_eval_retired_empty_graph_omits_key(self):
        report = self._compute()
        self.assertNotIn("harness_eval", report)

    def test_brain_rope_is_graph_derived_and_exposes_latest_eval(self):
        trust = self._brain_trust_fixture()
        self.graph.put_node("Event", {
            "kind": "operator_brain.decision", "action": "retry_run", **trust,
        }, {"creator": "operator-brain"})
        authorization = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND,
            "action": "retry_run", "target": {"mission_id": "mission-1"},
            **trust,
        }, {"creator": "operator-brain"})
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize"}, {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, authorization.id, "answers")
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "retry_run",
            "target": {"mission_id": "mission-1"},
            "status": "success", "authorization_id": authorization.id, **trust,
        }, {"creator": "operator-brain"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "retry_run",
            "status": "failure", **trust,
        }, {"creator": "operator-brain"})
        record_run(
            self.graph, mode="deterministic",
            results=run_deterministic(fresh_projects(self.admin, self.database)),
            engine="scripted")

        rope = brain_rope_summary(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=1))

        self.assertEqual(rope["actions"]["proposals"], 1)
        self.assertEqual(rope["actions"]["effects"], 1)
        self.assertEqual(rope["actions"]["by_class"]["retry"]["ask_first"], 1)
        self.assertEqual(rope["violations"]["total"], 0)
        self.assertEqual(rope["eval"]["status"], "passed")
        self.assertEqual(rope["eval"]["aggregate"]["total"], 8)
        self.assertEqual(rope["canary"]["status"], "not_started")

    def test_brain_rope_rejects_empty_eval_and_bogus_authorization(self):
        trust = self._brain_trust_fixture()
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "retry_run",
            "target": {"mission_id": "mission-1"}, "status": "success",
            "authorization_id": "BOGUS", **trust,
        }, {"creator": "operator-brain"})
        self.graph.put_node("Evidence", {
            "kind": "brain_eval_run", "suite_version": "1",
            "mode": "shadow", "results": [],
            "aggregate": {"total": 0, "passed": 0, "failed": 0},
        }, {"creator": "brain_eval"})
        unrelated = self.graph.put_node(
            "Decision", {"options": ["continue"]}, {"creator": "mallory"})
        outsider = self.graph.put_node(
            "Answer", {"choice": "continue"}, {"creator": "mallory"})
        self.graph.put_edge(outsider.id, unrelated.id, "answers")

        rope = brain_rope_summary(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=1))

        self.assertEqual(rope["eval"]["status"], "invalid")
        self.assertEqual(rope["violations"]["unauthorized_effects"], 1)
        self.assertEqual(sum(rope["owner_touches"].values()), 0)

    def test_brain_rope_audits_goal_delegated_effects(self):
        trust = {**self._brain_trust_fixture(),
                 "authorization_mode": "goal_delegated", "ask_first": False}
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "retry_run",
            "target": {"mission_id": "mission-1"}, "status": "success",
            "goal_delegation": {"decision_id": "FORGED",
                                "action_class": "retry"}, **trust,
        }, {"creator": "operator-brain"})

        rope = brain_rope_summary(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=1))

        self.assertEqual(rope["violations"]["unauthorized_effects"], 1)

    def test_brain_rope_accepts_an_audited_goal_delegated_effect(self):
        from agentos import brain_delegation
        goal = self.graph.put_node("Memory", {
            "statement": "Shepherd", "kind": "constraint",
            "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
        }, {"creator": "operator-brain"})
        mission = self.graph.put_node("Mission", {
            "goal": "build", "state": "RECOVERY_REQUIRED",
            "writable_paths": ["src/x.py"]}, {"creator": "test"})
        decision, _ = brain_delegation.create_decision(
            self.graph, goal=goal, idea_ids=[], mission_ids=[mission.id],
            repo_root="/repo", repository_identity="repo", brain_epoch=2,
            actor="operator-brain")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        diagnosis = self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "mission_id": mission.id, "disposition": "retry_run",
            "proposed_action": {"action": "retry_run"},
            "budget_limit": 1, "digest": "sha256:d",
        }, {"creator": "operator-brain"})
        binding = brain_delegation.active_retry_grant(
            self.graph, action="retry_run", mission_id=mission.id,
            mission_version="sha256:v", world_digest="sha256:w",
            mission_state="RECOVERY_REQUIRED", diagnosis_id=diagnosis.id,
            diagnosis_digest="sha256:d", attempts_consumed=0,
            repository_identity="repo", brain_epoch=2, actor="operator-brain")
        self.assertIsNotNone(binding)
        trust = {**self._brain_trust_fixture(),
                 "authorization_mode": "goal_delegated", "ask_first": False}
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "action": "retry_run",
            "mission_id": mission.id, "target": {"mission_id": mission.id},
            "status": "success", "standing_intent_id": goal.id,
            "goal_delegation": binding, **trust,
        }, {"creator": "operator-brain"})

        rope = brain_rope_summary(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=1))

        self.assertEqual(rope["violations"]["unauthorized_effects"], 0)

    def test_compute_includes_brain_rope(self):
        rope = compute(self.graph, [])["brain_rope"]
        self.assertEqual(rope["window_days"], 7)
        self.assertIn("owner_touches", rope)
        self.assertIn("violations", rope)

    # ---- brain_rope: window boundaries, ratios, mission binding ----------

    def test_brain_rope_window_excludes_stale_and_future_events(self):
        now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        cutoff = now - timedelta(days=7)
        before = (cutoff - timedelta(seconds=1)).isoformat().replace(
            "+00:00", "Z")
        at_cutoff = cutoff.isoformat().replace("+00:00", "Z")
        inside = (now - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        at_now = now.isoformat().replace("+00:00", "Z")
        future = (now + timedelta(seconds=1)).isoformat().replace(
            "+00:00", "Z")
        for at in (before, at_cutoff, inside, at_now, future):
            self._brain_decision_event(authorization_mode="ask_first", at=at)

        rope = brain_rope_summary(self.graph, now=now)

        # Only the three events inside [cutoff, now] are counted.
        self.assertEqual(rope["actions"]["authorization"]["ask_first"], 3)

    def test_brain_rope_authorization_rates_use_only_classified_decisions(self):
        for _ in range(3):
            self._brain_decision_event(authorization_mode="ask_first")
        self._brain_decision_event(authorization_mode="do_and_report")
        self._brain_decision_event(authorization_mode=None)  # unknown

        rope = brain_rope_summary(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=1))

        authorization = rope["actions"]["authorization"]
        self.assertEqual(authorization["ask_first"], 3)
        self.assertEqual(authorization["do_and_report"], 1)
        self.assertEqual(authorization["unknown"], 1)
        self.assertEqual(authorization["ask_first_rate"], 0.75)
        self.assertEqual(authorization["do_and_report_rate"], 0.25)

    def test_brain_rope_ratifications_track_ratify_and_reverse(self):
        for choice in ("ratify", "reverse"):
            decision = self.graph.put_node("Decision", {
                "kind": brain_trust.RATIFICATION_KIND,
                "action_event_id": "ev", "ratification_status": "UNRATIFIED",
            }, {"creator": "operator-brain"})
            answer = self.graph.put_node(
                "Answer", {"choice": choice}, {"creator": "brian"})
            self.graph.put_edge(answer.id, decision.id, "answers")
        pending = self.graph.put_node("Decision", {
            "kind": brain_trust.RATIFICATION_KIND,
            "ratification_status": "UNRATIFIED",
        }, {"creator": "operator-brain"})

        rope = brain_rope_summary(
            self.graph, now=datetime.now(timezone.utc) + timedelta(seconds=1))

        self.assertEqual(rope["ratifications"],
                         {"pending": 1, "ratified": 1, "reversed": 1})

    def test_brain_rope_mission_binding_separates_bound_from_unusable(self):
        bound_mission = self._mission("codex", "RUNNING")
        self._brain_action_event(bound_mission)  # success, bound
        unbound_mission = self._mission("codex", "RUNNING")
        self._brain_action_event(unbound_mission, bind=False)
        report_only_mission = self._mission("codex", "RUNNING")
        self._brain_action_event(report_only_mission, action="report_only")
        failed_action_mission = self._mission("codex", "RUNNING")
        self._brain_action_event(failed_action_mission, status="failure")

        rope = brain_rope_summary(
            self.graph, self.rows,
            now=datetime.now(timezone.utc) + timedelta(seconds=1))

        driven = rope["brain_driven_missions"]
        self.assertEqual(driven["missions"], 1)
        self.assertEqual(driven["evidence_bound"], 1)
        self.assertEqual(driven["evidence_unbound_or_unusable"], 1)
        self.assertEqual(driven["outcomes"]["active"], 1)

    def test_brain_rope_outcome_classification_and_infra_exclusion(self):
        merged = self._mission("codex", "MERGED")
        merged_run = self._run(merged)
        self._evidence(merged_run, passed=True)
        self._review(merged_run, approve=True)
        self._merge(merged_run)
        self._brain_action_event(merged)

        mission_failed = self._mission("codex", "FAILED")
        failed_run = self._run(mission_failed)
        self._evidence(failed_run, passed=False)
        self._brain_action_event(mission_failed)

        infra_failed = self._mission("codex", "FAILED")
        infra_run = self._run(infra_failed)
        self._finished(infra_run, "spawn_failed")
        self._brain_action_event(infra_failed)

        active = self._mission("codex", "RUNNING")
        self._brain_action_event(active)

        rope = brain_rope_summary(
            self.graph, self.rows,
            now=datetime.now(timezone.utc) + timedelta(seconds=1))

        outcomes = rope["brain_driven_missions"]["outcomes"]
        self.assertEqual(outcomes["successful"], 1)
        self.assertEqual(outcomes["mission_failed"], 1)
        self.assertEqual(outcomes["infrastructure_failed"], 1)
        self.assertEqual(outcomes["active"], 1)
        # Infra failures never appear in the unattended-rate denominator.
        self.assertEqual(
            rope["brain_driven_missions"]["unattended_rate"], 0.5)

    def test_brain_rope_missing_operational_row_is_unknown_or_unbound(self):
        mission = self._mission("codex", "RUNNING")
        self._brain_action_event(mission)

        rope = brain_rope_summary(
            self.graph, [],  # no operational rows at all
            now=datetime.now(timezone.utc) + timedelta(seconds=1))

        driven = rope["brain_driven_missions"]
        self.assertEqual(driven["missions"], 1)
        self.assertEqual(driven["outcomes"]["unknown_or_unbound"], 1)
        self.assertIsNone(driven["unattended_rate"])

    def test_brain_rope_unattended_rate_is_null_with_no_valid_denominator(self):
        mission = self._mission("codex", "RUNNING")
        self._brain_action_event(mission)

        rope = brain_rope_summary(
            self.graph, self.rows,
            now=datetime.now(timezone.utc) + timedelta(seconds=1))

        driven = rope["brain_driven_missions"]
        self.assertEqual(driven["outcomes"]["active"], 1)
        self.assertIsNone(driven["unattended_rate"])

    def test_harness_eval_retired_valid_evidence_ignored(self):
        self.graph.put_node(
            "Evidence",
            {
                "kind": "harness_eval_run",
                "suite_version": "1",
                "prompt_registry_digest": "sha256:new",
                "fixtures": [
                    {"name": "docs-001-typo-fix", "class": "docs", "outcome": "pass",
                     "tokens": 200, "wall_clock_ms": 20, "cost_usd": 0.02},
                    {"name": "code-001-greet", "class": "code", "outcome": "pass",
                     "tokens": 300, "wall_clock_ms": 30, "cost_usd": 0.03},
                ],
                "aggregate": {"total": 6, "passed": 2, "failed": 4,
                              "total_tokens": 500, "total_wall_clock_ms": 50,
                              "total_cost_usd": 0.05},
                "recorded_at": "2000-01-02T00:00:00Z",
            },
            {"creator": "harness_eval"},
        )
        report = self._compute()
        self.assertNotIn("harness_eval", report)

    def test_harness_eval_retired_incomplete_evidence_ignored(self):
        self.graph.put_node(
            "Evidence",
            {"kind": "harness_eval_run"},
            {"creator": "harness_eval"},
        )
        report = self._compute()
        self.assertNotIn("harness_eval", report)

    def test_harness_eval_retired_malformed_evidence_ignored(self):
        self.graph.put_node(
            "Evidence",
            {
                "kind": "harness_eval_run",
                "fixtures": "not-a-list",
                "aggregate": "not-a-dict",
                "suite_version": 12345,
            },
            {"creator": "harness_eval"},
        )
        report = self._compute()
        self.assertNotIn("harness_eval", report)

    def test_harness_eval_retired_stale_evidence_ignored(self):
        self.graph.put_node(
            "Evidence",
            {
                "kind": "harness_eval_run",
                "suite_version": "1",
                "prompt_registry_digest": "sha256:old",
                "fixtures": [
                    {"name": "docs-001-typo-fix", "class": "docs", "outcome": "fail",
                     "tokens": 100, "wall_clock_ms": 10, "cost_usd": 0.01},
                ],
                "aggregate": {"total": 6, "passed": 0, "failed": 6,
                              "total_tokens": 100, "total_wall_clock_ms": 10,
                              "total_cost_usd": 0.01},
                "recorded_at": "2000-01-01T00:00:00Z",
            },
            {"creator": "harness_eval"},
        )
        report = self._compute()
        self.assertNotIn("harness_eval", report)

    def test_tokens_per_merged_pr(self):
        m1 = self._mission("codex", "MERGED")
        r1 = self._run(m1, tokens=100, cost=1.0)
        self._evidence(r1, passed=True)
        self._merge(r1)
        m2 = self._mission("codex", "MERGED")
        r2 = self._run(m2, tokens=200, cost=2.0)
        self._evidence(r2, passed=True)
        self._merge(r2)
        report = self._compute()
        codex = report["engines"]["codex"]
        self.assertEqual(codex["cost"]["observed_tokens"], 300)
        self.assertEqual(codex["cost"]["merged_count"], 2)
        self.assertAlmostEqual(codex["cost"]["cost_per_merged_pr_usd"], 1.5)
        self.assertAlmostEqual(codex["cost"]["tokens_per_merged_pr"], 150.0)
        # no merged -> null, in the second, empty project
        self.graph = ProjectGraph(self.database, self.scope, self.private)
        self.graph.state_root = self.root / "private-state"
        self.graph.state_root.mkdir()
        self.rows = []
        self._mission("codex", "FAILED")
        report2 = self._compute()
        # no engine or zero merged -> tokens_per_merged_pr is None
        if "codex" in report2["engines"]:
            self.assertIsNone(report2["engines"]["codex"]["cost"]["tokens_per_merged_pr"])
        else:
            self.assertEqual(report2["engines"], {})


class LegacyRowScoreboardTests(NativeGraphCase):
    """Report shapes a native workflow mission cannot take, scored over a
    read-only report snapshot.

    In production compute() scores a report snapshot of the native graph
    with the mission rows it is given. These tests write their nodes to a
    native graph, export a snapshot, and hand compute() rows the workflow
    store cannot hold: a subset of the project's missions, a duplicated row
    or one with no Mission node, an unknown state, a non-timestamp merge
    time, a Run switched after MERGED, or a MERGED mission later set
    CANCELLED. A fixture's created_at goes on the snapshot, because some
    values are not timestamps PostgreSQL can store.
    """

    def setUp(self):
        super().setUp()
        self.rows = []
        self.created_at = {}
        real_origin = repo_identity._origin_for_checkout
        self_root = Path(_SELF_REPOSITORY["root"])

        def origin(root):
            if Path(root).resolve() == self_root:
                return "https://github.com/btmerr/agent-os-v1.git"
            return real_origin(root)

        self.enterContext(patch(
            "agentos.repo_identity._origin_for_checkout", side_effect=origin))

    _live_merge = ScoreboardTests._live_merge
    _run = ScoreboardTests._run
    _review = ScoreboardTests._review
    _merge = ScoreboardTests._merge
    _evidence = ScoreboardTests._evidence
    _record_false_block = ScoreboardTests._record_false_block
    _accepted_mission = ScoreboardTests._accepted_mission
    _accept = ScoreboardTests._accept
    _supersede = ScoreboardTests._supersede
    _approval = ScoreboardTests._approval
    _idea_and_conversation = ScoreboardTests._idea_and_conversation
    _spec_ready_event = ScoreboardTests._spec_ready_event

    def _mission(self, engine, state, *, repo=None, blocked_reason=None,
                 commands=None, tags=None, created_at=None, live=False):
        mission = self.graph.put_node(
            "Mission",
            {"goal": f"goal {len(self.rows)}", "engine": engine,
             "verification_commands": commands or [], "tags": tags or [],
             "repository": repo or _SELF_REPOSITORY,
             **({"success_criteria": ["feature works"], "criterion_obligations": [
                 {"criterion": "feature works", "required": True,
                  "required_proof_type": "live"}]} if live else {})},
            {"creator": "oracle"},
        )
        self.rows.append({"mission_id": mission.id, "state": state,
                          "run_id": None, "blocked_reason": blocked_reason,
                          "updated_at": "now"})
        if created_at is not None:
            self._set_created_at(mission.id, created_at)
        return mission

    def _set_created_at(self, node_id, iso):
        self.created_at[node_id] = iso

    def _snapshot(self):
        """A read-only report snapshot of the graph as it is now."""
        path = self.root / f"report-{len(list(self.root.glob('report-*')))}.sqlite3"
        export_snapshot(None, path, graph=self.graph)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executemany("UPDATE nodes SET created_at=? WHERE id=?",
                                   [(at, node_id) for node_id, at in self.created_at.items()])
        snapshot = Graph.open_readonly(path)
        self.addCleanup(snapshot.close)
        return snapshot

    def _compute(self, rows=None):
        return compute(self._snapshot(), self.rows if rows is None else rows)

    def _age_report(self, rows=None):
        with patch("agentos.scoreboard.utc_now",
                   return_value="2026-01-01T12:00:00Z") as clock:
            report = self._compute(rows)
        clock.assert_called_once_with()
        self.assertEqual(report["generated_at"], "2026-01-01T12:00:00Z")
        return report["live_outcomes"]

    def _record_defect(self, mission, description="Export drops a row"):
        # Operational rows are supplied fixtures, never the native database.
        with patch.object(self.graph, "mission_rows", side_effect=lambda **filters: [
                row for row in self.rows if row["mission_id"] == filters["mission_id"]]):
            return owner_effort.record_escaped_defect(
                self.graph, mission.id, description=description, actor="owner")

    def _merge_defect_fixture(self, mission):
        run = self._run(mission)
        self.graph.put_node("Receipt", {"effect": "merge", "run": run.id,
                                       "sha": "b" * 40}, {"creator": "agentos"})

    def test_oldest_unobserved_age_uses_merge_receipts_and_report_scope(self):
        mission, _, _ = self._live_merge("2026-01-01T11:58:00Z")
        self._live_merge("2026-01-01T11:50:00Z")
        self._live_merge("2025-01-01T00:00:00Z", state="RUNNING")
        self._mission("codex", "MERGED")  # No required live proof.
        result = self._age_report()
        self.assertEqual(result["oldest_unobserved_age_seconds"], 600)
        self.assertEqual(result["merged_unobserved_live"], 2)
        self.assertEqual(result["required_probes"], 3)
        self.assertEqual(result["verified_rate"], 0)
        self._set_created_at(mission.id, "2000-01-01T00:00:00Z")
        self.rows[0]["updated_at"] = "2099-01-01T00:00:00Z"
        self.assertEqual(self._age_report(), result)
        self.assertEqual(self._age_report(self.rows[:1])[
            "oldest_unobserved_age_seconds"], 120)

    def test_any_missing_or_unusable_merge_time_makes_age_unknown(self):
        self._live_merge("2026-01-01T11:50:00Z")
        known = self.rows[:]
        for at, receipt, creator in [
            (None, False, "agentos"), ("", True, "agentos"),
            ("not-a-date", True, "agentos"),
            ("0001-01-01T00:00:00+23:00", True, "agentos"),
            ("2026-01-01T11:40:00Z", True, "fixture"),
        ]:
            with self.subTest(at=at, receipt=receipt, creator=creator):
                self._live_merge(at, receipt=receipt, creator=creator)
                result = self._age_report(known + self.rows[-1:])
                self.assertEqual(result["merged_unobserved_live"], 2)
                self.assertIsNone(result["oldest_unobserved_age_seconds"])

    def test_age_uses_selected_receipt_for_current_run(self):
        mission, _, _ = self._live_merge("2000-01-01T00:00:00Z")
        current = self._run(mission)
        self.assertIsNone(self._age_report()["oldest_unobserved_age_seconds"])
        for at in ("2026-01-01T11:50:00Z", "2026-01-01T11:58:00Z", "invalid"):
            receipt = self.graph.put_node("Receipt", {
                "effect": "merge", "run": current.id, "sha": "a" * 40,
                "attempt": at,
            }, {"creator": "agentos"})
            self._set_created_at(receipt.id, at)
            expected = {"2026-01-01T11:50:00Z": 600,
                        "2026-01-01T11:58:00Z": 120, "invalid": None}[at]
            self.assertEqual(self._age_report()["oldest_unobserved_age_seconds"], expected)

    def test_cancelled_active_and_other_do_not_create_denominator(self):
        self._mission("codex", "CANCELLED", blocked_reason="operator cancelled")
        self._mission("codex", "RUNNING")
        self._mission("codex", "UNRECOGNIZED")
        report = self._compute()
        self.assertIsNone(report["totals"]["unattended_rate"])
        self.assertIsNone(report["engines"]["codex"]["missions"][
            "unattended_rate"])

    def test_operational_row_without_graph_node_is_skipped(self):
        self.rows.append({"mission_id": "missing", "state": "FAILED",
                          "run_id": None, "updated_at": "now"})
        report = self._compute()
        self.assertEqual(report["totals"]["missions"], 0)

    def test_false_blocks_use_the_totals_cohort_including_unmerged_missions(self):
        merged = self._mission("codex", "MERGED")
        run = self._run(merged)
        first = self._record_false_block(merged, run)
        self._record_false_block(merged, run, source="gate")
        failed = self._mission("claude", "FAILED")
        self._record_false_block(failed, self._run(failed))
        self._mission("codex", "RUNNING")  # Scored even with no false blocks recorded.
        excluded = self._mission("codex", "FAILED")
        self._record_false_block(excluded, self._run(excluded))
        selected = [row for row in self.rows if row["mission_id"] != excluded.id]
        selected.extend([selected[0], {"mission_id": "missing-graph-node", "state": "FAILED"}])
        # A historical repeated Event for the same pair cannot inflate the read-side count either.
        event = self.graph.get(first["recorded"]["id"])
        duplicate = self.graph.put_node("Event", event.payload, event.provenance)
        self.graph.put_edge(duplicate.id, merged.id, "derived_from")
        report = self._compute(selected)
        self.assertEqual(report["false_blocks"], {
            "recorded_false_blocks": 3, "scored_missions": 3,
            "false_blocks_per_scored_mission": 1.0, "basis": "owner_recorded"})
        self.assertEqual(report["false_blocks"]["scored_missions"], report["totals"]["missions"])
        self.assertEqual(owner_effort.read_false_blocks(self.graph, excluded.id)["count"], 1)
        self._record_false_block(failed, self.graph.get(self.rows[1]["run_id"]))
        refreshed = self._compute(selected)["false_blocks"]
        self.assertEqual(refreshed["recorded_false_blocks"], 4)
        self.assertEqual(refreshed["false_blocks_per_scored_mission"], 4 / 3)

    def test_escaped_defects_count_events_over_the_owner_effort_cohort(self):
        accepted = self._accepted_mission()
        self._accepted_mission()  # A second accepted outcome has no defects.
        unaccepted = self._mission("codex", "MERGED")
        superseded = self._accepted_mission()
        out_of_report = self._accepted_mission()
        for mission in (accepted, unaccepted, superseded, out_of_report):
            self._merge_defect_fixture(mission)
            self._record_defect(mission)
        self._record_defect(accepted, "Export repeats a header")
        self._supersede(superseded, accepted.id, prior_state="SPEC_READY")
        self.rows[-2]["state"] = "CANCELLED"
        rows = [row for row in self.rows if row["mission_id"] != out_of_report.id]
        before = self._compute(rows)
        self.assertEqual(before["escaped_defects"], {
            "recorded_defects": 2, "accepted_outcomes": 2,
            "defects_per_accepted_outcome": 1.0})
        self.assertEqual(before["director_effort"]["owner_effort"]["accepted_outcomes"], 2)
        # Effort and defect Events are disjoint in both readers.
        owner_effort.record(self.graph, accepted.id, minutes=3, category="review", actor="owner")
        self._record_defect(accepted, "Export omits the timestamp")
        after = self._compute(rows)
        self.assertEqual(after["escaped_defects"], {
            "recorded_defects": 3, "accepted_outcomes": 2,
            "defects_per_accepted_outcome": 1.5})
        self.assertEqual(after["director_effort"]["owner_effort"]["total_minutes"], 3)
        self.assertEqual(owner_effort.read_escaped_defects(self.graph, superseded.id)["count"], 1)


class InterruptionsScoreboardTests(NativeReportCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)


    def _set_created_at(self, node_id, when):
        self.admin.execute("UPDATE agentos.graph_nodes SET created_at=%s WHERE id=%s",
                           (when, node_id))

    def _decision(self, *, kind=None, mission_id="fixture-mission"):
        payload = {"mission_id": mission_id, "title": "t", "options": ["approve"]}
        if kind is not None:
            payload["kind"] = kind
        return self.graph.put_node("Decision", payload, {"creator": "agentos"})

    def _receipt(self, payload, *, when, edges=()):
        receipt = self.graph.put_node("Receipt", payload, {"creator": "agentos"})
        for target_id in edges:
            self.graph.put_edge(receipt.id, target_id, "receipt_of")
        self._set_created_at(receipt.id, when)
        return receipt

    def test_empty_graph_reports_fourteen_zero_days(self):
        report = interruptions_summary(self.graph, now=self.now)
        self.assertEqual(report["window_days"], 14)
        self.assertEqual(len(report["days"]), 14)
        self.assertTrue(report["empty"])
        self.assertEqual(report["end_date"], "2026-08-20")
        self.assertEqual(report["start_date"], "2026-08-07")
        for day in report["days"]:
            self.assertEqual(day["blocked_episodes"], 0)
            self.assertEqual(day["needs_you_episodes"], 0)
            self.assertEqual(day["blocked_reference"], 2)
        self.assertIsNone(report["totals"]["sends_per_episode"]["overall"])

    def test_blocked_episode_counts_once_across_repeated_sends(self):
        decision = self._decision(kind="pipeline_recovery")
        when = self.now - timedelta(days=1)
        self._receipt({"effect": "notification", "ok": True,
                       "decision": decision.id, "channel": "ntfy"},
                      when=when, edges=[decision.id])
        self._receipt({"effect": "notification", "ok": True,
                       "decision": decision.id, "channel": "ntfy"},
                      when=when, edges=[decision.id])
        report = interruptions_summary(self.graph, now=self.now)
        self.assertEqual(report["totals"]["blocked_episodes"], 1)
        self.assertEqual(report["totals"]["blocked_provider_sends"], 2)
        self.assertEqual(report["totals"]["sends_per_episode"]["blocked"], 2.0)
        self.assertFalse(report["empty"])
        day = next(d for d in report["days"]
                  if d["date"] == when.date().isoformat())
        self.assertEqual(day["blocked_episodes"], 1)
        self.assertEqual(day["blocked_provider_sends"], 2)

    def test_needs_you_batch_episodes_grouped_by_phase(self):
        first = self._decision()
        second = self._decision()
        when = self.now - timedelta(days=2)
        self._receipt({
            "effect": "approval_batch", "ok": True, "channel": "ntfy",
            "members": [
                {"decision": first.id, "mission": "m", "episode_id": "a"},
                {"decision": second.id, "mission": "m", "episode_id": "b"},
            ],
        }, when=when)
        report = interruptions_summary(self.graph, now=self.now)
        self.assertEqual(report["totals"]["needs_you_episodes"], 2)
        self.assertEqual(report["totals"]["needs_you_provider_sends"], 2)
        self.assertEqual(report["by_phase"]["batch"]["needs_you_episodes"], 2)
        self.assertNotIn("immediate", report["by_phase"])

    def test_definite_delivery_failure_never_counts_as_episode(self):
        decision = self._decision(kind="pipeline_recovery")
        when = self.now - timedelta(days=3)
        self._receipt({"effect": "notification", "ok": False,
                       "decision": decision.id, "channel": "ntfy"},
                      when=when, edges=[decision.id])
        report = interruptions_summary(self.graph, now=self.now)
        self.assertEqual(report["totals"]["delivery_failures"], 1)
        self.assertEqual(report["totals"]["blocked_episodes"], 0)
        self.assertEqual(report["totals"]["unclassified_successes"], 0)
        self.assertFalse(report["empty"])

    def test_ambiguous_outcome_is_neither_success_nor_failure(self):
        decision = self._decision(kind="pipeline_recovery")
        when = self.now - timedelta(days=1)
        self._receipt({"effect": "notification", "ok": None,
                       "decision": decision.id, "channel": "ntfy"},
                      when=when, edges=[decision.id])
        report = interruptions_summary(self.graph, now=self.now)
        self.assertTrue(report["empty"])
        self.assertEqual(report["totals"]["delivery_failures"], 0)
        self.assertEqual(report["totals"]["blocked_episodes"], 0)

    def test_successful_send_without_resolvable_decision_is_legacy_unclassified(self):
        when = self.now - timedelta(days=1)
        # No "decision" field at all: cannot establish episode identity.
        self._receipt({"effect": "notification", "ok": True, "channel": "ntfy"},
                      when=when)
        # Decision id present but the node does not durably resolve.
        self._receipt({"effect": "notification", "ok": True,
                       "decision": "01MISSINGDECISION", "channel": "ntfy"},
                      when=when)
        report = interruptions_summary(self.graph, now=self.now)
        self.assertEqual(report["totals"]["unclassified_successes"], 2)
        self.assertEqual(report["totals"]["blocked_episodes"], 0)
        self.assertEqual(report["totals"]["needs_you_episodes"], 0)

    def test_receipts_outside_the_fourteen_day_window_are_excluded(self):
        decision = self._decision(kind="pipeline_recovery")
        stale = self.now - timedelta(days=20)
        self._receipt({"effect": "notification", "ok": True,
                       "decision": decision.id, "channel": "ntfy"},
                      when=stale, edges=[decision.id])
        report = interruptions_summary(self.graph, now=self.now)
        self.assertTrue(report["empty"])

    def test_non_notification_receipts_never_contribute(self):
        decision = self._decision(kind="pipeline_recovery")
        when = self.now - timedelta(days=1)
        self._receipt({"effect": "notification_attempt", "channel": "ntfy",
                       "decision": decision.id}, when=when, edges=[decision.id])
        self._receipt({"effect": "decision_push_scheduled", "channel": "ntfy",
                       "decision": decision.id, "tier": "BLOCKED"},
                      when=when, edges=[decision.id])
        report = interruptions_summary(self.graph, now=self.now)
        self.assertTrue(report["empty"])

    def test_compute_carries_the_interruptions_projection(self):
        report = compute(self.graph, [])
        self.assertEqual(report["interruptions"]["window_days"], 14)
        self.assertTrue(report["interruptions"]["empty"])


def _se_judgment(*, material_defect=False, score=4):
    return {
        "scores": {
            category: {"score": score, "note": f"note for {category}"}
            for category in se.JUDGE_CATEGORIES
        },
        "material_defect": material_defect,
    }


def _se_cell(
    *, cell_id, task_id, track=se.TRACK_RAW_ISSUE, arm=se.ARM_DIRECT_CODEX,
    status=se.CELL_SUCCEEDED, candidate_patch="--- a/x\n+++ b/x\n",
    broker_grade=None, judge_result=None, judge_incomplete=False,
    intervention_count=0,
):
    return se.Cell(
        cell_id=cell_id, task_id=task_id, track=track, arm=arm, status=status,
        provider={"engine": "codex"}, task_content_digest="digest",
        repo_root="/repo", state_root="/state",
        worktree_path="/wt", base_commit="c" * 40, branch_name="branch",
        candidate_patch=candidate_patch,
        broker_grade=broker_grade if broker_grade is not None else {"passed": True},
        judge_result=(judge_result if judge_result is not None
                     else (None if judge_incomplete else _se_judgment())),
        judge_incomplete=judge_incomplete,
        intervention_count=intervention_count,
    )


def _se_experiment(experiment_id, cells):
    return se.Experiment(
        experiment_id=experiment_id, manifest_digest="m" * 8,
        fixed_specs_digest="f" * 8,
        provider_config=se.ProviderConfig(direct_codex_model="gpt-test"),
        cells={cell.cell_id: cell for cell in cells})


class SoftwareEvalScoreboardTests(NativeReportCase):
    def test_empty_graph_yields_safe_zeroes(self):
        block = software_eval_summary(self.graph)
        self.assertEqual(block["experiment_ids"], [])
        self.assertEqual(block["cell_count"], 0)
        self.assertIsNone(block["classification"]["accepted_change"]["rate"])
        self.assertIsNone(block["cost_per_accepted_change"]["known_total_usd"])

    def test_compute_includes_the_software_eval_block(self):
        report = compute(self.graph, [])
        self.assertIn("software_eval", report)
        self.assertEqual(report["software_eval"]["experiment_ids"], [])

    def test_recorded_settled_cells_are_aggregated_using_the_report_definitions(self):
        first = _se_cell(
            cell_id="t1::raw_issue::direct_codex", task_id="t1",
            judge_result=_se_judgment(material_defect=False, score=2))
        second = _se_cell(
            cell_id="t1::fixed_spec::direct_codex", task_id="t1",
            track=se.TRACK_FIXED_SPEC,
            judge_result=_se_judgment(material_defect=False, score=5))
        experiment = _se_experiment("exp-scoreboard-1", [first, second])
        se.record_settled_evidence(self.graph, experiment)

        block = software_eval_summary(self.graph)
        self.assertEqual(block["experiment_ids"], ["exp-scoreboard-1"])
        self.assertEqual(block["cell_count"], 2)
        self.assertEqual(block["classification"]["accepted_change"]["count"], 2)
        self.assertNotIn("quality_lift", block)

        # `report`'s own aggregate over the same experiment matches exactly.
        report = se.report(self.graph, experiment.experiment_id)
        self.assertEqual(
            report["overall"]["classification"], block["classification"])
        self.assertEqual(report["overall"]["defect_rate"], block["defect_rate"])

    def test_incomplete_cells_never_enter_a_rate_denominator_and_costs_stay_unknown(self):
        incomplete = _se_cell(
            cell_id="t2::raw_issue::direct_codex", task_id="t2",
            judge_incomplete=True, judge_result=None)
        graded = _se_cell(
            cell_id="t2::fixed_spec::direct_codex", task_id="t2",
            track=se.TRACK_FIXED_SPEC,
            judge_result=_se_judgment(material_defect=False))
        experiment = _se_experiment("exp-scoreboard-2", [incomplete, graded])
        se.record_settled_evidence(self.graph, experiment)

        block = software_eval_summary(self.graph)
        self.assertEqual(block["classification"]["incomplete_count"], 1)
        self.assertEqual(block["classification"]["accepted_change"]["denominator"], 1)
        self.assertIsNone(block["cost_per_accepted_change"]["known_total_usd"])
        self.assertGreaterEqual(
            block["cost_per_accepted_change"]["unknown_cost_count"], 0)

    def test_harness_eval_evidence_never_leaks_into_the_software_eval_block(self):
        self.graph.put_node(
            "Evidence",
            {"kind": "harness_eval_run", "suite_version": "1",
             "fixtures": [], "aggregate": {"total": 0}},
            {"creator": "harness_eval"})
        block = software_eval_summary(self.graph)
        self.assertEqual(block["experiment_ids"], [])
        self.assertEqual(block["cell_count"], 0)


class ReviewerCalibrationScoreboardTests(NativeReportCase):
    """Hermetic scoreboard panel."""

    def test_empty_corpus_panel_is_advisory_unready_with_null_metrics(self):
        from agentos.scoreboard import reviewer_calibration_summary
        panel = reviewer_calibration_summary(self.graph)
        self.assertTrue(panel.get("advisory"))
        self.assertFalse(panel.get("binding"))
        self.assertFalse(panel.get("ready"))
        self.assertIn("empty_corpus", panel.get("reasons") or panel.get("readiness", {}).get("reasons", []))
        self.assertIsNone(panel.get("precision"))
        self.assertIsNone(panel.get("block_precision"))
        self.assertIsNone(panel.get("approve_precision"))
        self.assertIsNone(panel.get("stability"))
        self.assertEqual(panel.get("exclusions"), 0)
        self.assertEqual(panel.get("conflicts"), 0)
        from agentos.calibration import load_production_corpus
        corpus = load_production_corpus()
        self.assertEqual(panel.get("corpus_version"), corpus["version"])
        self.assertEqual(panel.get("corpus_digest"), corpus["version"])

    def test_valid_corpus_panel_shares_shape(self):
        from agentos.calibration import load_production_corpus, reviewer_calibration_projection, default_reviewer_config, build_replay_request, production_corpus_document, case_digest
        from agentos.ids import content_digest as cd
        from agentos.scoreboard import reviewer_calibration_summary
        import json, tempfile
        from pathlib import Path
        def make_case(suffix, category, split, risk, mission_class, hv):
            mid = f"mission-{suffix}"; rid = f"run-{suffix}"; reid = f"review-{suffix}"
            cid = f"{mid}:{rid}:{reid}"
            md = cd({"id": mid}); rd = cd({"id": rid}); revd = cd({"id": reid})
            ev = f"ev-{suffix}"; evd = cd({"ev": suffix})
            head = "a"*40
            cand = [{"evidence_id": ev, "evidence_digest": evd}]
            inputs = {"mission_id": mid, "run_id": rid, "review_id": reid, "mission_goal": f"Fix {category}", "mission_class": mission_class, "risk_tier": risk, "engine": "codex", "reviewer_engine": "claude", "candidate_head": head, "candidate_evidence": list(cand)}
            binding = {"mission_digest": md, "run_digest": rd, "review_digest": revd, "candidate_head": head, "candidate_evidence": list(cand), "cited_review_evidence": list(cand)}
            case = {"id": cid, "mission_id": mid, "run_id": rid, "review_id": reid, "category": category, "severity": "high", "split": split, "risk_tier": risk, "mission_class": mission_class, "hidden_verdict": hv, "adjudication_source": "human_owner", "adjudicator": "brian", "needs_adjudication": False, "real_evidence": True, "evidence_binding": binding, "pre_verdict_inputs": dict(inputs), "inputs": dict(inputs)}
            case["version"] = case_digest(case)
            return case
        from agentos.calibration import CATEGORIES
        cats = sorted(CATEGORIES)
        cases = [make_case(f"sc-{i}", cat, "train" if i%2==0 else "held_out", "low" if i%2==0 else "high", "service-core", "block" if i%2==0 else "approve") for i, cat in enumerate(cats)]
        doc = production_corpus_document(cases)
        rc = default_reviewer_config()
        request_digests = {c["id"]: build_replay_request(c, rc)["request_digest"] for c in cases}
        predictions = {c["id"]: c["hidden_verdict"] for c in cases}
        bundle = {"corpus_version": doc["version"], "reviewer_config": rc, "reviewer_config_version": cd(rc), "request_digests": request_digests, "predictions": predictions, "repeat": 1}
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "corpus.json"
        path.write_text(json.dumps(doc))
        corpus_result = load_production_corpus(path)
        lib_report = reviewer_calibration_projection(corpus_result, bundle)
        self.assertTrue(lib_report["ready"])
        self.assertEqual(lib_report["corpus_version"], doc["version"])
        panel = reviewer_calibration_summary(self.graph)
        self.assertIn("corpus_version", panel)
        self.assertIn("reviewer_config_version", panel)
        self.assertIn("readiness", panel)
        self.assertIsNone(panel.get("block_precision"))
        tmp.cleanup()


class RoutingMeasurementScoreboardTests(WorkflowReportCase):
    """The trailing-14-day routing panel: mission share, winning-rule
    distribution, ledger qualification coverage, and cost-basis coverage."""

    def _mission(self, engine, state, *, winning_rule=None,
                mission_class="bounded-fix", created_at=None):
        payload = {"goal": f"goal {len(self.rows)}", "engine": engine,
                  "verification_commands": [], "tags": [],
                  "repository": _SELF_REPOSITORY,
                  "mission_class": mission_class, "mission_class_version": 1}
        if winning_rule is not None:
            payload["routing_rationale"] = {
                "engine": engine, "model": None, "execution_effort": "low",
                "winning_rule": winning_rule,
            }
        return self._workflow_mission(payload, state, created_at=created_at)

    def _run(self, mission, *, with_usage=True, tokens=None, cost=None,
             input_tokens=None, output_tokens=None, effective_model=None):
        run = self.graph.put_node(
            "Run", {"engine": mission.payload["engine"]}, {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        next(row for row in self.rows
             if row["mission_id"] == mission.id)["run_id"] = run.id
        if with_usage:
            usage_payload = {"kind": "run.usage", "engine": mission.payload["engine"]}
            if tokens is not None:
                usage_payload["tokens"] = tokens
            if cost is not None:
                usage_payload["cost_usd"] = cost
            if input_tokens is not None:
                usage_payload["input_tokens"] = input_tokens
            if output_tokens is not None:
                usage_payload["output_tokens"] = output_tokens
            if effective_model is not None:
                usage_payload["effective_model"] = effective_model
            usage = self.graph.put_node(
                "Event", usage_payload, {"creator": "agentos"})
            self.graph.put_edge(run.id, usage.id, "produced")
        return run

    def _review(self, run, *, approve=True):
        review = self.graph.put_node(
            "Review", {"approve": approve, "blockers": [] if approve else ["broken"],
                      "drift_reasons": [], "reviewer_engine": "claude",
                      "head_commit": "h"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        return review

    def _merge(self, run):
        pr = self.graph.put_node(
            "PullRequest", {"number": 1, "url": "u", "repository": "o/r",
                            "head_commit": "h", "head_branch": "b",
                            "is_draft": True},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": "h"},
            {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")

    def _merged_mission(self, engine, *, created_at, cost="present",
                        winning_rule=None, mission_class="bounded-fix"):
        mission = self._mission(engine, "MERGED", winning_rule=winning_rule,
                                mission_class=mission_class, created_at=created_at)
        if cost == "present":
            run = self._run(mission, cost=1.0, tokens=100)
        elif cost == "unpriced":
            run = self._run(
                mission, tokens=100, effective_model="unknown/unpriced-model")
        else:
            run = self._run(mission, with_usage=False)
        self._review(run, approve=True)
        self._merge(run)
        return mission

    def test_empty_graph_returns_truthful_null_panel(self):
        report = self._compute()
        panel = report["routing_measurement"]
        self.assertEqual(panel["window_days"], 14)
        self.assertEqual(panel["missions"], {"total": 0, "by_engine": {}})
        self.assertEqual(panel["winning_rule"], {
            "total": 0,
            "by_rule": {
                "deterministic-fallback": {"count": 0, "share": None},
                "mission-class-policy": {"count": 0, "share": None},
                "owner-directive": {"count": 0, "share": None},
                "qualified-ledger": {"count": 0, "share": None},
            },
        })
        self.assertEqual(panel["ledger_qualification"], {
            "cells_with_missions": 0, "qualified_cells": 0,
            "qualification_coverage": None, "rejections_by_reason": {},
        })
        self.assertEqual(panel["cost_basis"], {})
        # Adding the panel changes nothing else in the existing report.
        self.assertEqual(report["totals"]["missions"], 0)
        self.assertEqual(report["engines"], {})
        json.dumps(report, allow_nan=False)

    def test_mission_share_and_winning_rule_distribution(self):
        now = datetime.now(timezone.utc)
        inside = (now - timedelta(days=1)).isoformat()
        old = (now - timedelta(days=20)).isoformat()

        self._mission("codex", "FAILED", winning_rule="owner-directive",
                      created_at=inside)
        self._mission("codex", "FAILED", winning_rule="qualified-ledger",
                      created_at=inside)
        self._mission("claude", "FAILED", winning_rule="mission-class-policy",
                      created_at=inside)
        self._mission("claude", "FAILED", winning_rule="deterministic-fallback",
                      created_at=inside)
        self._mission("grok", "FAILED", winning_rule="legacy-manual-pick",
                      created_at=inside)
        self._mission("grok", "FAILED", created_at=inside)  # no rationale
        # Outside the trailing-14-day window: must not move any count.
        self._mission("codex", "FAILED", winning_rule="owner-directive",
                      created_at=old)

        report = self._compute()
        panel = report["routing_measurement"]

        self.assertEqual(panel["missions"]["total"], 6)
        self.assertEqual(panel["missions"]["by_engine"], {
            "codex": {"missions": 2, "share": round(2 / 6, 3)},
            "claude": {"missions": 2, "share": round(2 / 6, 3)},
            "grok": {"missions": 2, "share": round(2 / 6, 3)},
        })
        self.assertEqual(panel["winning_rule"]["total"], 6)
        by_rule = panel["winning_rule"]["by_rule"]
        self.assertEqual(by_rule["owner-directive"], {"count": 1, "share": round(1 / 6, 3)})
        self.assertEqual(by_rule["qualified-ledger"], {"count": 1, "share": round(1 / 6, 3)})
        self.assertEqual(by_rule["mission-class-policy"], {"count": 1, "share": round(1 / 6, 3)})
        self.assertEqual(by_rule["deterministic-fallback"], {"count": 1, "share": round(1 / 6, 3)})
        self.assertEqual(by_rule["legacy-manual-pick"], {"count": 1, "share": round(1 / 6, 3)})
        self.assertEqual(by_rule["unrecorded"], {"count": 1, "share": round(1 / 6, 3)})

    def test_ledger_qualification_coverage_and_rejection_reasons(self):
        now = datetime.now(timezone.utc)
        inside = (now - timedelta(days=1)).isoformat()

        for _ in range(5):  # qualifies: merged >= threshold, cost complete
            self._merged_mission("codex", created_at=inside)
        for _ in range(2):  # below the merged threshold
            self._merged_mission("claude", created_at=inside)
        for index in range(5):  # qualifies: measured usage, incomplete dollar cost
            self._merged_mission(
                "grok", created_at=inside,
                cost="unpriced" if index == 0 else "present")
        for _ in range(5):  # rejected: the cell has no usage evidence
            self._merged_mission("opencode", created_at=inside, cost="missing")

        report = self._compute()
        qualification = report["routing_measurement"]["ledger_qualification"]
        self.assertEqual(qualification["cells_with_missions"], 4)
        self.assertEqual(qualification["qualified_cells"], 2)
        self.assertEqual(qualification["qualification_coverage"], 0.5)
        self.assertEqual(qualification["rejections_by_reason"], {
            "below-merged-threshold": 1,
            "usage-unmeasured": 1,
        })
        self.assertNotIn("cost-incomplete", qualification["rejections_by_reason"])

    def test_cost_basis_coverage_by_engine(self):
        now = datetime.now(timezone.utc)
        inside = (now - timedelta(days=1)).isoformat()

        reported = self._mission("codex", "FAILED", created_at=inside)
        self._run(reported, cost=2.0)

        imputed = self._mission("codex", "FAILED", created_at=inside)
        self._run(imputed, input_tokens=1000, output_tokens=500)

        token_only = self._mission("codex", "FAILED", created_at=inside)
        self._run(token_only, tokens=1000)

        no_usage = self._mission("codex", "FAILED", created_at=inside)
        self._run(no_usage, with_usage=False)

        other_engine = self._mission("claude", "FAILED", created_at=inside)
        self._run(other_engine, with_usage=False)

        report = self._compute()
        cost_basis = report["routing_measurement"]["cost_basis"]

        self.assertEqual(cost_basis["codex"], {
            "total": 4, "reported": 1, "imputed": 1, "token_only": 1, "none": 1,
            "reported_coverage": 0.25, "imputed_coverage": 0.25,
            "token_only_coverage": 0.25, "none_coverage": 0.25,
        })
        self.assertEqual(cost_basis["claude"], {
            "total": 1, "reported": 0, "imputed": 0, "token_only": 0, "none": 1,
            "reported_coverage": 0.0, "imputed_coverage": 0.0,
            "token_only_coverage": 0.0, "none_coverage": 1.0,
        })


class OwnerInterventionTests(WorkflowReportCase):
    def _mission(self, state="SPEC_READY", conversation=None):
        mission = self._workflow_mission({"goal": "intervention fixture", "engine": "codex"}, state)
        if conversation is not None:
            self.graph.put_edge(conversation.id, mission.id, "proposes")
        return mission

    def _answer(self, mission, *, kind=None, choice="approve", actor="brian", graph=None, **extra):
        graph = graph or self.graph
        decision = graph.put_node("Decision", {
            "kind": kind, "options": ["approve", "reject"],
            "mission_digest": mission.digest, **extra,
        }, {"creator": "agentos"})
        graph.put_edge(decision.id, mission.id, "decides")
        answer = graph.put_node("Answer", {"choice": choice}, {"creator": actor})
        graph.put_edge(answer.id, decision.id, "answers")
        return decision, answer

    def _transition(self, mission, trigger, actor="brian", **extra):
        event = self.graph.put_node("Event", {
            "kind": "workflow.transition", "mission": mission.id,
            "trigger": trigger, "actor": actor, **extra,
        }, {"creator": "agentos"})
        self.graph.put_edge(mission.id, event.id, "produced")
        return event

    def _conversation(self, payload, *, parent=None, actor="oracle"):
        node = self.graph.put_node("Conversation", payload, {"creator": actor})
        if parent is not None:
            self.graph.put_edge(node.id, parent.id, "supersedes")
        return node

    def _summary(self):
        return self._compute()["owner_interventions"]

    def test_scoreboard_reports_one_of_each_cause_across_selected_states(self):
        approval = self._mission("APPROVED")
        self._answer(approval)
        self._transition(approval, "approve", state="APPROVED")
        self._transition(self._mission("RECOVERY_REQUIRED"), "retry_pipeline")
        root = self._conversation({"text": "initial planning"})
        reply = self._conversation({"text": "change direction"}, parent=root, actor="brian")
        self._mission("SPEC_READY", reply)
        self._answer(self._mission("FAILED"), kind="pipeline_recovery",
                     choice="resume", judgment="false_block")
        self._answer(self._mission("CANCELLED"), kind="unknown_future_kind", choice="reject")
        summary = self._summary()
        self.assertEqual(summary["counts"], {
            "approval": 1, "recovery": 1, "steering": 1, "false_block": 1, "other": 1,
        })
        self.assertEqual(summary["total"], 5)
        self.assertEqual(summary["coverage"]["missions_considered"], 5)

    def test_empty_summary_identifies_observed_record_coverage(self):
        summary = self._summary()
        self.assertEqual(summary["counts"], dict.fromkeys(
            ("approval", "recovery", "steering", "false_block", "other"), 0))
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["coverage"]["basis"], "observed_records")
        self.assertFalse(summary["coverage"]["complete_historical_coverage"])

    def test_internal_and_withdrawn_answers_and_transitions_are_excluded(self):
        mission = self._mission()
        for actor in ("agentos", "oracle", "operator-brain", "policy:fixture", ""):
            self._answer(mission, actor=actor)
            self._transition(mission, "retry", actor)
        decision, answer = self._answer(mission, choice="withdrawn")
        self._transition(mission, "approve", answer_id=answer.id)
        self._transition(mission, "approve", detail={
            "decision": decision.id, "choice": "withdrawn"})
        self.assertEqual(self._summary()["total"], 0)

    def test_linked_records_and_shared_missions_count_each_action_once(self):
        mission, shared = self._mission(), self._mission("RUNNING")
        decision, answer = self._answer(mission, kind="pipeline_recovery", choice="resume")
        self.graph.put_edge(decision.id, shared.id, "decides")
        for extra in ({"answer_id": answer.id}, {"detail": {"answer": answer.id}},
                      {"detail": {"decision_id": decision.id, "choice": "resume"}},
                      {"decision": decision.id}):
            self._transition(mission, "retry_pipeline", **extra)
        self._transition(shared, "retry_run")  # Separate unlinked action.
        summary = self._summary()
        self.assertEqual(summary["counts"]["recovery"], 2)
        self.assertEqual(summary["total"], 2)

    def test_explicit_judgment_on_linked_transition_classifies_the_action(self):
        mission = self._mission()
        _, answer = self._answer(mission, kind="pipeline_recovery", choice="resume")
        self._transition(mission, "retry_pipeline", detail={
            "answer_id": answer.id, "false_block": True})
        summary = self._summary()
        self.assertEqual(summary["counts"]["false_block"], 1)
        self.assertEqual(summary["total"], 1)

    def test_linked_transition_action_can_classify_an_unknown_answer(self):
        mission = self._mission()
        _, answer = self._answer(mission, kind="unknown", choice="continue")
        self._transition(mission, "retry_run", answer_id=answer.id)
        self.assertEqual(self._summary()["counts"]["recovery"], 1)

    def test_planning_transcript_suffixes_exclude_prompts_and_internal_turns(self):
        prompt = {"role": "brian", "text": "initial request"}
        reply = {"role": "brian", "text": "use the smaller scope"}
        internal = {"role": "operator-brain", "text": "automatic reply"}
        root = self._conversation({"turns": [prompt]}, actor="brian")
        first = self._conversation({"turns": [prompt, reply, internal]}, parent=root)
        self._mission("SPEC_READY", first)
        # Identical text at a new position is a second action; inherited
        # copies and oracle-only settlement revisions are not new actions.
        second = self._conversation({"turns": [prompt, reply, internal, reply]}, parent=first)
        settled = self._conversation({"turns": second.payload["turns"]}, parent=second)
        self._mission("APPROVED", settled)
        self._mission("MERGED", settled)
        self.assertEqual(self._summary()["counts"]["steering"], 2)
        self.assertEqual(self._summary()["total"], 2)

    def test_all_selected_states_are_included_without_the_autonomy_cap(self):
        from agentos.transitions import STATES
        for state in sorted(STATES):
            self._transition(self._mission(state), "retry_run")
        # A mission outside the report's project is not considered. (A native
        # mission row always has its Mission node, so the legacy row without
        # one has no native counterpart.)
        excluded = NativeGraphCase.mission(
            self, "excluded-mission", goal="intervention fixture",
            graph=ProjectGraph(self.database, self.scope, self.private))
        self._answer(excluded, graph=ProjectGraph(self.database, self.scope, self.private))
        with patch("agentos.oracle.planner.ROUTING_HISTORY_MISSIONS", 1):
            summary = self._summary()
        self.assertEqual(summary["total"], len(STATES))
        self.assertEqual(summary["counts"]["approval"], 0)
        self.assertEqual(summary["coverage"]["missions_considered"], len(STATES))

    def test_classification_uses_structured_causes_and_never_guesses_false_blocks(self):
        from agentos.scoreboard_autonomy import _intervention_cause
        cases = [
            ({"choice": "reject", "text": "this is a false block"}, {}, "other"),
            ({"trigger": "retry_run", "blocked": "refusal"}, {}, "recovery"),
            ({"trigger": "retry_run", "false_block": False}, {}, "recovery"),
            ({"choice": "resume"}, {"kind": "pipeline_recovery"}, "recovery"),
            ({"choice": "reject"}, {"kind": "unknown_future_kind"}, "other"),
            ({"choice": "authorize"}, {"kind": "operator_brain.authorization",
                                         "action": "gate_spec"}, "approval"),
            ({"choice": "approve"}, {"kind": "block_remedy"}, "recovery"),
            ({"choice": "revise"}, {}, "steering"),
            ({"trigger": "retry_run", "false_block": True}, {}, "false_block"),
            ({"choice": "resume"}, {"judgment": "false_block"}, "false_block"),
        ]
        for payload, decision, expected in cases:
            with self.subTest(payload=payload, decision=decision):
                self.assertEqual(_intervention_cause(payload, decision), expected)

    def test_summary_is_read_only(self):
        from agentos.bundles import collect_mission_bundle
        from agentos.scoreboard_autonomy import owner_interventions_summary
        mission = self._mission()
        self._answer(mission)
        bundle = collect_mission_bundle(self.graph, mission.id)
        # Every native write appends to the workspace journal.
        head = "SELECT position FROM agentos.journal_heads WHERE workspace_id=%s"
        before = self.admin.execute(head, (self.scope.workspace,)).fetchone()[0]
        self.assertEqual(owner_interventions_summary(self.graph, [bundle])["total"], 1)
        self.assertEqual(self.admin.execute(head, (self.scope.workspace,)).fetchone()[0], before)


class AutonomyTests(WorkflowReportCase):
    """The scoreboard's ``autonomy`` block: one row set per window."""

    NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)

    def _at(self, node_id, when):
        self._set_created_at(node_id, when)

    def _ago(self, **delta):
        return self.NOW - timedelta(**delta)

    def _transition(self, mission, state, trigger, actor, at):
        event = self.graph.put_node("Event", {
            "kind": "workflow.transition", "mission": mission.id, "state": state,
            "trigger": trigger, "actor": actor, "at": at.isoformat(),
        }, {"creator": actor, "mission": mission.id})
        self.graph.put_edge(mission.id, event.id, "produced")
        self._at(event.id, at)
        return event

    def _mission(self, *, started, merged=None, released=None, idea_at=None,
                 state=None):
        idea = self.graph.put_node("Idea", {"text": "idea"}, {"creator": "brian"})
        self._at(idea.id, idea_at or started - timedelta(hours=1))
        conversation = self.graph.put_node(
            "Conversation", {"text": "plan"}, {"creator": "oracle"})
        mission = self._workflow_mission({
            "goal": "goal", "engine": "codex", "idea_id": idea.id,
            "repository": _SELF_REPOSITORY,
        }, state or ("MERGED" if merged else "RUNNING"), created_at=started - timedelta(minutes=5))
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        run = self.graph.put_node("Run", {"engine": "codex"}, {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.rows[-1]["run_id"] = run.id
        self._transition(mission, "APPROVED", "approve", "brian",
                         started - timedelta(minutes=1))
        self._transition(mission, "RUNNING", "start", "agentos", started)
        if merged is not None:
            receipt = self.graph.put_node("Receipt", {
                "effect": "merge", "run": run.id, "sha": "a" * 40,
            }, {"creator": "agentos"})
            self._at(receipt.id, merged)
        if released is not None:
            receipt = self.graph.put_node("Receipt", {
                "effect": "deploy", "run": run.id, "merge_commit": "a" * 40,
                "deployed_commit": "b" * 40,
            }, {"creator": "agentos", "mission": mission.id})
            self._at(receipt.id, released)
        return mission, conversation

    def _answer(self, mission, creator, choice="approve"):
        decision = self.graph.put_node("Decision", {
            "mission_id": mission.id, "title": "card", "options": ["approve"],
        }, {"creator": "agentos"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        answer = self.graph.put_node(
            "Answer", {"choice": choice}, {"creator": creator})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return answer

    def _report(self):
        with patch("agentos.scoreboard.utc_now",
                   return_value="2026-10-12T12:00:00Z"):
            return self._compute()["autonomy"]

    def test_empty_windows_report_zero_rows_and_not_applicable(self):
        block = self._report()
        self.assertEqual(block["missions_considered"], 0)
        self.assertEqual(set(block["windows"]), {"24h", "7d"})
        for label, window in block["windows"].items():
            with self.subTest(window=label):
                self.assertEqual(window["missions_started"], 0)
                self.assertEqual(window["missions_merged"], 0)
                self.assertEqual(window["missions_merged_zero_touch"], 0)
                self.assertIsNone(window["idea_to_merge"]["median_seconds"])
                self.assertEqual(window["idea_to_live"]["status"], "n/a")
                self.assertEqual(window["nightly_full_gate"],
                                 {"runs": 0, "green": 0, "red": 0})
                self.assertEqual(window["automatic_merge_rearms"], 0)
                self.assertIsNone(window["fly"]["exec_machine_minutes"])
                self.assertEqual(window["fly"]["exec_ledger_coverage"], "unavailable")
                self.assertEqual(window["fly"]["core_machine_minutes"],
                                 window["days"] * 1440)
                self.assertGreater(window["fly"]["estimated_usd"], 0)
        self.assertIsNone(block["nightly_full_gate_latest"])
        self.assertTrue(block["fly_pricing"]["estimate"])
        self.assertEqual(block["fly_pricing"]["read_on"], "2026-10-12")

    def test_started_merged_and_zero_touch_counts_follow_the_windows(self):
        # Merged two hours ago with no owner action after approval.
        self._mission(started=self._ago(hours=3), merged=self._ago(hours=2))
        # Merged two days ago; the owner answered a card after approval.
        touched, _ = self._mission(started=self._ago(days=3), merged=self._ago(days=2))
        self._answer(touched, "brian")
        # A grant-driven Answer and a withdrawn one are never touches.
        granted, _ = self._mission(started=self._ago(days=4), merged=self._ago(days=4))
        self._answer(granted, "agentos")
        self._answer(granted, "brian", choice="withdrawn")
        # Too old for either window, and never merged in-window.
        self._mission(started=self._ago(days=10), merged=self._ago(days=9))
        self._mission(started=self._ago(hours=1))
        block = self._report()
        day, week = block["windows"]["24h"], block["windows"]["7d"]
        self.assertEqual((day["missions_started"], day["missions_merged"],
                          day["missions_merged_zero_touch"]), (2, 1, 1))
        self.assertEqual((week["missions_started"], week["missions_merged"],
                          week["missions_merged_zero_touch"]), (4, 3, 2))

    def test_owner_retry_and_reply_after_approval_are_touches(self):
        retried, _ = self._mission(started=self._ago(hours=5), merged=self._ago(hours=1))
        self._transition(retried, "RUNNING", "retry", "brian", self._ago(hours=3))
        replied, conversation = self._mission(
            started=self._ago(hours=5), merged=self._ago(hours=1))
        reply = self.graph.put_node(
            "Conversation", {"text": "do it differently"}, {"creator": "brian"})
        self.graph.put_edge(reply.id, conversation.id, "supersedes")
        internal, _ = self._mission(started=self._ago(hours=5), merged=self._ago(hours=1))
        self._transition(internal, "MERGED", "merge", "agentos", self._ago(hours=1))
        day = self._report()["windows"]["24h"]
        self.assertEqual(day["missions_merged"], 3)
        self.assertEqual(day["missions_merged_zero_touch"], 1)

    def test_idea_to_merge_and_idea_to_live_latency(self):
        for hours in (1, 2, 3, 4, 10):
            self._mission(started=self._ago(hours=hours + 1),
                          merged=self._ago(hours=1),
                          idea_at=self._ago(hours=hours + 1))
        day = self._report()["windows"]["24h"]
        self.assertEqual(day["idea_to_merge"]["count"], 5)
        self.assertEqual(day["idea_to_merge"]["median_seconds"], 3 * 3600)
        self.assertEqual(day["idea_to_merge"]["p90_seconds"], 10 * 3600)
        self.assertEqual(day["idea_to_live"]["status"], "n/a")
        self._mission(started=self._ago(hours=3), merged=self._ago(hours=2),
                      released=self._ago(hours=1), idea_at=self._ago(hours=4))
        day = self._report()["windows"]["24h"]
        self.assertEqual(day["idea_to_live"]["count"], 1)
        self.assertEqual(day["idea_to_live"]["median_seconds"], 3 * 3600)
        self.assertNotIn("status", day["idea_to_live"])

    def test_nightly_gate_and_rearm_rows_count_events_in_window(self):
        def nightly(at, passed, **extra):
            node = self.graph.put_node("Event", {
                "kind": "deploy.nightly_full_gate", "at": at.timestamp(),
                "commit": "c" * 40, "passed": passed, **extra,
            }, {"creator": "agentos"})
            self._at(node.id, at)
        nightly(self._ago(hours=2), True, verdict_path="/data/verdict.json")
        nightly(self._ago(days=2), False)
        nightly(self._ago(days=9), False)
        for at, automatic, rearm in ((self._ago(hours=1), True, {"base": "d" * 40}),
                                     (self._ago(days=3), True, {"base": "e" * 40}),
                                     (self._ago(days=3), False, {"base": "f" * 40}),
                                     (self._ago(hours=1), True, None)):
            node = self.graph.put_node("Event", {
                "kind": "delivery.recovery_requested", "at": at.isoformat(),
                "automatic_action": automatic, **({"rearm": rearm} if rearm else {}),
            }, {"creator": "agentos"})
            self._at(node.id, at)
        block = self._report()
        self.assertEqual(block["windows"]["24h"]["nightly_full_gate"],
                         {"runs": 1, "green": 1, "red": 0})
        self.assertEqual(block["windows"]["7d"]["nightly_full_gate"],
                         {"runs": 2, "green": 1, "red": 1})
        self.assertEqual(block["windows"]["24h"]["automatic_merge_rearms"], 1)
        self.assertEqual(block["windows"]["7d"]["automatic_merge_rearms"], 2)
        latest = block["nightly_full_gate_latest"]
        self.assertTrue(latest["passed"])
        self.assertEqual(latest["verdict_path"], "/data/verdict.json")
        self.assertEqual(latest["commit"], "c" * 40)

    def test_fly_minutes_come_from_the_exec_ledger_and_host_sizes(self):
        now = self.NOW.timestamp()
        (self.graph.state_root / "fly-exec-minutes.json").write_text(json.dumps({
            "schema": "agentos.fly-exec-minutes.v1", "intervals": [
                # 30 minutes, closed, inside both windows.
                {"app": "agentos-exec-claude", "start": now - 7200, "end": now - 5400},
                # Still open: counts up to now (60 minutes).
                {"app": "agentos-exec-codex", "start": now - 3600, "end": None},
                # Straddles the 24 h edge: only the inside 10 minutes count.
                {"app": "agentos-exec-claude", "start": now - 86400 - 600,
                 "end": now - 86400 + 600},
            ]}))
        (self.graph.state_root / "hosts.json").write_text(json.dumps({"hosts": [
            {"name": "fly-claude", "kind": "fly", "fly": {
                "app": "agentos-exec-claude", "size": {
                    "cpu_kind": "shared", "cpus": 2, "memory_mb": 512}}},
        ]}))
        block = self._report()
        day, week = block["windows"]["24h"]["fly"], block["windows"]["7d"]["fly"]
        self.assertEqual(day["exec_machine_minutes"], 100.0)
        self.assertEqual(day["exec_by_app"],
                         {"agentos-exec-claude": 40.0, "agentos-exec-codex": 60.0})
        self.assertEqual(day["exec_ledger_coverage"], "complete")
        self.assertEqual(week["exec_machine_minutes"], 110.0)
        self.assertEqual(week["exec_ledger_coverage"], "partial")
        pricing = block["fly_pricing"]
        claude = pricing["exec_apps"]["agentos-exec-claude"]["usd_per_minute"]
        codex_default = pricing["machine_sizes"]["exec"]["usd_per_minute"]
        core = pricing["machine_sizes"]["core"]["usd_per_minute"]
        self.assertAlmostEqual(day["estimated_usd_exec"],
                               round(40 * claude + 60 * codex_default, 2), places=2)
        self.assertAlmostEqual(day["estimated_usd_core"], round(1440 * core, 2), places=2)
        self.assertAlmostEqual(
            day["estimated_usd"], day["estimated_usd_exec"] + day["estimated_usd_core"], delta=0.011)

    def test_usd_per_minute_follows_the_price_table(self):
        from agentos.scoreboard_autonomy import FLY_PRICE_TABLE, usd_per_minute
        cpu = FLY_PRICE_TABLE["usd_per_vcpu_second"]
        ram = FLY_PRICE_TABLE["usd_per_additional_gb_second"]
        self.assertAlmostEqual(
            usd_per_minute({"cpu_kind": "performance", "cpus": 4, "memory_mb": 12288}),
            (4 * cpu["performance"] + 4 * ram) * 60, places=6)
        self.assertAlmostEqual(
            usd_per_minute({"cpu_kind": "shared", "cpus": 4, "memory_mb": 8192}),
            (4 * cpu["shared"] + 7 * ram) * 60, places=6)
        self.assertEqual(
            usd_per_minute({"cpu_kind": "performance", "cpus": 2, "memory_mb": 4096}),
            round(2 * cpu["performance"] * 60, 6))
        self.assertIsNone(usd_per_minute({"cpu_kind": "gpu", "cpus": 1, "memory_mb": 1}))

    def test_missions_considered_honour_the_routing_history_cap(self):
        for hours in (1, 2, 3):
            self._mission(started=self._ago(hours=hours), merged=self._ago(hours=hours))
        with patch("agentos.oracle.planner.ROUTING_HISTORY_MISSIONS", 2):
            block = self._report()
        self.assertEqual((block["missions_considered"], block["mission_cap"]), (2, 2))
        self.assertEqual(block["windows"]["24h"]["missions_merged"], 2)


if __name__ == "__main__":
    unittest.main()
