"""Owner effort: whole minutes by category on one Mission, never estimated."""

from __future__ import annotations

import argparse
import io
import json
from io import BytesIO
from contextlib import redirect_stdout
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import owner_effort, server
from agentos.cli import main as agentos_main
from agentos.storage.graph import GraphStore
from agentos.principals import READ_ONLY_SCOPE
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from tests import factories
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())

AGENT = "/api/agent/v1/missions/{}/owner-effort"
BROWSER = "/api/v1/missions/{}/owner-effort"


class FakeRequest:
    """Just enough of the HTTP handler for the route table and _owner_actor."""

    route_deps = SimpleNamespace(ts_identity=None)

    def __init__(self, command, *, body=None, principal=None, actor=None, browser_actor=None):
        self.command = command
        self._send_json = mock.Mock()
        self._native_browser_actor = browser_actor
        self._post_ctx = SimpleNamespace(body=body or {}, actor=actor, principal=principal,
                                         bearer_actor=None, result=None, result_status=200)


class OwnerEffortCase(factories.NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = SimpleNamespace(graph=self.graph)
        self.mission = self.graph.put_node("Mission", {"goal": "ship it", "state": "MERGED"},
                                           {"creator": "fixture"}).id

    def effort_events(self):
        return [node for node in self.graph.nodes_of_type("Event", limit=1000)
                if node.payload.get("kind") == owner_effort.KIND]

    def agent_post(self, body, *, owner=True, mission=None):
        request = FakeRequest("POST", body=body, actor="owner-phone",
                              principal=SimpleNamespace(principal_id="owner-phone", owner=owner))
        self.assertTrue(server._dispatch_post_route(
            request, self.service, urlsplit(AGENT.format(mission or self.mission)), server._AUTH_AGENT))
        request._send_json.assert_not_called()
        return request._post_ctx.result_status, request._post_ctx.result

    def browser_post(self, body, *, mission=None):
        request = FakeRequest("POST", body=body, browser_actor="owner@example.com")
        self.assertTrue(server._dispatch_post_route(
            request, self.service, SimpleNamespace(path=BROWSER.format(mission or self.mission), query=""),
            server._AUTH_BROWSER))
        call = request._send_json.call_args
        return call.kwargs.get("status", 200), call.args[0]

    def get(self, template, *, mission=None, auth=server._AUTH_AGENT):
        request = FakeRequest("GET")
        self.assertTrue(server._dispatch_get_route(
            request, self.service, urlsplit(template.format(mission or self.mission)), auth))
        call = request._send_json.call_args
        return call.kwargs.get("status", 200), call.args[0]


class ApiTest(OwnerEffortCase):
    def test_agent_and_browser_posts_each_record_one_entry_and_get_returns_totals(self):
        status, result = self.agent_post({"minutes": 15, "category": "review", "note": " read the diff "})
        self.assertEqual(status, 200)
        self.assertEqual(result["recorded"]["minutes"], 15)
        self.assertEqual(result["recorded"]["actor"], "owner-phone")
        self.assertEqual(result["recorded"]["note"], "read the diff")
        self.assertEqual(len(self.effort_events()), 1)

        status, result = self.browser_post({"minutes": 20, "category": "planning", "actor": "ignored"})
        self.assertEqual(status, 200)
        self.assertEqual(result["recorded"]["actor"], "owner@example.com")
        self.assertIsNone(result["recorded"]["note"])
        self.assertEqual(len(self.effort_events()), 2)
        self.agent_post({"minutes": 5, "category": "review"})

        for template, auth in ((AGENT, server._AUTH_AGENT), (BROWSER, server._AUTH_BROWSER)):
            status, read = self.get(template, auth=auth)
            self.assertEqual(status, 200)
            self.assertEqual(read["status"], "recorded")
            self.assertEqual([(entry["minutes"], entry["category"]) for entry in read["entries"]],
                             [(15, "review"), (20, "planning"), (5, "review")])
            self.assertEqual(read["minutes_by_category"], {
                "planning": 20, "review": 20, "approval": None, "steering": None,
                "recovery": None, "other": None})
            self.assertEqual(read["total_minutes"], 40)
            self.assertEqual(read, owner_effort.read(self.graph, self.mission))

    def test_each_entry_is_an_owner_effort_event_derived_from_the_mission(self):
        self.agent_post({"minutes": 600, "category": "other"})
        [event] = self.effort_events()
        self.assertEqual(event.payload["mission_id"], self.mission)
        self.assertEqual(event.provenance["creator"], "owner-phone")
        self.assertEqual([node.id for _edge, node in
                          self.graph.neighbors(event.id, edge_type="derived_from", direction="out")],
                         [self.mission])

    def test_refusals_are_named_and_record_nothing(self):
        cases = [
            ({"category": "review"}, 400, "owner_effort.minutes_required"),
            ({"minutes": None, "category": "review"}, 400, "owner_effort.minutes_required"),
            ({"minutes": 0, "category": "review"}, 400, "owner_effort.minutes_out_of_range"),
            ({"minutes": -5, "category": "review"}, 400, "owner_effort.minutes_out_of_range"),
            ({"minutes": 601, "category": "review"}, 400, "owner_effort.minutes_out_of_range"),
            ({"minutes": 1.5, "category": "review"}, 400, "owner_effort.minutes_not_integer"),
            ({"minutes": 15.0, "category": "review"}, 400, "owner_effort.minutes_not_integer"),
            ({"minutes": "15", "category": "review"}, 400, "owner_effort.minutes_not_integer"),
            ({"minutes": True, "category": "review"}, 400, "owner_effort.minutes_not_integer"),
            ({"minutes": 15}, 400, "owner_effort.category_required"),
            ({"minutes": 15, "category": "coding"}, 400, "owner_effort.category_unknown"),
            ({"minutes": 15, "category": "Review"}, 400, "owner_effort.category_unknown"),
            ({"minutes": 15, "category": "review", "note": 7}, 400, "owner_effort.note_invalid"),
        ]
        for body, expected_status, code in cases:
            for post in (self.agent_post, self.browser_post):
                with self.subTest(body=body, surface=post.__name__):
                    status, result = post(body)
                    self.assertEqual((status, result["error"]), (expected_status, code))
                    self.assertTrue(result["detail"])
        decision = self.graph.put_node("Decision", {"kind": "mission_approval"}, {"creator": "fixture"}).id
        for post in (self.agent_post, self.browser_post):
            for mission in ("01UNKNOWNMISSION", decision):
                status, result = post({"minutes": 15, "category": "review"}, mission=mission)
                self.assertEqual((status, result["error"]), (404, "owner_effort.mission_not_found"))
        status, result = self.agent_post({"minutes": 15, "category": "review"}, owner=False)
        self.assertEqual((status, result["error"]), (403, "owner_effort.owner_required"))
        self.assertEqual(self.effort_events(), [])
        self.assertEqual(self.get(AGENT)[1]["status"], "unrecorded")
        self.assertEqual(self.get(AGENT, mission="01UNKNOWNMISSION")[0], 404)

    def test_unrecorded_mission_reads_null_even_with_approval_and_transition_timestamps(self):
        mission = self.graph.put_node("Mission", {
            "goal": "busy", "state": "MERGED", "approved_at": "2026-11-01T10:00:00Z",
            "updated_at": "2026-11-01T12:30:00Z"}, {"creator": "fixture"}).id
        decision = self.graph.put_node("Decision", {"kind": "mission_approval", "mission_id": mission},
                                       {"creator": "fixture"})
        self.graph.put_edge(decision.id, mission, "decides")
        answer = self.graph.put_node("Answer", {"choice": "approve", "at": "2026-11-01T10:05:00Z"},
                                     {"creator": "owner"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        for at, state in (("2026-11-01T10:06:00Z", "RUNNING"), ("2026-11-01T12:30:00Z", "MERGED")):
            event = self.graph.put_node("Event", {"kind": "mission.transition", "to": state, "at": at},
                                        {"creator": "worker"})
            self.graph.put_edge(event.id, mission, "derived_from")
        for template, auth in ((AGENT, server._AUTH_AGENT), (BROWSER, server._AUTH_BROWSER)):
            status, read = self.get(template, mission=mission, auth=auth)
            self.assertEqual(status, 200)
            self.assertEqual(read["status"], "unrecorded")
            self.assertIsNone(read["total_minutes"])
            self.assertEqual(read["entries"], [])
            self.assertEqual(set(read["minutes_by_category"].values()), {None})


class FalseBlockApiTest(OwnerEffortCase):
    """Run authenticated handler requests entirely in memory, without a socket."""

    def setUp(self):
        super().setUp()
        self.service.state_root = self.root
        self.service.startup_canaries_ready = True
        # Native HTTP authority: each bearer token belongs to an enrolled
        # legacy-agent principal with a project membership. Only the owner's
        # credential carries the owner flag; the reader's token is read-only.
        workspace, credentials = self.scope.workspace, CredentialAdmin(self.admin, self.scope.workspace)
        self.tokens = {}
        for name, scope, role in (("owner-phone", "full", "owner"), ("worker", "full", "owner"),
                                  ("reader", READ_ONLY_SCOPE, "reader")):
            person = self.identities.person(workspace, name)
            principal = self.identities.principal(workspace, person, provider="legacy-agent-api", subject=name)
            self.identities.membership(workspace, self.project, principal, role)
            # Credential hashes are unique across the shared cluster.
            self.tokens[name] = f"false-block-{name}-{self.id()}"
            credentials.enroll(name, self.tokens[name], scope=scope)
        credentials.set_owner("owner-phone", True)

        def compose(_base, scope, project):
            service = SimpleNamespace(graph=ProjectGraph(self.database, scope, project), state_root=self.root,
                                      notifier=mock.Mock(**{"close.return_value": False}))
            return service, mock.Mock()

        self.enterContext(mock.patch("agentos.storage.http_contexts.compose", side_effect=compose))
        self.enterContext(mock.patch.multiple(server, GitHubWebhookReceiver=mock.DEFAULT,
                                              RepositoryRegistry=mock.DEFAULT))
        self.handler = server.make_handler(self.service, mock.Mock(), ts_identity=None, _build_identity={},
                                           **http_authority(self.graph))
        self.addCleanup(self.handler.close_contexts)
        self.run = self.graph.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        self.graph.put_edge(self.mission, self.run.id, "executed_as")

    def request(self, method="POST", *, body=None, identity="owner-phone", mission=None):
        handler = object.__new__(self.handler)
        handler.command, handler.path = method, f"/api/agent/v1/missions/{mission or self.mission}/false-blocks"
        raw = json.dumps(body or {}).encode()
        handler.headers = {"Content-Length": str(len(raw))}
        if identity is not None:
            handler.headers["Authorization"] = "Bearer " + self.tokens.get(identity, "invalid-token")
        handler.client_address, handler.rfile = ("127.0.0.1", 12345), BytesIO(raw)
        replies = []
        handler._send_json_raw = lambda payload, status=200, **kw: replies.append((status, json.loads(payload)))
        getattr(handler, "do_" + method)()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def refusal(self, source, **overrides):
        if source == "review":
            artifact = self.graph.put_node("Review", {"approve": False, "blockers": ["wrong"], **overrides},
                                           {"creator": "overseer"})
            self.graph.put_edge(self.run.id, artifact.id, "reviewed_by")
        else:
            pr = self.graph.put_node("PullRequest", {"url": "https://example.test/pr/1"}, {"creator": "agentos"})
            self.graph.put_edge(self.run.id, pr.id, "delivered_as")
            artifact = self.graph.put_node("Receipt", {"effect": "prospective_merge_gate", "run": self.run.id,
                "disposition": "canonical_gate_failed", **overrides}, {"creator": "agentos"})
            self.graph.put_edge(artifact.id, pr.id, "receipt_of")
        return artifact

    def body(self, source="review", **overrides):
        return {"source": source, "refusal_id": self.refusal(source).id,
                "explanation": " The fixture was stale ", **overrides}

    def judgments(self):
        return list(self.graph.iter_type("Event", payload={"kind": owner_effort.FALSE_BLOCK_KIND}))

    def test_both_sources_record_authenticated_fields_and_evidence_links_and_deduplicate(self):
        expected = []
        for source in ("gate", "review"):
            body = self.body(source, actor="spoof", at="spoof")
            at = "2026-11-15T01:02:03Z"
            with mock.patch.object(owner_effort, "utc_now", return_value=at):
                status, result = self.request(body=body)
            self.assertEqual(status, 200)
            entry = result["recorded"]
            self.assertEqual(entry, {"id": entry["id"], "mission_id": self.mission, "source": source,
                "refusal_id": body["refusal_id"], "explanation": "The fixture was stale",
                "actor": "owner-phone", "at": at})
            expected.append(entry)
            before = self.graph.project_mutation_token()
            duplicate = self.request(body={**body, "explanation": "Changed on retry"})
            self.assertEqual(duplicate, (200, result))
            self.assertEqual(self.graph.project_mutation_token(), before)
            links = {node.id for _, node in self.graph.neighbors(entry["id"], edge_type="derived_from")}
            self.assertEqual(links, {self.mission, body["refusal_id"]})
        for identity in self.tokens:
            self.assertEqual(self.request("GET", identity=identity),
                             (200, {"mission_id": self.mission, "entries": expected, "count": 2}))
        self.assertEqual(len(self.judgments()), 2)
        self.assertEqual({node.provenance["creator"] for node in self.judgments()}, {"owner-phone"})
        self.assertEqual(owner_effort.read(self.graph, self.mission)["entries"], [])

    def test_authentication_and_owner_scope_precede_recording(self):
        body = self.body()
        # A request without a bearer token falls to the native browser sign-in
        # check, which refuses it as identity_required (403).
        for identity, status in ((None, 403), ("invalid", 401), ("reader", 403), ("worker", 403)):
            with self.subTest(identity=identity):
                self.assertEqual(self.request(body=body, identity=identity)[0], status)
        self.assertEqual(self.request("GET", identity=None), (403, {"error": "identity_required", "detail": ""}))
        self.assertEqual(self.judgments(), [])

    def test_invalid_inputs_and_missing_missions_record_nothing(self):
        body = self.body()
        for explanation in (None, "", " \n\t", 17, True, [], {}, "x" * 2001):
            status, result = self.request(body={**body, "explanation": explanation})
            self.assertEqual((status, result["error"]), (400, "false_block.explanation_invalid"))
        for source in (None, "Review", "other", [], {}):
            status, result = self.request(body={**body, "source": source})
            self.assertEqual((status, result["error"]), (400, "false_block.source_invalid"))
        for refusal_id in (None, "", "missing", [], {}):
            status, result = self.request(body={**body, "refusal_id": refusal_id})
            self.assertEqual((status, result["error"]), (404, "false_block.refusal_not_found"))
        for mission in ("missing", self.run.id):
            for method in ("GET", "POST"):
                status, result = self.request(method, body=body, mission=mission)
                self.assertEqual((status, result["error"]), (404, "false_block.mission_not_found"))
        self.assertEqual(self.judgments(), [])
        self.assertEqual(self.request("GET")[1]["count"], 0)

    def test_non_refusals_wrong_sources_and_unlinked_or_foreign_artifacts_are_rejected(self):
        artifacts = [("review", self.refusal("review", approve=True)),
                     ("review", self.refusal("review", approve=None)),
                     ("review", self.refusal("review", checkpoint=True)),
                     ("review", self.refusal("review", shadow=True)),
                     ("gate", self.refusal("gate", disposition="green")),
                     ("gate", self.refusal("gate", disposition=None)),
                     ("gate", self.refusal("gate", disposition="")),
                     ("gate", self.refusal("gate", effect="merge")),
                     ("gate", self.refusal("gate", run="foreign-run")),
                     ("gate", self.refusal("review")), ("review", self.refusal("gate"))]
        for source in ("gate", "review"):
            unlinked = self.graph.put_node("Review" if source == "review" else "Receipt",
                {"approve": False, "effect": "prospective_merge_gate", "run": self.run.id,
                 "disposition": "canonical_gate_failed"}, {"creator": "fixture"})
            artifacts.append((source, unlinked))
            foreign = self.refusal(source)
            # A different Mission has no links to the artifact's Run.
            other = self.graph.put_node("Mission", {"goal": "other"}, {"creator": "fixture"}).id
            self.assertEqual(self.request(body={"source": source, "refusal_id": foreign.id,
                "explanation": "wrong Mission"}, mission=other)[0], 409)
        for source, artifact in artifacts:
            with self.subTest(source=source, artifact=artifact.id):
                status, result = self.request(body={"source": source, "refusal_id": artifact.id,
                                                   "explanation": "unrelated"})
                self.assertEqual((status, result["error"]), (409, "false_block.refusal_invalid"))
        self.assertEqual(self.judgments(), [])

    def test_judgment_links_roll_back_together(self):
        body = self.body()
        append_edge = GraphStore.put_edge
        def fail_evidence_link(store, src, dst, relation, **options):
            if dst == body["refusal_id"]:
                raise RuntimeError("fixture write failure")
            return append_edge(store, src, dst, relation, **options)
        # The judgment and its links append through one native transaction.
        with mock.patch.object(GraphStore, "put_edge", autospec=True, side_effect=fail_evidence_link):
            with self.assertRaisesRegex(RuntimeError, "fixture write failure"):
                owner_effort.record_false_block(self.graph, self.mission, actor="owner-phone", **body)
        self.assertEqual(self.judgments(), [])
        self.assertEqual(self.request("GET")[1]["count"], 0)


class CliTest(OwnerEffortCase):
    def parse(self, *argv):
        parser = argparse.ArgumentParser()
        owner_effort.add_cli(parser.add_subparsers(dest="command"))
        return parser.parse_args(["effort", *argv])

    def run_cli(self, *argv):
        out = io.StringIO()
        code = owner_effort.cli(self.parse(*argv), graph_opener=lambda: self.graph, out=out)
        return code, json.loads(out.getvalue())

    def test_record_then_show_matches_the_api_get(self):
        code, result = self.run_cli("record", self.mission, "--minutes", "25", "--category", "steering",
                                    "--note", "redirected scope")
        self.assertEqual(code, 0)
        self.assertEqual((result["recorded"]["minutes"], result["recorded"]["category"]), (25, "steering"))
        self.agent_post({"minutes": 10, "category": "approval"})
        code, shown = self.run_cli("show", self.mission)
        self.assertEqual(code, 0)
        self.assertEqual(shown, self.get(AGENT)[1])
        self.assertEqual(shown["total_minutes"], 35)
        self.assertEqual(shown["minutes_by_category"]["steering"], 25)

    def test_cli_refusals_are_named_and_record_nothing(self):
        cases = [((), "owner_effort.minutes_required"), (("--minutes", "0"), "owner_effort.minutes_out_of_range"),
                 (("--minutes", "-3"), "owner_effort.minutes_out_of_range"),
                 (("--minutes", "601"), "owner_effort.minutes_out_of_range"),
                 (("--minutes", "1.5"), "owner_effort.minutes_not_integer"),
                 (("--minutes", "ten"), "owner_effort.minutes_not_integer")]
        for minutes, code_name in cases:
            with self.subTest(minutes=minutes):
                code, result = self.run_cli("record", self.mission, *minutes, "--category", "review")
                self.assertEqual((code, result["error"]), (1, code_name))
        code, result = self.run_cli("record", self.mission, "--minutes", "5", "--category", "lunch")
        self.assertEqual((code, result["error"]), (1, "owner_effort.category_unknown"))
        code, result = self.run_cli("record", self.mission, "--minutes", "5")
        self.assertEqual((code, result["error"]), (1, "owner_effort.category_required"))
        code, result = self.run_cli("record", "01UNKNOWNMISSION", "--minutes", "5", "--category", "review")
        self.assertEqual((code, result["error"]), (1, "owner_effort.mission_not_found"))
        self.assertEqual(self.effort_events(), [])
        code, shown = self.run_cli("show", self.mission)
        self.assertEqual((code, shown["status"], shown["total_minutes"]), (0, "unrecorded", None))

    def test_agentos_effort_dispatches_through_the_main_cli(self):
        # The main CLI opens this disposable project from the state root's
        # native configuration.
        self.configure_native_state(self.root / "state")
        mission = self.graph.put_node("Mission", {"goal": "cli"}, {"creator": "fixture"}).id

        def run(*argv):
            out = io.StringIO()
            with redirect_stdout(out):
                code = agentos_main(["effort", *argv])
            return code, json.loads(out.getvalue())

        self.assertEqual(run("show", mission)[1]["status"], "unrecorded")
        code, result = run("record", mission, "--minutes", "12", "--category", "recovery")
        self.assertEqual((code, result["total_minutes"]), (0, 12))
        code, shown = run("show", mission)
        self.assertEqual(code, 0)
        self.assertEqual(shown, owner_effort.read(self.graph, mission))
        self.assertEqual(shown["minutes_by_category"]["recovery"], 12)


if __name__ == "__main__":
    unittest.main()
