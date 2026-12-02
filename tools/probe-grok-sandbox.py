#!/usr/bin/env python3
"""Live proof that real headless Grok works inside Agent OS write containment."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if REPO_ROOT.as_posix() not in sys.path:
    sys.path.insert(0, REPO_ROOT.as_posix())

from agentos.runner import sandbox  # noqa: E402
from agentos.runner.grok import GrokAdapter  # noqa: E402


def _real_grok() -> GrokAdapter:
    """Use the service's env pin, then its documented pinned-build location."""
    configured = os.environ.get("AGENTOS_GROK_BIN")
    pinned = Path.home() / ".grok" / "downloads" / "grok-macos-aarch64"
    if configured:
        return GrokAdapter(executable=Path(configured))
    if pinned.is_file():
        return GrokAdapter(executable=pinned)
    return GrokAdapter()


def _end_events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "end":
            events.append(event)
    return events


def main() -> int:
    if sys.platform != "darwin" or not Path(sandbox.SANDBOX_EXEC).is_file():
        print("error: this live probe requires macOS sandbox-exec", file=sys.stderr)
        return 2

    adapter = _real_grok()
    executable = adapter.resolve_executable()
    # Keep the denial target outside every root named in the nested profile.
    # TemporaryDirectory cleanup occurs in this unsandboxed probe process.
    with tempfile.TemporaryDirectory(prefix=".probe-grok-sandbox-", dir=REPO_ROOT) as raw:
        root = Path(raw).resolve()
        worktree = root / "worktree"
        run_dir = root / "run"
        outside = root / "outside"
        worktree.mkdir()
        run_dir.mkdir()
        outside.mkdir()
        canary = worktree / "grok-tool-canary.txt"
        escaped = outside / "escaped.txt"
        profile_path = run_dir / "sandbox.sbpl"
        prompt_path = run_dir / "prompt"
        expected = "grok-sandbox-tool-ok\n"

        profile_path.write_text(
            sandbox.build_profile(
                worktree=worktree,
                run_dir=run_dir,
                network=False,
                extra_writable=adapter.sandbox_extra_writable,
            ),
            encoding="utf-8",
        )
        prompt_path.write_text(
            "Use the Bash tool now (do not merely describe it) to run exactly "
            f"this command: printf 'grok-sandbox-tool-ok\\n' > {canary.as_posix()}\n"
            "After the tool succeeds, finish normally. Do not run git.\n",
            encoding="utf-8",
        )
        argv = adapter.build_argv(
            worktree=worktree, network=False, prompt_path=prompt_path,
        )
        result = subprocess.run(
            sandbox.wrap_argv(argv, profile_path=profile_path),
            cwd=worktree,
            env={**os.environ, **adapter.environment()},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
        )
        ends = _end_events(result.stdout)
        if result.returncode != 0:
            print(result.stderr or result.stdout, file=sys.stderr)
            print(f"error: Grok exited {result.returncode}", file=sys.stderr)
            return 1
        if not ends:
            print(result.stdout, file=sys.stderr)
            print("error: Grok emitted no terminal end event", file=sys.stderr)
            return 1
        if any(event.get("stopReason") == "Cancelled" for event in ends):
            print(result.stdout, file=sys.stderr)
            print("error: Grok terminal event was Cancelled", file=sys.stderr)
            return 1
        if not canary.is_file() or canary.read_text(encoding="utf-8") != expected:
            print(result.stdout, file=sys.stderr)
            print("error: Grok did not create the expected canary via its tool", file=sys.stderr)
            return 1

        denied = subprocess.run(
            sandbox.wrap_argv(
                ["/usr/bin/touch", escaped.as_posix()], profile_path=profile_path,
            ),
            capture_output=True,
            text=True,
        )
        if denied.returncode == 0 or escaped.exists():
            print("error: write outside approved roots was not denied", file=sys.stderr)
            return 1

        print(f"PASS: {executable} created a tool canary inside Seatbelt")
        print("PASS: terminal event was non-Cancelled")
        print("PASS: write outside approved roots was denied")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
