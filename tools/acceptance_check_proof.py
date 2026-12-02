#!/usr/bin/env python3
"""Post agentos/acceptance on a confirmed throwaway repository and read it back.

The operator names the repository twice (--repository and --confirm-throwaway);
guards run before any gh call. The record never contains a token or provider
error bodies. --replay FILE serves a canned verdict and canned gh exchanges,
so the same steps run offline.
--check-record FILE validates a retained live record without calling gh.
"""

import sys

# Direct scripts must not expose tools/operator.py as stdlib operator.
if __package__ in (None, "") and not sys.flags.safe_path:
    sys.path.pop(0)

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentos import acceptance_check as check  # noqa: E402

SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?$)[A-Za-z0-9_.-]+")


class Replay:
    """A gh runner that answers only the exact exchanges recorded in order."""

    def __init__(self, exchanges):
        self.exchanges, self.calls = list(exchanges), []

    def __call__(self, argv, **_):
        self.calls.append(argv[1:])
        expected = self.exchanges.pop(0) if self.exchanges else {}
        if expected.get("argv") != argv[1:]:
            return SimpleNamespace(returncode=1, stdout="")
        body = expected.get("stdout", "")
        return SimpleNamespace(returncode=expected.get("returncode", 0),
                               stdout=body if isinstance(body, str) else json.dumps(body))


def refusal(args):
    if not args.confirm_throwaway or args.confirm_throwaway != args.repository:
        return "--confirm-throwaway must equal --repository"
    if not SLUG.fullmatch(args.repository or ""):
        return "--repository must be OWNER/NAME"
    if not SHA.fullmatch(args.head or ""):
        return "--head must be a full 40-hex commit SHA"
    if not check._https(args.evidence_url):
        return "--evidence-url must be an https URL with a host and no credentials"
    if args.out and Path(args.out).exists():
        return "--out already exists; refusing to overwrite a record"
    return None


def recency(row):
    """Sort key: created_at, then id; rows missing either rank below rows that have both."""
    try:
        created = datetime.fromisoformat(row.get("created_at")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        created = None
    row_id = row.get("id")
    row_id = row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else None
    return (created is not None and row_id is not None, created is not None,
            created or datetime.min.replace(tzinfo=timezone.utc), row_id is not None, row_id or 0)


def read_back(slug, sha, payload, runner):
    rows, reason = check._read_api(f"repos/{slug}/commits/{sha}/statuses", list, runner)
    if reason:
        return reason, {}
    # Judge the newest acceptance row whatever order GitHub returns them in.
    acceptance = [row for row in rows if row.get("context") == check.CONTEXT]
    latest = max(acceptance, key=recency, default=None)
    if not latest or any(latest.get(key) != payload.get(key) for key in ("state", "description", "target_url")):
        return "mismatch", latest or {}
    return "matched", latest


def prove(args, *, runner, verdict):
    verdict = dict(verdict)
    verdict.setdefault("policy_digest", args.policy_digest)
    coverage = check.protection(args.repository, args.branch, runner=runner)
    payload = check.status_payload(verdict, target_url=args.evidence_url)
    published = check.publish(args.repository, args.head, payload, post=True, runner=runner)
    result, status = (read_back(args.repository, args.head, published["payload"], runner)
                      if published["posted"] else (published["reason"], {}))
    return {"repository": args.repository, "commit": args.head, "context": check.CONTEXT,
            "verdict_state": verdict.get("state") or verdict.get("verdict"),
            "posted": published["posted"], "posted_state": published["payload"]["state"],
            "posted_description": published["payload"]["description"],
            "status_id": status.get("id"), "status_url": status.get("url"),
            "status_created_at": status.get("created_at"),
            "evidence_url": args.evidence_url, "source": "replay" if args.replay else "github",
            "result": result, "token": "<redacted>",
            "protection": {key: coverage[key] for key in ("blocks_release", "required", "gaps")}}


def record_refusal(record):
    if not isinstance(record, dict):
        return "record must be a JSON object"
    for key, expected in (("source", "github"), ("result", "matched"),
                          ("posted", True), ("context", check.CONTEXT)):
        if type(record.get(key)) is not type(expected) or record.get(key) != expected:
            return f"{key} must be {expected!r}"
    repository, commit = record.get("repository"), record.get("commit")
    if not isinstance(repository, str) or not SLUG.fullmatch(repository):
        return "repository must be OWNER/NAME"
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        return "commit must be a full 40-hex commit SHA"
    if type(record.get("status_id")) is not int:
        return "status_id must be an integer"
    if not isinstance(record.get("evidence_url"), str) or not check._https(record["evidence_url"]):
        return "evidence_url must be an https URL with a host and no credentials"
    if record.get("status_url") != f"https://api.github.com/repos/{repository}/statuses/{commit}":
        return "status_url must match the repository and commit"
    return None


def check_record(path, out):
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        print("refused: record_read_failed (unreadable file or invalid JSON)", file=sys.stderr)
        return 2
    reason = record_refusal(record)
    if reason:
        print(f"refused: {reason}", file=sys.stderr)
        return 1
    retained = {key: record[key] for key in (
        "repository", "commit", "context", "status_id", "status_url", "evidence_url", "result")}
    out.write(json.dumps(retained, indent=2) + "\n")
    return 0


def parser():
    shown = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    shown.add_argument("--check-record", metavar="PATH", help="check a retained live record offline")
    shown.add_argument("--repository", help="throwaway owner/name")
    shown.add_argument("--confirm-throwaway", help="repeat --repository to confirm it is disposable")
    shown.add_argument("--head", help="full commit SHA that receives the status")
    shown.add_argument("--evidence-url", help="https evidence view for this acceptance")
    shown.add_argument("--repo", default=".", help="local checkout that holds the head")
    shown.add_argument("--policy", help="owner's policy JSON outside the checkout")
    shown.add_argument("--policy-digest", help="SHA-256 of the policy's exact bytes")
    shown.add_argument("--base", help="expected base commit")
    shown.add_argument("--branch", default="main", help="branch whose protection is reported")
    shown.add_argument("--replay", help="JSON fixture of a canned verdict and gh exchanges")
    shown.add_argument("--out", help="write the record here; refuses an existing file")
    return shown


def main(argv=None, *, runner=subprocess.run, out=None):
    out = out or sys.stdout
    args = parser().parse_args(argv)
    if args.check_record:
        return check_record(args.check_record, out)
    reason = refusal(args)
    if reason:
        print(f"refused: {reason}", file=sys.stderr)
        return 2
    if args.replay:
        fixture = json.loads(Path(args.replay).read_text(encoding="utf-8"))
        runner, verdict = Replay(fixture["exchanges"]), fixture["verdict"]
    else:
        verdict = check._candidate_verdict(args)
    record = prove(args, runner=runner, verdict=verdict)
    text = json.dumps(record, indent=2) + "\n"
    out.write(text)
    if args.out:
        try:
            with open(args.out, "x", encoding="utf-8") as handle:
                handle.write(text)
        except FileExistsError:
            print("refused: --out appeared during the run; record not written", file=sys.stderr)
            return 2
    return 0 if record["result"] == "matched" else 1


if __name__ == "__main__":
    sys.exit(main())
