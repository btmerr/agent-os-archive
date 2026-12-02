#!/usr/bin/env python3
"""Deterministically convert the public SWEQB manifest into fixed specs.

The fixed-spec track gives BOTH arms the same bounded spec built from
public metadata only (corpus/notes/2026-08-13-software-quality-bench-plan.md
§ Execution tracks): the issue, the official public test command,
regression protection, and fixed limits. No dataset-hidden field is read;
`validate_fixed_specs` re-proves that on every load.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import software_eval as se  # noqa: E402

_LIMITS = {"timeout_seconds": 1800, "max_files": 12, "max_diff_lines": 1200}

# Compile-level, host-hermetic verification per language. JS/TS builds
# need dependency installs (network, minutes, lockfile drift), so their
# in-cell check is minimal and their correctness rides entirely on the
# broker and hidden tests.
_VERIFICATION_BY_LANGUAGE = {
    "Go": [["go", "build", "./..."], ["git", "diff", "--check"]],
    "Rust": [["cargo", "check", "--quiet"], ["git", "diff", "--check"]],
    "JavaScript": [["git", "diff", "--check"]],
    "TypeScript": [["git", "diff", "--check"]],
}


def build_fixed_specs(manifest: dict) -> dict:
    specs: dict[str, dict] = {}
    for task in manifest["tasks"]:
        task_id = str(task["task_id"])
        public = task.get("public_metadata") or {}
        issue = str(public.get("issue") or "").strip()
        title = issue.splitlines()[0][:120] if issue else task_id
        specs[task_id] = {
            # Full mission-spec shape: submit_spec validates outcome,
            # scopes, writable_paths, and success_criteria on import.
            "goal": f"Fix the reported defect in {public.get('repo')}: {title}",
            "outcome": (
                "The defect the issue describes no longer occurs, and the "
                "official public test command passes for the fixed "
                "behavior without regressing the rest of the suite."),
            "why": "Software Quality Bench cell: " + task_id,
            "issue": issue,
            "included_scope": [
                "Fix exactly the defect the issue describes in "
                + str(public.get("repo") or "the repository")],
            "excluded_scope": [
                "unrelated refactors", "dependency upgrades",
                "test deletions or weakening",
                "changes outside the issue's behavior",
                "gating completion on the repository's full test suite: "
                "it carries Linux-specific assertions (network error "
                "strings) that fail on this macOS host regardless of the "
                "change; run the declared verification_commands and the "
                "tests the change touches — canonical full-suite "
                "verification happens downstream in the task's own Linux "
                "container"],
            "writable_paths": ["."],
            # In-cell verification must be platform-stable: the tasks'
            # own suites carry Linux assumptions (blocky's make test has
            # six Darwin-specific network assertions), so a Mac host
            # would false-block cells for reasons unrelated to the model.
            # Compile-level proof runs hermetically per language;
            # correctness authority stays with the loopback broker's
            # docker-run public suite and the official hidden tests.
            "verification_commands": _VERIFICATION_BY_LANGUAGE.get(
                str(public.get("language") or ""),
                [["git", "diff", "--check"]]),
            "success_criteria": [
                f"The behavior the issue describes ({title}) is fixed",
                "The official public test command exits successfully",
                "No existing passing behavior regresses"],
            "delivery": {"title": f"Fix {task_id}"},
            "network": True,
            "limits": dict(_LIMITS),
            "instructions": (
                "Use repository evidence; do not ask questions. Work only "
                "from this specification and the checked-out repository. "
                "PLATFORM NOTE: this repository's full test suite carries "
                "Linux-specific assertions that fail on this macOS host "
                "regardless of your change (network error-string tests and "
                "similar). Do not gate completion on the full suite: run "
                "the declared verification_commands and the specific tests "
                "your change touches; canonical full-suite verification "
                "happens downstream in the task's own Linux container."),
        }
    return specs


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text())
    se.validate_manifest_digest(manifest) if hasattr(se, "validate_manifest_digest") else None
    specs = build_fixed_specs(manifest)
    se.validate_fixed_specs(manifest, specs)
    payload = json.dumps(specs, indent=1, sort_keys=True) + "\n"
    Path(args.output).write_text(payload)
    print(f"wrote {args.output} ({len(specs)} specs, "
          f"digest {se.fixed_specs_digest(specs)[:16]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
