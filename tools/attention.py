#!/usr/bin/env python3
"""Page Brian about owner-blocking work through one central GitHub issue.

Usage (from the affected repository, or with --repo):

    tools/attention.py [--repo PATH] raise --needed TEXT --safe-default TEXT \
        --risk TEXT --proof TEXT --route-back TEXT [--deadline TEXT] \
        [--key KEY] [--dry-run]

The issue lives in btmerr/jamburgr with the labels human-attention and
needs-brian. One stable key (repository plus --key, or a hash of --needed)
maps to one open issue: a first raise creates it, and a later raise with the
same key adds a comment to it. --dry-run prints the issue body and makes no
GitHub call.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ATTENTION_REPO = "btmerr/jamburgr"
LABELS = ("human-attention", "needs-brian")
MARKER = "agent-os-attention-key"
FIELDS = (
    ("needed", "Needed answer or action"),
    ("safe_default", "Current safe default"),
    ("risk", "Risk if wrong"),
    ("proof", "Proof checked"),
    ("deadline", "Deadline"),
    ("route_back", "Route back to"),
)
REQUIRED = ("needed", "safe_default", "risk", "proof", "route_back")


class AttentionError(Exception):
    pass


def repository_identity(repo: Path) -> str:
    """Return owner/name from the origin remote, or the directory name."""
    try:
        url = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        url = ""
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", url)
    return match.group(1) if match else repo.resolve().name


def attention_key(repository: str, key: str | None, needed: str) -> str:
    suffix = key.strip() if key and key.strip() else hashlib.sha256(
        needed.strip().encode()).hexdigest()[:16]
    return f"{repository}:{suffix}"


def issue_body(repository: str, key: str, values: dict[str, str | None],
               *, refreshed_at: str | None = None) -> str:
    lines = [f"Repository: `{repository}`", ""]
    if refreshed_at:
        lines[0:0] = [f"Refreshed {refreshed_at}.", ""]
    for name, label in FIELDS:
        value = (values.get(name) or "").strip()
        if value:
            lines += [f"**{label}:** {value}", ""]
    lines.append(f"<!-- {MARKER}: {key} -->")
    return "\n".join(lines) + "\n"


def issue_title(repository: str, needed: str) -> str:
    first = " ".join(needed.split())
    if len(first) > 90:
        first = first[:89].rstrip() + "…"
    return f"[{repository}] Needs Brian: {first}"


def gh(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["gh", *args], input=stdin, capture_output=True, text=True,
        timeout=60)
    if result.returncode != 0:
        raise AttentionError(
            f"gh {args[0]} {args[1]} failed: {result.stderr.strip()}")
    return result.stdout


def find_open_issue(key: str) -> dict | None:
    rows = json.loads(gh(
        "issue", "list", "-R", ATTENTION_REPO, "--state", "open",
        "--label", LABELS[0], "--limit", "200",
        "--json", "number,url,body") or "[]")
    marker = f"<!-- {MARKER}: {key} -->"
    matches = [row for row in rows if marker in str(row.get("body") or "")]
    return min(matches, key=lambda row: row["number"]) if matches else None


def raise_attention(args: argparse.Namespace) -> str:
    values = {name: getattr(args, name) for name, _ in FIELDS}
    blank = [name for name in REQUIRED if not (values[name] or "").strip()]
    if blank:
        raise AttentionError(
            "required field is blank: "
            + ", ".join("--" + name.replace("_", "-") for name in blank))
    repository = repository_identity(Path(args.repo))
    key = attention_key(repository, args.key, values["needed"])
    if args.dry_run:
        return issue_body(repository, key, values)
    existing = find_open_issue(key)
    if existing is not None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        gh("issue", "comment", str(existing["number"]), "-R", ATTENTION_REPO,
           "--body-file", "-",
           stdin=issue_body(repository, key, values, refreshed_at=now))
        return str(existing["url"])
    label_args = [part for label in LABELS for part in ("--label", label)]
    return gh(
        "issue", "create", "-R", ATTENTION_REPO,
        "--title", issue_title(repository, values["needed"]),
        *label_args, "--body-file", "-",
        stdin=issue_body(repository, key, values)).strip()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="attention", description=__doc__.split("\n\n")[0])
    root.add_argument("--repo", default=".",
                      help="affected repository (default: current directory)")
    commands = root.add_subparsers(dest="command", required=True)
    raise_cmd = commands.add_parser(
        "raise", help="create or refresh the owner-attention issue")
    raise_cmd.add_argument("--needed", required=True,
                           help="the exact answer or action needed")
    raise_cmd.add_argument("--safe-default", required=True,
                           help="what happens meanwhile if no one answers")
    raise_cmd.add_argument("--risk", required=True,
                           help="the risk if the default is wrong")
    raise_cmd.add_argument("--proof", required=True,
                           help="the evidence already checked")
    raise_cmd.add_argument("--deadline", help="optional deadline")
    raise_cmd.add_argument("--route-back", required=True,
                           help="where the answer should go")
    raise_cmd.add_argument("--key", help="stable deduplication key")
    raise_cmd.add_argument("--dry-run", action="store_true",
                           help="print the issue body; no GitHub call")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        print(raise_attention(args), end="" if args.dry_run else "\n")
    except AttentionError as exc:
        print(f"attention: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
