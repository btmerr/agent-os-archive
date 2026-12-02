import unittest

from agentos.oracle.transport import OracleError, extract_json


class RunStreamingOffsetTest(unittest.TestCase):
    """The stream file is append-only across attempts (live-tail), but a turn
    must parse only its own bytes: _run_streaming reads back from the
    pre-spawn offset so fossil events from earlier attempts never leak into
    this turn's projection."""

    def test_returns_only_this_runs_bytes_and_preserves_history(self):
        import sys
        import tempfile
        from pathlib import Path

        from agentos.oracle.transport import _run_streaming

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            stream_path = root / "review-abcdef123456-01-claude.jsonl"
            stale = '{"type": "result", "is_error": true, "result": "Not logged in"}\n'
            stream_path.write_text(stale, encoding="utf-8")
            payload = '{"type": "result", "is_error": false, "result": "clean"}\n'
            stdout, returncode, _stderr = _run_streaming(
                [sys.executable, "-c",
                 f"import sys; sys.stdout.write({payload!r})"],
                workdir=root, prompt="", timeout_seconds=60,
                stream_path=stream_path)
            self.assertEqual(returncode, 0)
            self.assertEqual(stdout, payload)
            self.assertEqual(
                stream_path.read_text(encoding="utf-8"), stale + payload)


class ExtractJsonTest(unittest.TestCase):
    def test_raw(self):
        self.assertEqual(extract_json('{"approve": true}'), {"approve": True})

    def test_fenced(self):
        self.assertEqual(
            extract_json('```json\n{"approve": false, "blockers": []}\n```'),
            {"approve": False, "blockers": []},
        )

    def test_embedded_in_prose(self):
        message = (
            "Here is my review of the diff:\n\n"
            '{"approve": true, "blockers": [], "notes": "matches the mission"}\n\n'
            "Let me know if you need anything else."
        )
        self.assertEqual(extract_json(message)["approve"], True)

    def test_nested_braces(self):
        message = 'prefix {"a": {"b": [1, 2]}, "c": "x}y"} suffix'
        self.assertEqual(extract_json(message)["a"], {"b": [1, 2]})

    def test_concatenated_objects_takes_last(self):
        message = (
            '{ "kind": "message", "text": "Inspecting...", "mission": null }'
            '{ "kind": "proposal", "text": "final", "mission": null }'
        )
        self.assertEqual(extract_json(message)["kind"], "proposal")

    def test_stray_backslash_keeps_the_outer_object(self):
        # 2026-11-07: a planner envelope with "\\w" in a grep pattern read as
        # the nested limits object, so the shape check reported kind missing.
        message = ('{"kind": "proposal", "mission": {"verification_commands": '
                   '[["grep", "-E", "def \\w+", "x.py"]], '
                   '"limits": {"timeout_seconds": 1800}}}')
        parsed = extract_json(message)
        self.assertEqual(parsed["kind"], "proposal")
        self.assertEqual(parsed["mission"]["verification_commands"],
                         [["grep", "-E", "def \\w+", "x.py"]])
        self.assertEqual(extract_json(f"Plan:\n```json\n{message}\n```")["kind"], "proposal")
        self.assertEqual(extract_json(f"Plan: {message} done")["kind"], "proposal")

    def test_raw_newline_in_a_string_keeps_the_outer_object(self):
        message = '{"kind": "message", "message": "line one\nline two", "mission": {"a": 1}}'
        self.assertEqual(extract_json(message),
                         {"kind": "message", "message": "line one\nline two", "mission": {"a": 1}})

    def test_valid_escapes_are_unchanged(self):
        self.assertEqual(extract_json(r'{"a": "\\w \" \n \u00e9 \/"}'),
                         {"a": '\\w " \n \u00e9 /'})

    def test_planner_shape_check_accepts_a_stray_backslash(self):
        from agentos.oracle.planner import TURN_SCHEMA
        from agentos.oracle.transport import _project_schema_checked_reply
        message = ('{"kind": "message", "text": "Checked with grep -E \'def \\w+\'", '
                   '"mission": null, "sense": null}')
        parsed = _project_schema_checked_reply(message, TURN_SCHEMA, thread_id="t")
        self.assertEqual(parsed["kind"], "message")

    def test_a_rejected_reply_keeps_a_redacted_excerpt_and_its_parse_error(self):
        from agentos.oracle.planner import TURN_SCHEMA
        from agentos.oracle.transport import _project_schema_checked_reply
        # A reply cut off mid-object: the lenient read cannot repair it.
        message = ('Plan below. {"kind": "proposal", "text": "token: ghp_' + "a" * 30 +
                   '", "mission": {"limits": {"timeout_seconds": 1800}}')
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply(message, TURN_SCHEMA, thread_id="t")
        detail = caught.exception.detail
        self.assertEqual(detail["field"], "$.kind")
        self.assertIn('"kind": "proposal"', detail["reply_excerpt"])
        self.assertNotIn("ghp_" + "a" * 30, detail["reply_excerpt"])
        self.assertIn("line 1", detail["reply_parse_error"])
        long = '{"note": "' + "x" * 9000 + '"}'
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply(long, TURN_SCHEMA, thread_id="t")
        self.assertLessEqual(len(caught.exception.detail["reply_excerpt"]), 3005)
        self.assertEqual(caught.exception.detail["reply_chars"], len(long))
        self.assertNotIn("reply_parse_error", caught.exception.detail)

    def test_unparseable_raises(self):
        with self.assertRaises(OracleError):
            extract_json("I approve of this change wholeheartedly.")


if __name__ == "__main__":
    unittest.main()
