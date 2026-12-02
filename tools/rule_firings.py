"""Count how often each learned rule fired, and how often its firing was overridden.

A strict rule that blocks correct work shows up as many firings, many
overrides, or both. This reads graph rows from the core database with the
read-only DSN and counts, per rule in ``agentos/rule_registry.py``, the rows
that record one of the rule's codes. An override is an approval Answer that
records ``preflight_override``; an owner approval over a readiness block is
not recorded as an override today, so it cannot be counted here.

    python3 tools/rule_firings.py --dsn-file /data/agentos/readonly.dsn --days 7
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import json
from pathlib import Path
import sys
from typing import Iterable, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.rule_registry import RULES, Rule, uncounted  # noqa: E402

#: Row types that record a rule firing: evidence, events, receipts, and the cards they open.
FIRING_TYPES = ("Event", "Evidence", "Receipt", "Decision")
OVERRIDE_MARKERS = ('"preflight_override": true', '"preflight_override":true', "preflight_override_reason")

QUERY = (
    "SELECT n.type, convert_from(n.payload, 'UTF8') FROM agentos.graph_nodes n "
    "WHERE n.created_at >= %s AND n.type = ANY(%s) AND convert_from(n.payload, 'UTF8') LIKE ANY(%s)")


#: Statuses a check records when it ran and found nothing to do.
PASSING = frozenset({"passed", "not_applicable", "clean", "ok", "green", "satisfied"})
#: Fields whose text can name a code that fired: blocked reasons, errors, refusals.
REASON_KEYS = frozenset({"blocked_reason", "blocked", "reason", "error", "error_code", "refusal", "detail"})


def fired_codes(value, codes: frozenset[str]) -> set[str]:
    """Codes that fired in one decoded row.

    A check record (keyed ``id`` by readiness, ``check`` by a repair) fires
    when its status is not passing or it has none, as a repair does; a finding
    fires when its ``code`` is one of ``codes``; a reason or error field fires
    when its text holds one. A report or prompt that only names a check does
    not count.
    """
    found: set[str] = set()
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key in ("id", "check"):
                if item.get(key) in codes and str(item.get("status") or "") not in PASSING:
                    found.add(item[key])
            if item.get("code") in codes:
                found.add(item["code"])
            for key, inner in item.items():
                if key in REASON_KEYS and isinstance(inner, str):
                    found.update(code for code in codes if code in inner)
                elif isinstance(inner, (dict, list)):
                    pending.append(inner)
        elif isinstance(item, list):
            pending.extend(item)
    return found


def count(rows: Iterable[tuple[str, str]], rules: Sequence[Rule] = RULES) -> list[dict]:
    """Firings and overrides per countable rule, most firings first."""
    tallies = {rule.id: {"id": rule.id, "title": rule.title, "action": rule.action,
                         "firings": 0, "overrides": 0}
               for rule in rules if rule.codes}
    codes = frozenset(code for rule in rules for code in rule.codes)
    for node_type, text in rows:
        try:
            fired = fired_codes(json.loads(text), codes)
        except ValueError:
            continue
        overridden = node_type == "Answer" and any(marker in text for marker in OVERRIDE_MARKERS)
        for rule in rules:
            if fired.intersection(rule.codes) and node_type in (*FIRING_TYPES, "Answer"):
                tallies[rule.id]["overrides" if overridden else "firings"] += 1
    return sorted(tallies.values(), key=lambda row: (-row["firings"], -row["overrides"], row["id"]))


def fetch(connection, since: _datetime.datetime, rules: Sequence[Rule] = RULES) -> list[tuple[str, str]]:
    patterns = sorted({f"%{code}%" for rule in rules for code in rule.codes})
    with connection.cursor() as cursor:
        cursor.execute(QUERY, (since.strftime("%Y-%m-%dT%H:%M:%S"), [*FIRING_TYPES, "Answer"], patterns))
        return [(row[0], row[1]) for row in cursor.fetchall()]


def render(rows: Sequence[dict], days: int) -> str:
    lines = [f"Rule firings over the last {days} days (codes from agentos/rule_registry.py)", "",
             f"{'rule':<9} {'action':<7} {'fired':>6} {'overrode':>8}  title"]
    lines += [f"{row['id']:<9} {row['action']:<7} {row['firings']:>6} {row['overrides']:>8}  {row['title']}"
              for row in rows]
    lines += ["", f"{len(uncounted())} code-enforced rules record no code and are not counted."]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn-file", required=True, type=Path)
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    import psycopg
    since = _datetime.datetime.now(_datetime.timezone.utc) - _datetime.timedelta(days=args.days)
    with psycopg.connect(args.dsn_file.read_text().strip()) as connection:
        connection.execute("SET statement_timeout = '120s'")
        print(render(count(fetch(connection, since)), args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
