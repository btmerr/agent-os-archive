#!/usr/bin/env python3
"""Compare the R5 review metrics across two explicit history windows (read-only).

Reads core history (the state root's graph, snapshotted) or an explicit
graph copy through agentos.report_graph.open_report_graph, which never
falls back to a writable handle, and prints one JSON report on stdout.

Each window is measured by agentos.review_metrics.calculate with the
window's own inclusive [start, end] bounds: Decision creation selects the
cohort, owner.effort ``at`` selects active minutes, and withdrawal Answers
after the end do not prove staleness. The backlog is rebuilt as it stood at
each window end: card-raising Decisions created by then with no Answer dated
by then. Events after a window end never count for that window. Every
Decision is read, newest first, in bounded id pages; a scan that would need
more than ``--max-pages`` pages is refused rather than truncated.

Differences are reported only when both windows measured the metric with
the same unit and population definition and both rates are known.
The report states measurements, not causes: it infers no shipment date and
estimates no human labor.

Usage:
    python3 tools/review_capacity_report.py \\
        --before-start 2026-10-01T00:00:00Z --before-end 2026-10-15T00:00:00Z \\
        --after-start 2026-10-16T00:00:00Z --after-end 2026-10-30T00:00:00Z
    python3 tools/review_capacity_report.py --graph PATH ...   # explicit copy
"""

from __future__ import annotations

import os
import sys

# Direct script execution must not expose tools/operator.py as stdlib operator.
if __name__ == "__main__" and sys.path and os.path.realpath(sys.path[0]) == os.path.dirname(
        os.path.realpath(__file__)):
    sys.path.pop(0)

import argparse
from datetime import datetime, timezone
from fractions import Fraction
import json
from pathlib import Path
import sqlite3

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from agentos import review_metrics  # noqa: E402
from agentos.attention import notification_tier_for_decision  # noqa: E402
from agentos.graph import GraphError  # noqa: E402
from agentos.report_graph import ReportGraphError, open_report_graph  # noqa: E402
from agentos.review_queue import _raises_card  # noqa: E402
from agentos.storage.node_reads import select  # noqa: E402
from agentos.usage import parse_timestamp  # noqa: E402

SCHEMA = "agentos.review-capacity-comparison.v1"
DEFAULT_PAGE_SIZE = 500
# Graph page APIs accept at most 1000 rows per page.
PAGE_SIZE_MAX = 1000
DEFAULT_MAX_PAGES = 10000
METRICS = ("correct_decision_active_minutes", "missed_critical_items",
           "stale_approvals", "review_backlog")
# Snapshot counts compare across windows; the other numerators grow with window length.
COMPARED_FIELDS = {"review_backlog": ("rate", "numerator")}
LIMITATIONS = (
    "Windows are supplied by the caller; no shipment date is inferred.",
    "Differences are observations between windows, not evidence of cause.",
    "Active minutes are only those recorded; no human labor is estimated.",
    "The historical backlog counts card-raising Decisions without an Answer dated by the window end; "
    "it does not replay other open-queue filters.",
)


class WindowError(ValueError):
    """Raised when the supplied window bounds are invalid or overlap."""


class ScanError(RuntimeError):
    """Raised when the Decision history cannot be read completely within its bounds."""


def _epoch(value: str, name: str) -> float:
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise WindowError(f"{name} is not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise WindowError(f"{name} must include a UTC offset: {value!r}")
    return parsed.timestamp()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def windows(before_start, before_end, after_start, after_end) -> dict:
    """Validated, ordered, non-overlapping inclusive windows in epoch seconds."""
    before = (_epoch(before_start, "before start"), _epoch(before_end, "before end"))
    after = (_epoch(after_start, "after start"), _epoch(after_end, "after end"))
    for name, (start, end) in (("before", before), ("after", after)):
        if not start < end:
            raise WindowError(f"{name} window must start before it ends")
    if not before[1] < after[0]:
        raise WindowError("before window must end before the after window starts; "
                          "inclusive windows may not share an instant")
    return {"before": before, "after": after}


def decision_history(graph, *, page_size=DEFAULT_PAGE_SIZE, max_pages=DEFAULT_MAX_PAGES):
    """Every Decision, newest id first, in bounded pages; each id once."""
    if type(page_size) is not int or not 1 <= page_size <= PAGE_SIZE_MAX:
        raise ScanError(f"page size must be 1..{PAGE_SIZE_MAX}")
    if type(max_pages) is not int or max_pages < 1:
        raise ScanError("max pages must be positive")
    nodes, cursor, pages, repeated = {}, None, 0, 0
    while True:
        if pages == max_pages:
            raise ScanError(f"Decision history exceeds {max_pages} pages of {page_size}; "
                            "refusing a truncated report")
        page = select(graph, "Decision", limit=page_size, before=cursor)
        pages += 1
        for node in page:
            if node.id in nodes:
                repeated += 1
            nodes.setdefault(node.id, node)
        if len(page) < page_size:
            break
        if cursor is not None and not page[-1].id < cursor:
            raise ScanError("Decision page cursor did not advance")
        cursor = page[-1].id
    scan = {"node_type": "Decision", "order": "id descending", "page_size": page_size,
            "max_pages": max_pages, "pages": pages, "decisions": len(nodes),
            "duplicates_skipped": repeated, "complete": True}
    return list(nodes.values()), scan


def _answered_by(graph, decision, end):
    """True, False, or None when an Answer's date is unknown and none is known by ``end``."""
    answers = {node.id: node for _, node in graph.neighbors(
        decision.id, edge_type="answers", direction="in")}
    dates = [review_metrics._timestamp(node.created_at) for node in answers.values()]
    if any(at is not None and at <= end for at in dates):
        return True
    return None if None in dates else False


def backlog_rows(graph, cards, end) -> list[dict]:
    """The open queue as it stood at ``end``, as rows review_metrics can measure.

    A card created after ``end`` is excluded; an undated card, or one whose
    only possible closing Answer is undated, is an unknown row.
    """
    rows = []
    for card in cards:
        created = review_metrics._timestamp(card.created_at)
        if created is not None and created > end:
            continue
        answered = _answered_by(graph, card, end) if created is not None else None
        if answered is True:
            continue
        rows.append({"decision_id": card.id,
                     "consequence": None if answered is None else notification_tier_for_decision(card)})
    return rows


def measure(graph, cards, start, end) -> dict:
    """The four R5 metrics for one explicit inclusive window."""
    # Exact arithmetic keeps calculate's derived start equal to ``start``.
    days = Fraction(end) - Fraction(start)
    metrics = review_metrics.calculate(graph, cards, backlog_rows(graph, cards, end),
                                       now=Fraction(end), window_days=days / 86400)
    window = {"kind": "explicit", "start": _iso(start), "end": _iso(end), "bounds": "inclusive",
              "days": float(days / 86400),
              "definition": "Decision created_at and effort at in [start, end]; answers after end are "
                            "excluded; undated cards are unknown"}
    for name in METRICS:
        metrics[name]["window"] = dict(window)
    metrics["review_backlog"]["window"] = {
        "kind": "reconstructed_snapshot", "at": _iso(end),
        "definition": "Card-raising Decisions created at or before end with no Answer dated at or "
                      "before end; undated cards or answers are unknown"}
    return metrics


def difference(name, before, after) -> dict:
    """after minus before for comparable known measurements, else unknown with reasons."""
    fields = COMPARED_FIELDS.get(name, ("rate",))
    reasons = []
    if before["unit"] != after["unit"]:
        reasons.append("unit_differs")
    if before["population_definition"] != after["population_definition"]:
        reasons.append("population_definition_differs")
    for label, metric in (("before", before), ("after", after)):
        if metric["rate"] is None:
            reasons.append(f"{label}_unknown")
    result = {"unit": after["unit"], "status": "unknown" if reasons else "known", "reasons": reasons}
    for field in fields:
        result[field] = None if reasons else after[field] - before[field]
    return result


def compare(graph, bounds, *, page_size=DEFAULT_PAGE_SIZE, max_pages=DEFAULT_MAX_PAGES) -> dict:
    decisions, scan = decision_history(graph, page_size=page_size, max_pages=max_pages)
    cards = [node for node in decisions if _raises_card(node.payload)]
    scan["card_raising_decisions"] = len(cards)
    measured = {label: measure(graph, cards, *bounds[label]) for label in ("before", "after")}
    return {
        "schema": SCHEMA,
        "read_only": True,
        "windows": {label: {"start": _iso(start), "end": _iso(end), "bounds": "inclusive"}
                    for label, (start, end) in bounds.items()},
        "scan": scan,
        "before": measured["before"],
        "after": measured["after"],
        "differences": {name: difference(name, measured["before"][name], measured["after"][name])
                        for name in METRICS},
        "limitations": list(LIMITATIONS),
    }


def main(argv: list[str] | None = None) -> int:
    from agentos.paths import state_root

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--graph", type=Path, help="explicit graph.sqlite3 copy to read")
    source.add_argument("--state-root", type=Path, default=None,
                        help="core-history state root to snapshot (default: AGENTOS_STATE_ROOT)")
    for name in ("before-start", "before-end", "after-start", "after-end"):
        parser.add_argument(f"--{name}", required=True, help="ISO-8601 timestamp with UTC offset")
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
    args = parser.parse_args(argv)
    try:
        bounds = windows(args.before_start, args.before_end, args.after_start, args.after_end)
    except WindowError as exc:
        parser.error(str(exc))
    if not 1 <= args.page_size <= PAGE_SIZE_MAX or args.max_pages < 1:
        parser.error(f"--page-size must be 1..{PAGE_SIZE_MAX} and --max-pages positive")

    if args.graph is not None:
        path, explicit, kind = args.graph, True, "explicit_copy"
    else:
        path, explicit, kind = (args.state_root or state_root()) / "graph.sqlite3", False, "core_history"
    try:
        with open_report_graph(path, explicit=explicit) as graph:
            report = compare(graph, bounds, page_size=args.page_size, max_pages=args.max_pages)
    except (ReportGraphError, GraphError, ScanError, sqlite3.DatabaseError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    report["source"] = {"kind": kind, "path": str(path)}
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
