#!/usr/bin/env python3
"""What each planning turn actually cost, from the Oracle's own streams.

Planning was the dominant cost of a mission on 2026-08-01 — 63-160 seconds
for a two-sentence idea on a four-file repository, while the executor wrote
the whole implementation in 3.5 minutes and verify+review+deliver took 7
seconds. The cause was visible only here: the number of shell commands the
model ran mid-turn to discover the repository, and the context those
outputs dragged in. This reports that directly so the next regression is
measured rather than argued about.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

STATE_ROOT = Path(os.environ.get(
    "AGENTOS_STATE_ROOT", Path.home() / ".local/state/agent-os-v1"))


def summarize(path: Path) -> dict:
    """Round-trips and token usage for one Oracle stream."""
    commands = 0
    usage: dict = {}
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = event.get("item") or {}
        if item.get("type") == "command_execution" and event.get(
                "type") == "item.started":
            commands += 1
        if event.get("usage"):
            usage = event["usage"]
    return {
        "job": path.stem,
        "round_trips": commands,
        "input_tokens": usage.get("input_tokens"),
        "cached_input_tokens": usage.get("cached_input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": usage.get("reasoning_output_tokens"),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv[1:])
    streams = sorted(
        (STATE_ROOT / "oracle-streams").glob("*.jsonl"),
        key=lambda item: item.stat().st_mtime, reverse=True)[:args.limit]
    rows = [summarize(path) for path in streams]
    if args.json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("no Oracle streams recorded")
        return 0
    print(f"{'job':<26}{'trips':>6}{'input':>9}{'cached':>8}{'out':>7}{'think':>7}")
    for row in rows:
        print(f"{row['job'][:25]:<26}{row['round_trips']:>6}"
              f"{row['input_tokens'] or 0:>9}{row['cached_input_tokens'] or 0:>8}"
              f"{row['output_tokens'] or 0:>7}{row['reasoning_tokens'] or 0:>7}")
    trips = [row["round_trips"] for row in rows]
    print(f"\nround-trips: mean {sum(trips)/len(trips):.1f}, max {max(trips)} "
          f"— each is a serialized model cycle; 0-1 is the target")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
