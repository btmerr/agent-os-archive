#!/usr/bin/env python3
"""One-shot MCP tool call against the Agent OS MCP server.

Usage:
    python3 tools/mcpcall.py TOOL [JSON_ARGS]
    python3 tools/mcpcall.py list_missions
    python3 tools/mcpcall.py show_mission '{"mission_id": "01KX..."}'
    python3 tools/mcpcall.py submit_idea "$(cat idea.json)"

Reads AGENTOS_AGENT_TOKEN from the environment or from
~/.local/state/agent-os-v1/agent-token. Prints the tool result JSON to
stdout; exits 1 with the error on stderr for MCP/tool errors.
"""

import json
import os
import pathlib
import subprocess
import sys


def mcp_call(tool: str, arguments: dict, timeout: int = 900):
    # ``timeout`` remains call-site compatibility only. The MCP request waits
    # for its real terminal result instead of manufacturing an elapsed failure.
    _ = timeout
    env = dict(os.environ)
    if not env.get("AGENTOS_AGENT_TOKEN"):
        token_file = pathlib.Path.home() / ".local/state/agent-os-v1/agent-token"
        if token_file.exists():
            env["AGENTOS_AGENT_TOKEN"] = token_file.read_text().strip()

    def frame(obj):
        body = json.dumps(obj).encode()
        return b"Content-Length: %d\r\n\r\n" % len(body) + body

    msgs = (
        frame({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "mcpcall", "version": "1"}}})
        + frame({"jsonrpc": "2.0", "method": "notifications/initialized",
                 "params": {}})
        + frame({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": tool, "arguments": arguments}})
    )
    # Never write bytecode: a read-only call run from a receipt-bound
    # checkout left __pycache__ behind and changed its directory identity,
    # which failed a verified Build's review admission (2026-10-02).
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "agentos", "mcp"], input=msgs,
        capture_output=True, env=env,
        cwd=pathlib.Path(__file__).resolve().parent.parent,
    )
    rest = proc.stdout.decode(errors="replace")
    while "Content-Length:" in rest:
        head, _, rest = rest.partition("\r\n\r\n")
        length = int(head.split("Content-Length:")[1].strip().splitlines()[0])
        obj = json.loads(rest[:length])
        rest = rest[length:]
        if obj.get("id") == 2:
            if "error" in obj:
                raise SystemExit(f"MCP error: {obj['error']}")
            result = obj["result"]
            if result.get("isError"):
                raise SystemExit(
                    "tool error: " + result["content"][0]["text"][:600])
            return json.loads(result["content"][0]["text"])
    raise SystemExit("no rpc response; stderr: " + proc.stderr.decode()[-400:])


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    tool_name = sys.argv[1]
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(mcp_call(tool_name, args), indent=2))
