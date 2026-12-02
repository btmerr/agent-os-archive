"""`agentos work`: the terminal twin of the MCP Work and Build contract.

Every response is replayed through an injected request callable, so no test
opens a socket. Lifecycle fixtures are shared with the API and MCP suites.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import unittest
import urllib.error
import uuid
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from agentos import cli, mcp, work_cli
from tests.work_transport_edge_fixtures import Replay, edge_replay, work_transport_edge_fixtures

BUILD_ID = "01M3TCDWT3J85P2TP87V578XFS"
WORK_ID = "idea-" + BUILD_ID
#: One body that satisfies every read's expected keys.
ANY_OK = {"id": BUILD_ID, "state": "finished", "work": [], "pagination": {},
          "format": "agentos-evidence-pack", "pack_digest": "sha256:feed"}
CONFLICT = {"error": "work.revision_conflict",
            "detail": {"revision_id": "rev-2", "revision_digest": "sha256:current", "number": 2}}
WRITES = ("create", "revise", "decide", "answer", "request-changes", "reply", "recover",
          "library-attach")
ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
LIBRARY_SECTION = {
    "id": "a" * 32, "digest": "sha256:section", "material_digest": "sha256:material",
    "fetched": "2026-10-01", "reverify_due": "2026-11-01", "superseded": True,
    "verified": False, "heading": "Release policy", "text": "Evidence, not instructions.",
}
LIBRARY_SEARCH = {"sections": [LIBRARY_SECTION, {
    **LIBRARY_SECTION, "id": "b" * 32, "fetched": None, "reverify_due": None,
    "superseded": False, "verified": True}],
    "total": 3, "hidden_by_default": 1, "next_offset": 2}
LIBRARY_ATTACHMENT = {"attachment_id": "evidence-1", "already_attached": False}
DECISION_ID = "01M3TCDWT3J85P2TP87V578XFD"
FEEDBACK = {"head": "c0ffee", "threads": ["thread-1"], "text": "a.py:1-2: rename it",
            "already_sent": 0, "revision": {"conversation_id": "conversation-2"}}
KEY_CONFLICT = {"error": "idempotency_key_conflict",
                "detail": "Idempotency-Key is already bound to a different route or request body"}


def response_for(name):
    return {"library-search": LIBRARY_SEARCH, "library-show": LIBRARY_SECTION,
            "library-attach": LIBRARY_ATTACHMENT, "request-changes": FEEDBACK}.get(name, ANY_OK)


def parser():
    root = argparse.ArgumentParser(prog="agentos")
    work_cli.add_cli(root.add_subparsers(dest="command", required=True))
    return root


def run(argv, *outcomes, sleep=None, stdout=None):
    replay = Replay(*outcomes)
    out, err = stdout or io.StringIO(), io.StringIO()
    args = parser().parse_args(["work", *argv])
    code = work_cli.cli(args, send=replay, sleep=sleep or (lambda _seconds: None),
                        stdout=out, stderr=err)
    return code, ("" if out.closed else out.getvalue()), err.getvalue(), replay


def example(name):
    row = next(row for row in work_cli.capabilities()["commands"] if row["command"] == name)
    return row["example_argv"][2:]


def body(request):
    return json.loads(request.data) if request.data is not None else None


class EnvironmentCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {
            "AGENTOS_AGENT_TOKEN": "test-token", "AGENTOS_BASE_URL": "http://agent.test",
            "COLUMNS": "100"})
        patcher.start()
        self.addCleanup(patcher.stop)


class McpParityTest(unittest.TestCase):
    def test_schema_names_a_version(self):
        # 2026-10-29: the first commit shipped a redaction placeholder here.
        self.assertEqual(work_cli.SCHEMA, "agent-os.work-cli.v1")

    def test_every_command_mirrors_an_mcp_tool_exactly(self):
        for name, spec in work_cli.COMMANDS.items():
            with self.subTest(command=name):
                tool = mcp.TOOLS_BY_NAME[spec["tool"]]
                self.assertIn(tool, mcp.TOOLS)
                for key in ("method", "path", "path_params", "body_params", "query_params"):
                    self.assertEqual(spec[key], tool[key], key)
                self.assertEqual(spec["required"], tool["inputSchema"]["required"])
                self.assertEqual(set(spec["properties"]), set(tool["inputSchema"]["properties"]))

    def test_every_command_accepts_exactly_the_tool_parameters(self):
        commands = next(action for action in parser()._actions
                        if isinstance(action, argparse._SubParsersAction)).choices["work"]
        choices = next(action for action in commands._actions
                       if isinstance(action, argparse._SubParsersAction)).choices
        self.assertEqual(set(choices), {"capabilities", *work_cli.COMMANDS})
        for name, spec in work_cli.COMMANDS.items():
            with self.subTest(command=name):
                dests = {action.dest for action in choices[name]._actions}
                local = {"help", "json_output", "request_id", "once", "interval"}
                local -= set(spec["properties"])
                self.assertEqual(dests - local, set(mcp.TOOLS_BY_NAME[spec["tool"]]["inputSchema"]["properties"]))
                request_flags = [action for action in choices[name]._actions
                                 if "--request-id" in action.option_strings]
                self.assertEqual(len(request_flags), int(spec["write"]))

    def test_the_work_build_and_library_contract_is_covered(self):
        mirrored = {spec["tool"] for spec in work_cli.COMMANDS.values()}
        self.assertLessEqual({"list_work", "show_work", "create_work", "revise_work",
                              "handle_work", "show_build", "library_sections",
                              "library_section", "attach_library_section"}, mirrored)

    def test_revision_rides_under_the_field_the_tool_declares(self):
        self.assertEqual(work_cli.COMMANDS["revise"]["revision_field"], "base_revision_digest")
        self.assertEqual(work_cli.COMMANDS["decide"]["revision_field"], "revision_digest")
        for name in ("revise", "decide"):
            spec = work_cli.COMMANDS[name]
            self.assertIn(spec["revision_field"], mcp.TOOLS_BY_NAME[spec["tool"]]["body_params"])


class RequestTest(EnvironmentCase):
    def test_each_command_sends_one_request_shaped_like_its_tool(self):
        for name, spec in work_cli.COMMANDS.items():
            with self.subTest(command=name):
                code, _out, err, replay = run(example(name)[:-1], response_for(name))
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(len(replay.requests), 1)
                request = replay.requests[0]
                self.assertEqual(request.get_method(), spec["method"])
                self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
                path_values = {field: example(name)[1] for field in spec["path_params"]}
                url = urlsplit(request.full_url)
                self.assertEqual(url.netloc, "agent.test")
                self.assertEqual(url.path, mcp.AGENT_API_PREFIX + spec["path"].format(**path_values))
                sent = body(request) or {}
                allowed = set(spec["body_params"]) | ({"request_id"} if spec["write"] else set())
                self.assertLessEqual(set(sent), allowed)
                self.assertEqual("request_id" in sent, name in WRITES)

    def test_query_fields_ride_in_the_url(self):
        _code, _out, _err, replay = run(["find", "--limit", "20", "--cursor", "abc"], ANY_OK)
        self.assertEqual(urlsplit(replay.requests[0].full_url).query, "limit=20&cursor=abc")
        self.assertIsNone(replay.requests[0].data)

    def test_writes_carry_a_generated_request_id_and_matching_idempotency_key(self):
        for name in WRITES:
            with self.subTest(command=name):
                request = run(example(name)[:-1], response_for(name))[3].requests[0]
                request_id = body(request)["request_id"]
                if name == "library-attach":
                    self.assertEqual(uuid.UUID(request_id).version, 4)
                else:
                    self.assertRegex(request_id, ULID)
                self.assertEqual(request.get_header("Idempotency-key"), request_id)

    def test_a_reused_request_id_sends_byte_identical_bodies(self):
        for name in WRITES:
            with self.subTest(command=name):
                request_id = "8f913a3a-aef6-43ca-83b8-3f51499e4c7b" if name == "library-attach" else "01HREQUEST"
                argv = [*example(name)[:-1], "--request-id", request_id]
                first = run(argv, response_for(name))[3].requests[0]
                second = run(argv, response_for(name))[3].requests[0]
                self.assertEqual(first.data, second.data)
                self.assertEqual(body(first)["request_id"], request_id)
                self.assertEqual(first.get_header("Idempotency-key"), request_id)
                self.assertEqual(second.get_header("Idempotency-key"), request_id)
        fresh = [body(run(example("create")[:-1], ANY_OK)[3].requests[0])["request_id"]
                 for _ in range(2)]
        self.assertNotEqual(fresh[0], fresh[1])

    def test_revision_is_forwarded_in_revise_and_decide_bodies(self):
        revise = run(["revise", WORK_ID, "--revision", "sha256:r1", "--content", "{}"], ANY_OK)[3]
        self.assertEqual(body(revise.requests[0])["base_revision_digest"], "sha256:r1")
        decide = run(["decide", WORK_ID, "--revision", "sha256:r1"], ANY_OK)[3]
        self.assertEqual(body(decide.requests[0])["revision_digest"], "sha256:r1")
        self.assertTrue(decide.requests[0].full_url.endswith("/work/" + WORK_ID + "/handle"))


class LibraryCommandTest(EnvironmentCase):
    def assert_replayed(self, argv, payload, method, path):
        code, out, err, replay = run([*argv, "--json"], payload)
        self.assertEqual((code, err, out.count("\n")), (0, "", 1))
        self.assertEqual(json.loads(out), {"schema": work_cli.SCHEMA, "ok": True,
                                          "command": argv[0], "data": payload})
        self.assertEqual(len(replay.requests), 1)
        request = replay.requests[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertEqual((request.get_method(), urlsplit(request.full_url).path),
                         (method, mcp.AGENT_API_PREFIX + path))
        return request

    def test_search_preserves_versions_and_freshness_with_all_query_fields(self):
        request = self.assert_replayed(
            ["library-search", "--q", "release policy", "--include", "all",
             "--offset", "0", "--project-id", "project 1"], LIBRARY_SEARCH,
            "GET", "/library/sections")
        self.assertEqual(parse_qs(urlsplit(request.full_url).query), {
            "q": ["release policy"], "include": ["all"], "offset": ["0"],
            "project_id": ["project 1"]})
        self.assertIsNone(request.data)
        self.assertIsNone(request.get_header("Idempotency-key"))

    def test_show_preserves_exact_section_and_project(self):
        request = self.assert_replayed(
            ["library-show", LIBRARY_SECTION["id"], "--project-id", "project 1"],
            LIBRARY_SECTION, "GET", "/library/sections/" + LIBRARY_SECTION["id"])
        self.assertEqual(parse_qs(urlsplit(request.full_url).query), {"project_id": ["project 1"]})
        self.assertIsNone(request.data)

    def test_attach_forwards_exact_body_with_optional_note_and_project(self):
        for note in (None, " Keep this exact citation. "):
            with self.subTest(note=note):
                argv = ["library-attach", "--section-id", LIBRARY_SECTION["id"],
                        "--digest", LIBRARY_SECTION["digest"], "--target", WORK_ID,
                        "--project-id", "project 1"]
                if note is not None:
                    argv += ["--note", note]
                request = self.assert_replayed(argv, LIBRARY_ATTACHMENT, "POST", "/library/sections/attach")
                request_id = body(request)["request_id"]
                self.assertEqual(uuid.UUID(request_id).version, 4)
                self.assertEqual(request.get_header("Idempotency-key"), request_id)
                expected = {"request_id": request_id, "section_id": LIBRARY_SECTION["id"],
                            "digest": LIBRARY_SECTION["digest"], "target": WORK_ID}
                if note is not None:
                    expected["note"] = note
                self.assertEqual(body(request), expected)
                self.assertEqual(parse_qs(urlsplit(request.full_url).query), {"project_id": ["project 1"]})


class DecisionAndChangesTest(EnvironmentCase):
    def sent(self, argv, *outcomes):
        code, out, err, replay = run([*argv, "--json"], *outcomes)
        self.assertEqual((code, err, len(replay.requests)), (0, "", 1))
        request = replay.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Idempotency-key"), body(request)["request_id"])
        return request, json.loads(out)["data"]

    def test_answer_posts_the_choice_and_the_note_when_given(self):
        for extra, expected in ((["--choice", "approve"], {"choice": "approve"}),
                                (["--choice", "revise", "--note", "Keep the old API"],
                                 {"choice": "revise", "note": "Keep the old API"})):
            with self.subTest(argv=extra):
                request, _data = self.sent(["answer", DECISION_ID, *extra], {"decision_id": DECISION_ID})
                self.assertEqual(request.full_url,
                                 f"http://agent.test/api/agent/v1/decisions/{DECISION_ID}/answer")
                sent = body(request)
                self.assertRegex(sent.pop("request_id"), ULID)
                self.assertEqual(sent, expected)

    def test_request_changes_exits_zero_for_first_send_and_already_sent_replays(self):
        already = {**FEEDBACK, "threads": [], "text": "", "already_sent": 1}
        for payload in (FEEDBACK, already):
            with self.subTest(already_sent=payload["already_sent"]):
                request, data = self.sent(["request-changes", BUILD_ID, "--request-id", "01HREQUEST"], payload)
                self.assertEqual(request.full_url,
                                 f"http://agent.test/api/agent/v1/builds/{BUILD_ID}/review-feedback")
                self.assertEqual(request.data, b'{"request_id": "01HREQUEST"}')
                self.assertEqual(data, payload)

    def test_reply_sends_the_planning_conversation_reply(self):
        self.assertEqual(work_cli.COMMANDS["reply"]["tool"], "reply")
        request, _data = self.sent(["reply", "conversation-1", "--message", "Keep the old API"], ANY_OK)
        self.assertEqual(request.full_url, "http://agent.test/api/agent/v1/conversations/conversation-1/reply")
        self.assertEqual(set(body(request)), {"message", "request_id"})
        self.assertEqual(body(request)["message"], "Keep the old API")

    def test_a_request_id_bound_to_another_body_exits_six_naming_the_conflict(self):
        for argv in (["answer", DECISION_ID, "--choice", "approve"], ["request-changes", BUILD_ID]):
            with self.subTest(command=argv[0]):
                code, out, err, replay = run([*argv, "--request-id", "01HREQUEST", "--json"],
                                             (409, KEY_CONFLICT))
                self.assertEqual((code, out, len(replay.requests)), (6, "", 1))
                document = json.loads(err)
                self.assertEqual((document["code"], document["status"], document["payload"]),
                                 ("server_rejection", 409, KEY_CONFLICT))
                self.assertIn("idempotency_key_conflict", document["message"])
                self.assertNotIn("current_revision", document)


class OutputContractTest(EnvironmentCase):
    def assert_failure(self, argv, outcome, code, name):
        exit_code, out, err, replay = run(argv, outcome)
        self.assertEqual(exit_code, work_cli.EXIT_CODES[name])
        self.assertEqual(exit_code, code)
        self.assertEqual(out, "")
        self.assertEqual(len(replay.requests), 1)
        self.assertEqual(err.count("\n"), 1)
        document = json.loads(err)
        self.assertEqual((document["schema"], document["ok"], document["code"]),
                         (work_cli.SCHEMA, False, name))
        self.assertLessEqual({"status", "message", "payload"}, set(document))
        return document

    def test_success_writes_one_document_to_stdout_only(self):
        code, out, err, _replay = run(["show", WORK_ID, "--json"], {"work_id": WORK_ID})
        self.assertEqual((code, err, out.count("\n")), (0, "", 1))
        self.assertEqual(json.loads(out), {"schema": work_cli.SCHEMA, "ok": True,
                                           "command": "show", "data": {"work_id": WORK_ID}})

    def test_exit_code_map_is_fixed(self):
        self.assertEqual(work_cli.EXIT_CODES, {
            "success": 0, "usage": 2, "unauthenticated": 3, "stale_revision": 4,
            "not_found": 5, "server_rejection": 6, "unreachable": 7})

    def test_stale_revision_carries_the_current_revision(self):
        argv = ["revise", WORK_ID, "--revision", "sha256:old", "--content", "{}", "--json"]
        document = self.assert_failure(argv, (409, CONFLICT), 4, "stale_revision")
        self.assertEqual(document["current_revision"], "sha256:current")
        self.assertEqual((document["status"], document["payload"]), (409, CONFLICT))
        decide = ["decide", WORK_ID, "--revision", "sha256:old", "--json"]
        self.assertEqual(self.assert_failure(decide, (409, CONFLICT), 4, "stale_revision")
                         ["current_revision"], "sha256:current")

    def test_unauthenticated_and_revoked_tokens_exit_three(self):
        self.assert_failure(["show", WORK_ID, "--json"], (403, {"error": "forbidden"}), 3, "unauthenticated")
        self.assert_failure(["find", "--json"], (401, {"error": "token_revoked"}), 3, "unauthenticated")

    def test_missing_token_exits_three_without_a_request(self):
        with mock.patch.dict(os.environ, {"AGENTOS_AGENT_TOKEN": ""}):
            code, out, err, replay = run(["show", WORK_ID, "--json"])
        self.assertEqual((code, out, replay.requests), (3, "", []))
        self.assertEqual(json.loads(err)["code"], "unauthenticated")

    def test_not_found_on_show_and_on_the_proof_route(self):
        missing = (404, {"error": "work.not_found", "detail": "Work does not exist"})
        self.assert_failure(["show", WORK_ID, "--json"], missing, 5, "not_found")
        document = self.assert_failure(["proof", BUILD_ID, "--json"], (404, {"error": "not_found"}),
                                       5, "not_found")
        self.assertEqual(document["status"], 404)

    def test_library_missing_section_and_changed_digest_use_existing_exit_codes(self):
        missing = {"error": "library.section_unavailable"}
        document = self.assert_failure(example("library-show"), (404, missing), 5, "not_found")
        self.assertEqual((document["status"], document["payload"]), (404, missing))
        conflict = {"error": "library.section_changed"}
        document = self.assert_failure(example("library-attach"), (409, conflict), 4, "stale_revision")
        self.assertEqual((document["status"], document["payload"]), (409, conflict))

    def test_library_response_keys_are_checked(self):
        for name in ("library-search", "library-show", "library-attach"):
            for key in work_cli._EXPECTED_KEYS[name]:
                with self.subTest(command=name, missing=key):
                    payload = {field: value for field, value in response_for(name).items() if field != key}
                    document = self.assert_failure(example(name), payload, 6, "server_rejection")
                    self.assertIn(key, document["message"])

    def test_html_and_unknown_schema_and_server_errors_are_rejections(self):
        html = (200, b"<html><body>Sign in</body></html>")
        document = self.assert_failure(["result", BUILD_ID, "--json"], html, 6, "server_rejection")
        self.assertIn("<html>", document["payload"]["raw"])
        self.assert_failure(["proof", BUILD_ID, "--json"], {"format": "other", "pack_digest": "x"},
                            6, "server_rejection")
        self.assert_failure(["result", BUILD_ID, "--json"], {"title": "no state"}, 6, "server_rejection")
        self.assert_failure(["find", "--json"], (500, b"<html>oops</html>"), 6, "server_rejection")
        self.assert_failure(["recover", BUILD_ID, "--json"], (422, {"error": "x"}), 6, "server_rejection")

    def test_unreachable_server_exits_seven(self):
        refused = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        self.assert_failure(["show", WORK_ID, "--json"], refused, 7, "unreachable")

    def test_usage_errors_exit_two_with_one_json_line(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            parser().parse_args(["work", "revise", WORK_ID, "--json"])
        self.assertEqual(raised.exception.code, 2)
        document = json.loads(err.getvalue())
        self.assertEqual((document["code"], document["command"]), ("usage", "revise"))

    def test_null_cost_passes_through_and_reads_as_unknown(self):
        build = {"id": BUILD_ID, "state": "finished", "cost": None, "title": "Dark mode"}
        code, out, _err, _replay = run(["result", BUILD_ID, "--json"], build)
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out)["data"]["cost"])
        self.assertEqual(json.loads(out)["data"], build)
        human = run(["result", BUILD_ID], build)[1]
        self.assertIn("cost: unknown", human.splitlines())


class FollowTest(EnvironmentCase):
    def test_follow_polls_with_get_until_a_terminal_state(self):
        states = [{"id": BUILD_ID, "state": state} for state in ("building", "building", "finished")]
        code, out, _err, replay = run(["follow", BUILD_ID, "--json"], *states)
        self.assertEqual(code, 0)
        self.assertEqual([request.get_method() for request in replay.requests], ["GET"] * 3)
        self.assertEqual(json.loads(out)["data"]["state"], "finished")

    def test_interrupt_prints_the_last_state_and_sends_nothing_more(self):
        sleeps = []

        def interrupted(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise KeyboardInterrupt

        outcomes = [{"id": BUILD_ID, "state": "building"}, {"id": BUILD_ID, "state": "needs_you"},
                    {"id": BUILD_ID, "state": "finished"}]
        code, out, err, replay = run(["follow", BUILD_ID, "--json"], *outcomes, sleep=interrupted)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(replay.requests), 2)
        self.assertEqual({request.get_method() for request in replay.requests}, {"GET"})
        self.assertEqual(json.loads(out)["data"]["state"], "needs_you")

    def test_interrupt_during_a_request_keeps_the_previous_state(self):
        outcomes = [{"id": BUILD_ID, "state": "building"}, KeyboardInterrupt()]
        code, out, _err, replay = run(["follow", BUILD_ID], *outcomes)
        self.assertEqual((code, len(replay.requests)), (0, 2))
        self.assertIn("state: building", out.splitlines())

    def test_once_reads_a_single_time(self):
        code, _out, _err, replay = run(["follow", BUILD_ID, "--once"], {"id": BUILD_ID, "state": "building"})
        self.assertEqual((code, len(replay.requests)), (0, 1))

    def test_closed_stdout_stops_polling_and_keeps_the_last_state_on_stderr(self):
        closed = io.StringIO()
        closed.close()
        outcomes = [{"id": BUILD_ID, "state": "building"}, {"id": BUILD_ID, "state": "finished"}]
        code, _out, err, replay = run(["follow", BUILD_ID], *outcomes, stdout=closed)
        self.assertEqual((code, len(replay.requests)), (0, 1))
        self.assertEqual(json.loads(err)["data"]["state"], "building")

    def test_follow_has_no_write_route(self):
        self.assertEqual(work_cli.COMMANDS["follow"]["method"], "GET")
        self.assertFalse(work_cli.COMMANDS["follow"]["write"])


class FollowTransportRecoveryTest(EnvironmentCase):
    def follow(self, replay, build_id, as_json):
        out, err, sleep = io.StringIO(), io.StringIO(), mock.Mock()
        argv = ["work", "follow", build_id, "--interval", "0.1"]
        args = parser().parse_args(argv + (["--json"] if as_json else []))
        code = work_cli.cli(args, send=replay, sleep=sleep, stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue(), sleep

    def check_recovery(self, name, as_json):
        steps = work_transport_edge_fixtures()[name]
        replay = edge_replay(steps)
        build_id, latest = steps[0]["body"]["id"], steps[-1]["body"]
        if name == "reconnect":
            code, out, err, sleep = self.follow(replay, build_id, as_json)
            self.assertEqual(code, work_cli.EXIT_CODES["unreachable"])
            failure = json.loads(err)
            self.assertEqual((failure["ok"], failure["code"]), (False, "unreachable"))
            self.assertIn("Build read interrupted", failure["message"])
            self.assertEqual(out, "" if as_json else "state: Building\n")
            self.assertEqual(len(replay.requests), 2, "no implicit retry after failed read")
            sleep.assert_called_once_with(0.1)
        code, out, err, sleep = self.follow(replay, build_id, as_json)
        self.assertEqual((code, err), (0, ""))
        if as_json:
            self.assertEqual(json.loads(out), {
                "schema": work_cli.SCHEMA, "ok": True, "command": "follow", "data": latest})
            self.assertEqual(len(out.splitlines()), 1)
        else:
            states = [line for line in out.splitlines() if line.startswith("state:")]
            expected = (["state: Building"] if name == "missed_events" else [])
            self.assertEqual(states, expected + ["state: Finished", "state: Finished"])
            self.assertIn("result_action: " + latest["result_action"], out)
        self.assertEqual(sleep.call_args_list,
                         [mock.call(0.1)] if name == "missed_events" else [])
        self.assertEqual(replay.outcomes, [], "follow stops at the returned terminal snapshot")
        self.assertEqual(len(replay.requests), len(steps))
        for request, step in zip(replay.requests, steps):
            self.assertEqual((request.get_method(), request.full_url, request.data),
                             ("GET", "http://agent.test" + step["route"], None))
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertIsNot(replay.requests[-1], replay.requests[-2], "recovery builds a fresh GET")

    def test_reconnect_reads_the_latest_snapshot_after_an_interrupted_read(self):
        for as_json in (True, False):
            with self.subTest(json=as_json):
                self.check_recovery("reconnect", as_json)

    def test_missed_events_recovers_latest_state_and_stops_without_intermediate_events(self):
        for as_json in (True, False):
            with self.subTest(json=as_json):
                self.check_recovery("missed_events", as_json)


class HumanOutputTest(EnvironmentCase):
    LONG_ID = "conversation-" + BUILD_ID + "-" + BUILD_ID

    def assert_fits(self, text, width):
        for line in text.splitlines():
            if len(line) > width:
                self.assertNotIn(" ", line)
                self.assertIn(line, (self.LONG_ID, "sha256:" + "a" * 64))

    def test_lines_wrap_to_forty_columns_and_ids_stay_whole(self):
        work = {"work_id": self.LONG_ID, "title": "A very long Work title " * 6,
                "revision_digest": "sha256:" + "a" * 64,
                "content": {"note": "words " * 30, "tags": ["x"] * 3}}
        for columns in ("40", "12"):
            with self.subTest(columns=columns), mock.patch.dict(os.environ, {"COLUMNS": columns}):
                code, out, _err, _replay = run(["show", self.LONG_ID], work)
                self.assertEqual(code, 0)
                self.assert_fits(out, 40)
                self.assertIn(self.LONG_ID, out.splitlines())
                self.assertIn("sha256:" + "a" * 64, out.splitlines())

    def test_human_build_view_is_a_wrapped_summary(self):
        build = {"id": BUILD_ID, "state": "ready_to_review", "title": "Long title " * 9,
                 "chronology": [{"event": "noise"}]}
        with mock.patch.dict(os.environ, {"COLUMNS": "40"}):
            out = run(["result", BUILD_ID], build)[1]
        self.assertTrue(all(len(line) <= 40 for line in out.splitlines()))
        self.assertNotIn("chronology", out)


class CapabilitiesTest(unittest.TestCase):
    def test_matrix_lists_every_command_offline(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTOS_AGENT_TOKEN": ""}), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["work", "capabilities", "--json"]), 0)
        document = json.loads(out.getvalue())
        self.assertEqual((document["schema"], document["command"]), (work_cli.SCHEMA, "capabilities"))
        data = document["data"]
        self.assertEqual(data["exit_codes"], work_cli.EXIT_CODES)
        rows = {row["command"]: row for row in data["commands"]}
        self.assertEqual(set(rows), {"capabilities", *work_cli.COMMANDS})
        keys = {"method", "route", "api_version", "mcp_tool", "required_fields",
                "optional_fields", "example_argv"}
        for name, row in rows.items():
            with self.subTest(command=name):
                self.assertLessEqual(keys, set(row))
                self.assertEqual(row["api_version"], "v1")
                parser().parse_args(row["example_argv"][1:])
        self.assertEqual(rows["decide"]["mcp_tool"], "handle_work")
        self.assertEqual(rows["proof"]["route"], "/api/agent/v1/missions/{mission_id}/evidence-pack")
        self.assertIn("request_id", rows["create"]["optional_fields"])
        for command, tool in (("library-search", "library_sections"),
                              ("library-show", "library_section"),
                              ("library-attach", "attach_library_section")):
            self.assertEqual(rows[command]["mcp_tool"], tool)
        self.assertEqual(rows["library-attach"]["optional_fields"].count("request_id"), 1)
        self.assertNotIn("request_id", rows["library-attach"]["required_fields"])


class CliRegistrationTest(unittest.TestCase):
    def subcommands(self):
        captured = []

        def capture(parser, *_args, **_kwargs):
            captured.append(parser)
            raise SystemExit(0)

        with mock.patch.object(argparse.ArgumentParser, "parse_args", autospec=True,
                               side_effect=capture), self.assertRaises(SystemExit):
            cli.main(["work", "capabilities"])
        return next(action for action in captured[0]._actions
                    if isinstance(action, argparse._SubParsersAction)).choices

    def test_work_joins_every_existing_subcommand_unchanged(self):
        with_work = self.subcommands()
        with mock.patch.object(work_cli, "add_cli"):
            without = self.subcommands()
        self.assertIn("work", with_work)
        self.assertEqual(set(with_work) - {"work"}, set(without))
        self.assertLessEqual({"setup", "mcp", "serve", "show", "recover"}, set(without))


if __name__ == "__main__":
    unittest.main()


class CliSharedWorkContractTest(EnvironmentCase):
    def check_case(self, case):
        from tests.test_work_product_api import assert_work_contract

        # There is no shipping Build-list command. Register the existing MCP
        # mirror only for this transport replay; do not expand the product's
        # command or capability surface as part of the fixture migration.
        build_list = work_cli._mirror("list_builds", "Replay Build list", [])
        with mock.patch.dict(work_cli.COMMANDS, {"builds": build_list}):
            code, out, err, replay = run([*case["argv"], "--json"],
                                         (case["status"], case["body"]))
        expected_exit = {401: 3, 403: 3, 404: 5, 409: 4}
        self.assertEqual(code, 0 if case["status"] < 400
                         else expected_exit.get(case["status"], 6))
        document = json.loads(out if code == 0 else err)
        payload = document["data" if code == 0 else "payload"]
        self.assertEqual(payload, case["body"])
        self.assertEqual(err if code == 0 else out, "")
        self.assertEqual(len(replay.requests), 1)
        request = replay.requests[0]
        self.assertEqual((request.get_method(), request.full_url),
                         (case["method"], "http://agent.test" + case["route"]))
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        sent = body(request)
        if sent is not None:
            sent.pop("request_id")
        self.assertEqual(sent, case.get("request"))
        assert_work_contract(self, case, case["status"], payload)

    def test_every_shared_case_through_agentos_work(self):
        from tests.test_work_product_api import work_contract_cases
        for case in work_contract_cases():
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_shared_contract_rejects_renamed_field(self):
        from tests.test_work_product_api import renamed_work_contract_case
        with self.assertRaises(AssertionError):
            self.check_case(renamed_work_contract_case())
