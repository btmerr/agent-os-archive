"""Run the native decision packet proof: python -B -m tests.decision_packet_fixture.

Only localhost:8767 is served: the inline work proof API plus the committed
decision_packet_valid.json contract fixture at
GET /api/agent/v1/decisions/D-PROOF-APPROVAL/packet. Any other id answers the
server's 404 decision_detail_unavailable body. No live configuration or
credentials are read. --print-packet <id> prints that one response without
opening a socket and exits nonzero for a 404.
"""

import argparse
import json
from pathlib import Path
import re
import signal
from urllib.parse import unquote, urlsplit

from tools import verify_work_browser as fixture

ROOT = Path(__file__).resolve().parents[1]
PACKET_FIXTURE = ROOT / "apps/ios/AgentOSContractTests/Fixtures/decision_packet_valid.json"
DECISION_ID = "D-PROOF-APPROVAL"
PACKET_ROUTE = re.compile(r"/api/agent/v1/decisions/([^/]+)/packet")


def packet_response(decision_id: str) -> tuple[int, dict]:
    """The status and body the packet route answers for one decision id."""
    if decision_id == DECISION_ID:
        return 200, json.loads(PACKET_FIXTURE.read_text(encoding="utf-8"))
    return 404, {"error": "decision_detail_unavailable",
                 "detail": "Decision is missing or no longer open."}


class Handler(fixture.Handler):
    def do_GET(self):
        match = PACKET_ROUTE.fullmatch(urlsplit(self.path).path)
        if match:
            status, body = packet_response(unquote(match.group(1)))
            return self._json(body, status)
        return super().do_GET()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-packet", metavar="ID",
                        help="print the packet response for ID once and exit")
    args = parser.parse_args(argv)
    if args.print_packet is not None:
        status, body = packet_response(args.print_packet)
        print(json.dumps(body, indent=2), flush=True)
        return 0 if status == 200 else 1
    config = fixture.FixtureConfig()
    server = fixture.FixtureServer(("127.0.0.1", 8767), Handler, config, fixture.FixtureRuntime(config))

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    print("Decision packet fixture ready on 8767", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
