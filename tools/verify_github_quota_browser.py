#!/usr/bin/env python3
"""Operator proof for Fleet's last-observed GitHub quota at both layouts."""
from __future__ import annotations

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos" / "web"


def fixture(status: str) -> dict:
    now = 1_800_000_000
    quota = {"status": "unknown", "freshness": "unknown", "observed_at": None,
             "graphql": None, "core": None, "deferred_delivery_count": 0,
             "next_retry_at": None}
    if status != "unknown":
        exhausted = status == "exhausted"
        quota.update(status=status, freshness="fresh", observed_at=now - 60,
                     graphql={"limit": 5000, "remaining": 0 if exhausted else 4321,
                              "reset": now + 600},
                     core={"limit": 5000, "remaining": 4990, "reset": now + 900},
                     deferred_delivery_count=2 if exhausted else 0,
                     next_retry_at=now + 600 if exhausted else None)
    return {"engines": [], "running_missions": [], "used_slots": 0,
            "available_slots": 0, "stages": ["RUN", "VERIFY", "REVIEW", "DELIVER"],
            "autonomy": "idle", "doctor": {"findings": []}, "github_quota": quota}


class Handler(SimpleHTTPRequestHandler):
    active = "unknown"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB), **kwargs)

    def do_GET(self):
        if self.path == "/api/v1/cockpit/fleet":
            body = json.dumps(fixture(self.active)).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body); return
        if self.path.startswith("/api/"):
            body = b"[]"; self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body); return
        return super().do_GET()

    def log_message(self, *_args):
        pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path, help="external proof directory")
    args = parser.parse_args()
    output = args.output.resolve()
    if ROOT == output or ROOT in output.parents:
        parser.error("output must be outside the repository")
    output.mkdir(parents=True, exist_ok=True)
    chrome = next((path for path in (
        shutil.which("chromium"), shutil.which("google-chrome"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if path and Path(path).exists()), None)
    if not chrome:
        raise SystemExit("Chrome/Chromium is required")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    observations = []
    try:
        url = f"http://127.0.0.1:{server.server_port}/#fleet"
        for state in ("exhausted", "available", "unknown"):
            Handler.active = state
            for width, height in ((1440, 900), (390, 844)):
                name = f"fleet-{state}-{width}x{height}.png"
                result = subprocess.run([
                    chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    f"--window-size={width},{height}", "--run-all-compositor-stages-before-draw",
                    "--virtual-time-budget=3000", "--dump-dom",
                    f"--screenshot={output / name}", url,
                ], capture_output=True, text=True, timeout=30)
                exists = (output / name).is_file() and (output / name).stat().st_size > 0
                expected = ["GITHUB QUOTA", "GraphQL", "REST", "deferred", state]
                inspected = {term: term in result.stdout for term in expected}
                observations.append({"fixture": state, "viewport": [width, height],
                                     "screenshot": name, "exit_code": result.returncode,
                                     "screenshot_nonempty": exists,
                                     "dom_observations": inspected,
                                     "passed": result.returncode == 0 and exists
                                               and all(inspected.values())})
                time.sleep(.05)
    finally:
        server.shutdown()
    (output / "observations.json").write_text(
        json.dumps({"production_assets": str(WEB), "observations": observations,
                    "passed": all(item["passed"] for item in observations)}, indent=2) + "\n")
    return 0 if all(item["passed"] for item in observations) else 1


if __name__ == "__main__":
    raise SystemExit(main())
