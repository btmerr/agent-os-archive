"""A stdio ACP v1 peer for driver tests; it never touches the network.

Its prompt turn writes acp-scripted.txt into the session cwd, streams a few
session/update notifications and ends with end_turn. Every message it reads
is appended to acp-received.jsonl in its working directory, or to the
--log path, so a test can see exactly what the client answered.

Flags:
  --permission     request permission for a tool call before finishing
  --no-reject      offer only allow options and reject_always
  --fs             send an fs/read_text_file request before finishing
  --load-session   advertise loadSession and answer session/load for its
                   session with one replayed agent message
  --version N      answer initialize with protocolVersion N
  --disconnect     exit in the middle of the prompt turn
  --stop-reason R  finish the turn with stopReason R
  --log PATH       append received messages to PATH instead
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

SESSION_ID = "scripted-session"
OUTPUT_NAME = "acp-scripted.txt"
RECEIVED_LOG = "acp-received.jsonl"


class Peer:
    def __init__(self, options):
        self.options = options
        self.session_cwd = None

    def write(self, message):
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

    def read(self):
        line = sys.stdin.readline()
        if not line:
            return None
        message = json.loads(line)
        with open(self.options.log, "a", encoding="utf-8") as log:
            log.write(json.dumps(message, sort_keys=True) + "\n")
        return message

    def update(self, update):
        self.write({"jsonrpc": "2.0", "method": "session/update",
                    "params": {"sessionId": SESSION_ID, "update": update}})

    def say(self, text):
        self.update({"sessionUpdate": "agent_message_chunk",
                     "content": {"type": "text", "text": text}})

    def ask(self, request_id, method, params):
        """Send one request and wait for the client's reply to it."""
        self.write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            message = self.read()
            if message is None:
                raise SystemExit(3)
            if message.get("id") == request_id and "method" not in message:
                return message

    def permission_options(self):
        options = [{"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
                   {"optionId": "allow-once", "name": "Once", "kind": "allow_once"},
                   {"optionId": "reject-always", "name": "Never", "kind": "reject_always"}]
        if not self.options.no_reject:
            options.append({"optionId": "reject-once", "name": "Reject", "kind": "reject_once"})
        return options

    def prompt_turn(self, request_id, params):
        Path(self.session_cwd, OUTPUT_NAME).write_text(
            "".join(block.get("text", "") for block in params["prompt"]) + "\n",
            encoding="utf-8")
        self.say(f"Wrote {OUTPUT_NAME}. ")
        tool_call = {"toolCallId": "tool-1", "title": "Delete the worktree", "kind": "delete",
                     "rawInput": {"path": "."}}
        self.update({"sessionUpdate": "tool_call", **tool_call})
        if self.options.disconnect:
            raise SystemExit(0)
        if self.options.permission:
            reply = self.ask("permission-1", "session/request_permission", {
                "sessionId": SESSION_ID, "toolCall": tool_call,
                "options": self.permission_options()})
            selected = reply["result"]["outcome"].get("optionId")
            status = "completed" if selected in ("allow-always", "allow-once") else "failed"
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": "tool-1",
                         "status": status})
        if self.options.fs:
            self.ask("fs-1", "fs/read_text_file", {
                "sessionId": SESSION_ID, "path": str(Path(self.session_cwd, OUTPUT_NAME))})
        self.say("Done.")
        self.write({"jsonrpc": "2.0", "id": request_id,
                    "result": {"stopReason": self.options.stop_reason}})

    def load_session(self, request_id, params):
        if params.get("sessionId") != SESSION_ID:
            self.write({"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32602, "message": "Unknown session"}})
            return
        self.session_cwd = params["cwd"]
        self.say(f"Loaded {SESSION_ID}.")
        self.write({"jsonrpc": "2.0", "id": request_id, "result": None})

    def serve(self):
        while True:
            message = self.read()
            if message is None:
                return 0
            method, request_id = message.get("method"), message.get("id")
            if method == "initialize":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {
                    "protocolVersion": self.options.version,
                    "agentCapabilities": {"loadSession": True} if self.options.load_session else {},
                    "agentInfo": {"name": "acp-scripted", "version": "1"}}})
            elif method == "session/new":
                self.session_cwd = message["params"]["cwd"]
                self.write({"jsonrpc": "2.0", "id": request_id,
                            "result": {"sessionId": SESSION_ID}})
            elif method == "session/load" and self.options.load_session:
                self.load_session(request_id, message["params"])
            elif method == "session/prompt":
                self.prompt_turn(request_id, message["params"])
            elif request_id is not None and method is not None:
                self.write({"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32601, "message": "Method not found"}})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--permission", action="store_true")
    parser.add_argument("--no-reject", action="store_true")
    parser.add_argument("--fs", action="store_true")
    parser.add_argument("--load-session", action="store_true")
    parser.add_argument("--version", type=int, default=1)
    parser.add_argument("--disconnect", action="store_true")
    parser.add_argument("--stop-reason", default="end_turn")
    parser.add_argument("--log", default=RECEIVED_LOG)
    return Peer(parser.parse_args()).serve()


if __name__ == "__main__":
    raise SystemExit(main())
