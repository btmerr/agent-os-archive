#!/usr/bin/env python3
"""End-to-end proof for the contained automatic browser capture adapter."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.visual_capture import BrowserCaptureAdapter, load_capture_manifest


DEFAULT_OUT = (
    ROOT / "docs" / "design" / "visual-time-machine-agent-blame"
    / "runtime-proof" / "automatic-browser-capture.jpg")


def git(repository: Path, *args: str) -> str:
    environment = {
        "PATH": "/usr/bin:/bin", "HOME": str(repository),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Visual Capture Proof",
        "GIT_AUTHOR_EMAIL": "capture@example.test",
        "GIT_COMMITTER_NAME": "Visual Capture Proof",
        "GIT_COMMITTER_EMAIL": "capture@example.test",
    }
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=repository, env=environment,
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = root / "visual-project"
        repository.mkdir()
        git(repository, "init", "-b", "main")
        config = repository / ".agentos"
        config.mkdir()
        (config / "visual-capture.json").write_text(json.dumps({
            "contract_version": 1,
            "server": {
                "command": ["python3", "-m", "http.server", "{port}",
                            "--bind", "127.0.0.1"],
                "ready_path": "/", "timeout_seconds": 15,
            },
            "targets": [{
                "id": "desktop-home", "title": "Automatic browser capture",
                "path": "/", "viewport": {"width": 1280, "height": 800},
                "wait_for": "main", "reduced_motion": "reduce",
            }],
        }, indent=2))
        (repository / "index.html").write_text(
            "<!doctype html><meta charset=utf-8><title>Before</title>"
            "<main><h1>Before</h1></main>")
        git(repository, "add", ".")
        git(repository, "commit", "-m", "capture baseline")
        base = git(repository, "rev-parse", "HEAD")
        (repository / "index.html").write_text(
            "<!doctype html><meta charset=utf-8><title>Reviewed</title>"
            "<style>body{margin:0;background:#eeece7;color:#25232d;"
            "font:24px system-ui}main{width:min(760px,calc(100% - 80px));"
            "margin:100px auto;padding:64px;border:1px solid #cbc6bc;"
            "border-radius:24px;background:#faf9f6;box-shadow:0 24px 70px "
            "#2924371f}p{color:#65616d;line-height:1.55}</style>"
            "<main><p>AGENT OS · REVIEWED RESULT</p>"
            "<h1>Visual work should feel safe to explore.</h1>"
            "<p>This frame, its DOM, accessibility snapshot, exact source, "
            "and runtime identity were captured automatically.</p></main>")
        git(repository, "add", "index.html")
        git(repository, "commit", "-m", "reviewed result")
        head = git(repository, "rev-parse", "HEAD")
        manifest = load_capture_manifest(repository)
        assert manifest is not None
        observed = BrowserCaptureAdapter(root / "state").capture(
            repository_root=repository, base_commit=base,
            head_commit=head, manifest=manifest)
        capture = observed["captures"][0]
        assert capture["preview"].startswith(b"\xff\xd8\xff")
        assert "Visual work should feel safe" in capture["dom"]
        assert "Visual work should feel safe" in capture["accessibility"]
        assert observed["containment"]["applied"] is True
        assert observed["containment"]["network"] == "denied"
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(capture["preview"])
        proof = {
            "contract_version": 1,
            "base_commit": base, "head_commit": head,
            "manifest_digest": observed["manifest_digest"],
            "preview_sha256": "sha256:" + hashlib.sha256(
                capture["preview"]).hexdigest(),
            "preview_bytes": len(capture["preview"]),
            "dom_captured": bool(capture["dom"]),
            "accessibility_captured": bool(capture["accessibility"]),
            "console_captured": bool(capture["console"]),
            "browser": observed["browser"],
            "browser_version": observed["browser_version"],
            "containment": observed["containment"],
        }
        proof_path = args.out.with_name("automatic-capture-observation.json")
        proof_path.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n")
        print(json.dumps({
            "ok": True, "preview": str(args.out),
            "observation": str(proof_path), **proof,
        }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
