"""No new SQL compares an indexed id to a JSON field, the costliest pattern under row security.

Under row security a JSON operator is not leakproof, so a condition that
compares an indexed id column to ``x->>'field'`` runs only after every row's
policy check: the index is not used and the read walks the whole table.
This week it cost 92 ms per Build lookup (6,561 Decisions walked), 105 s for
the portfolio report (513 merges x every Run) and 35.6 s for the digest stale
read. The fix reads the field first behind an OFFSET 0 fence and compares
plain text. This check scans every SQL string in agentos/ for the pattern.
Today's remaining instances are counted in ALLOWED and may only shrink.
"""

import ast
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
KEY = r"(?:id|dst|src|run_id|mission_id|stream)"
JSON = r"(?:->>|#>>)"
SOURCE = (r"(?:convert_from\([^)]*\)::jsonb|[a-z_]+\.(?:p|data|payload|query_payload|body|document)"
          r"|\{[a-z_]+\}|[a-z_]+)")
FORWARD = re.compile(r"\b\w+\." + KEY + r"\s*(?:=|<=|>=|<|>|IN|=\s*ANY)\s*\(?\s*" + SOURCE + r"\s*" + JSON, re.I)
REVERSE = re.compile(JSON + r"\s*'[^']*'\s*\)?\s*(?:=|<|>)\s*\w+\." + KEY + r"\b", re.I)

#: Remaining instances per file. Lower a count when you remove one; never raise it.
ALLOWED = {
    # The authorization id is read from the Event's own document and compared
    # to the outer Decision's id; no index on the Event side is skipped.
    "agentos/storage/brain_reads.py": 3,
    # The byte-pinned full-history fallback of pending() (3), the live-probe
    # range read (2), and the fence's own replacement strings (3).
    "agentos/storage/notification_pending.py": 8,
    # The PullRequest delivery edge is reached by its dst index first.
    "agentos/storage/project_graph.py": 1,
}


def _strings(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(part.value if isinstance(part, ast.Constant) else "{x}" for part in node.values)


def instances(text):
    return [match.group(0) for pattern in (FORWARD, REVERSE) for match in pattern.finditer(text)]


def scan(root=ROOT):
    counts = {}
    for path in sorted(root.glob("agentos/**/*.py")):
        found = sum(len(instances(text)) for text in _strings(ast.parse(path.read_text(encoding="utf-8"))))
        if found:
            counts[path.relative_to(root).as_posix()] = found
    return counts


class SqlCostPatternTest(unittest.TestCase):
    def test_the_pattern_is_recognized_in_the_queries_it_slowed(self):
        for sql in ("ref.id=convert_from(origin.body,'UTF8')::jsonb #>> '{payload,navigation,decision_id}'",
                    "AND run.id=r.query_payload->>'run' AND run.type='Run'",
                    "e.dst=q.p->>'decision' AND e.kind='asserted'",
                    "n.query_payload->>'authorization_id'=d.id"):
            with self.subTest(sql):
                self.assertEqual(len(instances(sql)), 1)
        for sql in ("ref.id=origin.decision_id", "e.dst=f.decision", "n.query_payload->>'kind'=%s",
                    "query_payload->>'run' AS run_ref", "m.id=e.src AND m.type='Mission'"):
            with self.subTest(sql):
                self.assertEqual(instances(sql), [])

    def test_no_new_instances_and_the_allowance_only_shrinks(self):
        counts = scan()
        grown = {path: count for path, count in counts.items() if count > ALLOWED.get(path, 0)}
        self.assertEqual(grown, {}, "read the JSON field first behind an OFFSET 0 fence, then compare plain "
                                    "text (see agentos/storage/mission_rows.py)")
        shrunk = {path: (allowed, counts.get(path, 0)) for path, allowed in ALLOWED.items()
                  if counts.get(path, 0) < allowed}
        self.assertEqual(shrunk, {}, "an instance was removed: lower its count in ALLOWED")


if __name__ == "__main__":
    unittest.main()
