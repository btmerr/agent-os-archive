#!/usr/bin/env python3
"""Operator-run real-Chrome proof against the production cockpit assets."""
from __future__ import annotations

import html
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos/web"
PROOF = ROOT / "docs/design/engine-mixer-proof"
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
CAPTURE_TIMEOUT_SECONDS = 180
REQUESTS: list[dict] = []

# This script is appended after the real app.js. It drives the production DOM,
# event listeners, refresh function, API wrapper, and error rendering; it does
# not reproduce any mixer behavior.
DRIVER = r"""
(async () => {
  const params = new URLSearchParams(location.search);
  const mode = params.get("mode"), key = params.get("key");
  const errors = [];
  addEventListener("error", e => errors.push(e.message));
  addEventListener("unhandledrejection", e => errors.push(String(e.reason)));
  const oldError = console.error;
  console.error = (...args) => { errors.push(args.join(" ")); oldError(...args); };
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  for (let i=0; i<100 && !document.querySelector(".backlog-item"); i++) await pause(50);
  const card = document.querySelector(".backlog-item");
  if (!card) throw new Error("production backlog mixer did not render");
  const roots = [document, card];
  const selectors = [["#idea-engine","#idea-execute","#idea-review"],
    [".mix-plan",".mix-execute",".mix-review"]];
  const values = mode === "invalid" ? ["codex","claude","claude"]
                                    : ["claude","codex","claude"];
  roots.forEach((root, n) => selectors[n].forEach((sel, i) =>
    root.querySelector(sel).value = values[i]));
  document.querySelector("#idea-text").value = "Ship production engine mixing.";
  document.querySelector("#idea-send").click();
  card.querySelector("button.primary").click();
  await pause(250);
  document.querySelector("#idea-execute").focus();
  await renderBacklog();
  await pause(100);
  const refreshed = document.querySelector(".backlog-item");
  const controls = [...document.querySelectorAll(".engine-mixer select")];
  const current = [
    ...selectors[0].map(sel => document.querySelector(sel).value),
    ...selectors[1].map(sel => refreshed.querySelector(sel).value),
  ];
  const report = {
    mode, production_assets: true,
    retained: current.every((value, i) => value === values[i % 3]),
    min_heights: controls.map(el => parseFloat(getComputedStyle(el).minHeight)),
    overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
    focus_preserved: document.activeElement === document.querySelector("#idea-execute"),
    new_correction: document.querySelector("#idea-mix-error").textContent,
    queued_correction: refreshed.querySelector(".mix-error").textContent,
    console_errors: errors,
  };
  await fetch(`/report?key=${encodeURIComponent(key)}`, {method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify(report)});
  const proof = document.createElement("pre");
  proof.id = "proof-report"; proof.hidden = true;
  proof.textContent = JSON.stringify(report); document.body.appendChild(proof);
  document.body.dataset.proofComplete = "true";
})();
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if self.path.startswith("/"):
            self.send_header("Set-Cookie", "agentos_csrf=proof")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            source = (WEB / "index.html").read_text()
            body = source.replace("</body>", '<script src="/proof-driver.js"></script></body>').encode()
            return self._send(200, body, "text/html; charset=utf-8")
        if path in ("/app.js", "/style.css"):
            kind = "application/javascript" if path.endswith(".js") else "text/css"
            return self._send(200, (WEB / path[1:]).read_bytes(), kind)
        if path == "/proof-driver.js":
            return self._send(200, DRIVER.encode(), "application/javascript")
        if path == "/api/v1/engine-mix":
            value = {"planning":["codex","claude"], "execution":["codex","claude"],
                     "review":["codex","claude"]}
        elif path == "/api/v1/roles":
            value = [{"id":"implementer","label":"Implementer","version":1,
                      "phase":"execution"}]
        elif path == "/api/v1/repos":
            value = [{"root":"/fixture/repo","slug":"fixture"}]
        elif path == "/api/v1/backlog":
            value = [{"idea_id":"IDEA1", "text":"Queued production mixer proof",
                      "repository_root":"/fixture/repo", "tags":[], "actor":"proof"}]
        else:
            value = []
        self._send(200, json.dumps(value).encode(), "application/json")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = json.loads(self.rfile.read(length) or b"{}")
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/report":
            return self._send(200, b'{"ok":true}', "application/json")
        REQUESTS.append({"path": parsed.path, "body": data})
        invalid = data.get("execution_engine") == data.get("review_engine")
        problem = ("engine_mix.review_matches_execution"
                   if invalid else "proof.submission_recorded")
        body = json.dumps({"error":{"code":problem, "detail":"deterministic fixture"}}).encode()
        self._send(400, body, "application/json")


def capture(base: list[str], url: str, shot: Path, tmp: Path, key: str):
    """Capture DOM and screenshot together, retrying exactly once on timeout."""
    failures: list[str] = []
    total_started = time.monotonic()
    for attempt in (1, 2):
        profile = tmp / f"chrome-{key}-attempt-{attempt}"
        home = tmp / f"chrome-home-{key}-attempt-{attempt}"
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(home, ignore_errors=True)
        home.mkdir()
        command = base + [f"--user-data-dir={profile}", f"--screenshot={shot}",
                          "--dump-dom", url]
        started = time.monotonic()
        try:
            with tempfile.TemporaryFile(mode="w+") as stdout, tempfile.TemporaryFile(mode="w+") as stderr:
                run = subprocess.run(command, stdout=stdout, stderr=stderr, text=True,
                                     timeout=CAPTURE_TIMEOUT_SECONDS,
                                     env={**os.environ, "HOME": str(home)})
                stdout.seek(0); run.stdout = stdout.read()
                stderr.seek(0); run.stderr = stderr.read()
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - started
            failures.append(f"attempt {attempt} timed out after {elapsed:.3f}s "
                            f"(limit {CAPTURE_TIMEOUT_SECONDS}s): {exc}")
            if attempt == 1:
                continue
            raise RuntimeError(f"Chrome capture {key} failed after retry: {'; '.join(failures)}") from exc
        if run.returncode:
            detail = (run.stderr or run.stdout or "no process output").strip()
            failures.append(f"attempt {attempt} exited {run.returncode}: {detail}")
            raise RuntimeError(f"Chrome capture {key} failed: {'; '.join(failures)}")
        return run, time.monotonic() - total_started, attempt
    raise AssertionError("unreachable")


def main() -> int:
    if not CHROME.exists():
        raise SystemExit(f"installed headless Chrome not found at {CHROME}")
    PROOF.mkdir(parents=True, exist_ok=True)
    observations = {"viewports": {}, "requests": []}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="engine-mixer-proof-") as raw_tmp:
            tmp = Path(raw_tmp)
            for width, height, name in ((1440,900,"desktop"),(390,844,"mobile")):
                for mode in ("populated", "invalid"):
                    key = f"{name}-{mode}"; shot = PROOF / f"{key}.png"
                    base = [str(CHROME), "--headless=new", "--disable-gpu", "--no-sandbox",
                            "--no-first-run", "--hide-scrollbars", "--disable-background-networking",
                            "--disable-extensions", f"--window-size={width},{height}",
                            "--virtual-time-budget=6000"]
                    url = f"http://127.0.0.1:{server.server_port}/?mode={mode}&key={key}"
                    request_start = len(REQUESTS)
                    run, elapsed, attempts = capture(base, url, shot, tmp, key)
                    marker = run.stdout.split('<pre id="proof-report" hidden="">', 1)
                    if len(marker) != 2:
                        raise AssertionError(f"browser did not report {key}: {run.stderr}\n{run.stdout[-1000:]}")
                    report = json.loads(html.unescape(marker[1].split("</pre>", 1)[0]))
                    report["viewport"] = {"width":width, "height":height}
                    report["screenshot"] = str(shot.relative_to(ROOT))
                    report["capture"] = {"elapsed_seconds":round(elapsed,3), "attempt_count":attempts}
                    matching = REQUESTS[request_start:]
                    report["requests"] = matching
                    observations["viewports"][key] = report
                    observations["requests"].extend(matching)
                    assert report["production_assets"] and report["retained"]
                    assert not report["overflow"] and report["focus_preserved"]
                    assert not report["console_errors"] and len(matching) == 2
                    paths = {r["path"] for r in matching}
                    assert paths == {"/api/v1/ideas", "/api/v1/backlog/IDEA1/plan"}
                    expected_plan = "codex" if mode == "invalid" else "claude"
                    expected_execute = "claude" if mode == "invalid" else "codex"
                    for request in matching:
                        assert request["body"]["engine"] == expected_plan
                        assert request["body"]["execution_engine"] == expected_execute
                        assert request["body"]["review_engine"] == "claude"
                    if mode == "invalid":
                        assert "engine_mix" in report["new_correction"]
                        assert "engine_mix" in report["queued_correction"]
                    if width <= 720: assert min(report["min_heights"]) >= 44
                    print(f"{key}: {elapsed:.3f}s, attempts={attempts}, artifact={shot}")
            report_path = PROOF / "observations.json"
            report_path.write_text(json.dumps(observations, indent=2) + "\n")
            print(report_path)
    finally:
        server.shutdown(); server.server_close(); thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
