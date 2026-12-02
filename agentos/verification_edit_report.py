"""Read-only accounting of delivered missions that edited verification tests."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys

from .paths import state_root
from .usage import parse_timestamp

SCHEMA = "agentos.verification_edit_report/1"
MART_SCHEMA = "agentos-graphmart.v1"


def _edited_row(mission, review, payload, entries):
    paths = sorted({entry["path"] for entry in entries})
    review_text = json.dumps({
        "blockers": payload.get("blockers", []),
        "findings": payload.get("findings", []),
    }, ensure_ascii=False)
    return {
        "epoch": mission["epoch"],
        "mission_id": mission["mission_id"],
        "final_state": mission["final_state"],
        "review_id": review["review_id"],
        "reviewed_at": review["created_at"],
        "edited_test_paths": paths,
        "removed_assertions": sum(len(entry.get("removed_assertions", []))
                                  for entry in entries),
        "added_skips": sum(len(entry.get("added_skips", [])) for entry in entries),
        "approve": bool(review["approve"]),
        "blocker_count": review["blocker_count"],
        "review_mentions_edited_path": any(path in review_text for path in paths),
    }


def report(mart_path, *, days=30, now=None):
    """Summarize latest reviews in the inclusive UTC window; list edited missions.

    Epoch is part of mission identity. Missing drift measurements are distinct
    from a measured empty edit list. Review approval is reported as recorded,
    without inferring a new verdict from findings or assertion changes.
    """
    if days <= 0:
        raise ValueError("days must be positive")
    end = now if now is not None else datetime.now(timezone.utc)
    if isinstance(end, datetime):
        end = end.isoformat()
    end = parse_timestamp(end)
    if end is None:
        raise ValueError("now must be an ISO timestamp")
    start = end - timedelta(days=days)
    connection = sqlite3.connect(
        Path(mart_path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        metadata = dict(connection.execute("SELECT key,value FROM mart_metadata"))
        if metadata.get("schema") != MART_SCHEMA:
            raise ValueError("unsupported or missing mart schema")
        missions = list(connection.execute(
            "SELECT epoch,mission_id,final_state FROM missions "
            "WHERE final_state IN ('DRAFT_READY','MERGED')"))
        reviews = list(connection.execute("SELECT * FROM reviews"))
    finally:
        connection.close()

    latest = {}
    for review in reviews:
        at = parse_timestamp(review["created_at"])
        if at is None:
            raise ValueError("review has an invalid created_at timestamp")
        key = (review["epoch"], review["mission_id"])
        rank = (at, review["review_id"])
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, review)

    result = {
        "schema": SCHEMA,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "delivered": 0,
        "measured": 0,
        "unmeasured": 0,
        "edited": 0,
        "edited_approved": 0,
        "edited_blocked": 0,
        "missions": [],
    }
    for mission in sorted(missions, key=lambda row: (row["epoch"], row["mission_id"])):
        selected = latest.get((mission["epoch"], mission["mission_id"]))
        if selected is None or not start <= selected[0][0] <= end:
            continue
        review = selected[1]
        result["delivered"] += 1
        payload = json.loads(review["payload_json"])
        record = payload.get("drift") or {}
        drift = record.get("drift") or {}
        entries = drift.get("verification_test_edited")
        if not isinstance(entries, list):
            result["unmeasured"] += 1
            continue
        result["measured"] += 1
        if entries:
            result["edited"] += 1
            verdict_key = "edited_approved" if review["approve"] else "edited_blocked"
            result[verdict_key] += 1
            result["missions"].append(_edited_row(mission, review, payload, entries))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mart", type=Path,
                        default=state_root() / "analytics" / "graphmart.sqlite3")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--now", help="ISO timestamp (defaults to current UTC time)")
    args = parser.parse_args(argv)
    try:
        result = report(args.mart, days=args.days, now=args.now)
    except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        print(f"verification edit report: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
