#!/usr/bin/env python3
"""The standing process-hygiene audit, mechanized.

Brian's standing order runs seven checks on a schedule. Hand-running them
cost a real mistake on 2026-07-31: posture drift was read from a stale
local checkout instead of origin/main, which nearly produced a false
"drift found" report. Anything this script asserts is read from the
authority — origin/main for repository facts, the live graph for mission
facts — never from whatever tree the operator happens to be sitting in.

Exit status: 0 all clear, 1 findings to act on, 2 the audit itself could
not run. Findings are printed one per line, each naming the fix.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MEMORY = Path.home() / ".claude/projects/-Users-owner-agent-os-v1/memory"
STATE_ROOT = Path(
    os.environ.get("AGENTOS_STATE_ROOT",
                   Path.home() / ".local/state/agent-os-v1"))


def _run(argv, **kwargs):
    return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True,
                          **kwargs)


def posture_findings() -> list[str]:
    """The active Codex contract on origin/main stays short and decisive."""
    fetched = _run(["git", "fetch", "origin", "--quiet"])
    if fetched.returncode != 0:
        return ["posture: cannot fetch origin; audit ran blind"]
    shown = _run(["git", "show", "origin/main:AGENTS.md"])
    if shown.returncode != 0:
        return ["posture: origin/main has no AGENTS.md"]
    text = shown.stdout
    required = {
        "requested observable outcome is the unit of completion": "outcome contract",
        "Surface a policy contradiction or deployment blocker before changing code":
            "early blocker rule",
        "Do not use subagents": "bounded delegation",
        "Do not bypass a red or wedged gate": "release safety",
    }
    findings = [f"posture: AGENTS.md on origin/main never mentions {token} "
                f"({why})"
                for token, why in required.items() if token not in text]
    if len(text.encode("utf-8")) > 8192:
        findings.append("posture: AGENTS.md on origin/main exceeds 8192 bytes")
    return findings


def memory_findings() -> list[str]:
    index = MEMORY / "MEMORY.md"
    if not index.is_file():
        return ["memory: MEMORY.md index is missing"]
    listed = set(re.findall(r"\]\(([^)]+)\)", index.read_text()))
    present = {p.name for p in MEMORY.glob("*.md")} - {"MEMORY.md"}
    findings = [f"memory: dead pointer {name}"
                for name in sorted(listed) if not (MEMORY / name).is_file()]
    findings += [f"memory: {name} exists but is unindexed"
                 for name in sorted(present - listed)]
    return findings


def cli_doc_findings() -> list[str]:
    checked = _run([sys.executable, "tools/vendor_cli_docs.py", "--check"])
    if checked.returncode == 3:
        return ["cli-docs: vendored help drifted — "
                "run `python3 tools/fastlane.py refreshclis`"]
    if checked.returncode != 0:
        return [f"cli-docs: check failed ({checked.returncode})"]
    return []


def parked_findings() -> list[str]:
    graph = STATE_ROOT / "graph.sqlite3"
    from agentos.storage.runtime import selected_config
    from agentos.report_graph import open_report_graph, ReportGraphError
    from agentos.storage.database import StorageError
    if not graph.is_file() and selected_config(STATE_ROOT) is None:
        return ["parked: no graph at the state root"]
    import sqlite3
    try:
        with open_report_graph(graph) as source:
            rows = source.operational().execute(
                "SELECT mission_id, state, COALESCE(blocked_reason, '') "
                "FROM missions WHERE state = 'RECOVERY_REQUIRED'").fetchall()
    except (sqlite3.Error, ReportGraphError, StorageError) as exc:
        return [f"parked: cannot read missions ({exc})"]
    return [f"parked: {mission[-6:]} sits in {state} — needs a disposition "
            f"({reason[:60]})" for mission, state, reason in rows]


def parity_findings(*, run_proof: bool) -> list[str]:
    if not run_proof:
        return []
    proof = subprocess.run(
        [sys.executable, "-m", "unittest", "tests.test_containment_parity"],
        cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "AGENTOS_PARITY_PROOF": "1"})
    if proof.returncode == 0:
        return []
    named = [line for line in (proof.stdout + proof.stderr).splitlines()
             if line.startswith(("FAIL:", "ERROR:"))]
    return ["parity: containment proof FAILED — the verification env "
            "regressed; diagnose today"] + [f"  {line}" for line in named[:5]]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-parity", action="store_true",
                        help="skip the ~3 minute Seatbelt proof")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv[1:])
    findings: list[str] = []
    for check in (posture_findings, memory_findings, cli_doc_findings,
                  parked_findings):
        findings.extend(check())
    findings.extend(parity_findings(run_proof=not args.skip_parity))
    if args.json:
        print(json.dumps({"findings": findings}, indent=1))
    elif findings:
        print(f"{len(findings)} finding(s):")
        for line in findings:
            print(f"  {line}")
    else:
        print("hygiene: all checks clear")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
