#!/usr/bin/env python3
"""Score a generated design artifact against the anti-fabrication gate.

Runs agentos.design_fabrication_gate over a text file and reports findings
tagged REAL vs MOCKUP-ARTIFACT. Any REAL-graded finding fails the run.

Exit codes: 0 ok (no REAL findings); 2 REAL finding present; 1 error.

  python3 tools/design_fabrication_gate.py path/to/artifact.md
  python3 tools/design_fabrication_gate.py path/to/artifact.md --allow-digest HEX
  python3 tools/design_fabrication_gate.py path/to/artifact.md --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agentos.design_fabrication_gate import (  # noqa: E402
    real_findings,
    score_path,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "path",
        help="design artifact file to score (markdown, html, or plain text)",
    )
    parser.add_argument(
        "--allow-digest",
        action="append",
        default=[],
        metavar="HEX",
        dest="allow_digests",
        help="SHA-256 digest known to be real (repeatable); others are REAL",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit the full finding list as JSON",
    )
    args = parser.parse_args(argv)

    path = Path(args.path)
    if not path.is_file():
        print(f"error: not a file: {path}", file=sys.stderr)
        return 1

    try:
        findings = score_path(path, digest_allowlist=args.allow_digests)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    blocking = real_findings(findings)
    if args.as_json:
        print(json.dumps({
            "path": str(path),
            "findings": findings,
            "real_count": len(blocking),
        }, indent=2, sort_keys=True))
    elif not findings:
        print(f"design_fabrication_gate: {path}: clean (0 findings)")
    else:
        print(
            f"design_fabrication_gate: {path}: "
            f"{len(findings)} finding(s), {len(blocking)} REAL"
        )
        for finding in findings:
            line = finding.get("line")
            where = f"L{line} " if line is not None else ""
            match = finding.get("match") or ""
            match_bit = f" match={match!r}" if match else ""
            print(
                f"  [{finding['grade']}] {where}{finding['kind']}: "
                f"{finding['detail']}{match_bit}"
            )

    return 2 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
