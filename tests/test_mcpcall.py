"""tools/mcpcall.py runs its MCP child without writing bytecode (idea 01M3XZKWGG)."""

import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "tools" / "mcpcall.py"
_spec = importlib.util.spec_from_file_location("mcpcall_under_test", SOURCE)
mcpcall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcpcall)


def framed(obj):
    body = json.dumps(obj).encode()
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


class McpCallTest(unittest.TestCase):
    def test_child_runs_with_dash_b_and_no_bytecode_and_returns_the_result(self):
        reply = framed({"jsonrpc": "2.0", "id": 1, "result": {}}) + framed(
            {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"text": json.dumps({"ok": True})}]}})
        completed = mock.Mock(stdout=reply, stderr=b"")
        with mock.patch.dict("os.environ", {"AGENTOS_AGENT_TOKEN": "t"}), \
                mock.patch.object(mcpcall.subprocess, "run", return_value=completed) as run:
            self.assertEqual(mcpcall.mcp_call("show_mission", {"mission_id": "m"}), {"ok": True})
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:], ["-B", "-m", "agentos", "mcp"])
        self.assertEqual(run.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")

    def test_tool_errors_still_exit_nonzero(self):
        reply = framed({"jsonrpc": "2.0", "id": 2, "result": {
            "isError": True, "content": [{"text": "mission.not_found"}]}})
        with mock.patch.dict("os.environ", {"AGENTOS_AGENT_TOKEN": "t"}), \
                mock.patch.object(mcpcall.subprocess, "run", return_value=mock.Mock(stdout=reply, stderr=b"")):
            with self.assertRaises(SystemExit) as raised:
                mcpcall.mcp_call("show_mission", {})
        self.assertIn("mission.not_found", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
