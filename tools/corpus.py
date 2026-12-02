#!/usr/bin/env python3
"""Build, inspect, search, and evaluate Agent OS's JIT corpus.

Examples:
  python3 tools/corpus.py build
  python3 tools/corpus.py search "pencil hover" -k 8 --scope design
  python3 tools/corpus.py packet --category design --material \
      --stage planning --goal "Design an iPad canvas"
  python3 tools/corpus.py shadow --category security --material \
      --stage review --goal "Review token handling"
  python3 tools/corpus.py eval
  python3 tools/corpus.py doctor
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agentos.corpus import (  # noqa: E402
    CorpusError,
    CorpusRequest,
    STAGES,
    build_index,
    default_db_path,
    doctor as inspect_corpus,
    evaluate,
    make_packet,
    parse_front_matter,
    record_shadow,
    search_index,
)

DEFAULT_DB = default_db_path()
DEFAULT_CASES = REPO / "tests/fixtures/corpus_retrieval_cases.json"


def _front_matter(text: str) -> tuple[dict[str, str], str]:
    """Compatibility seam retained for existing focused tests."""
    return parse_front_matter(text)


def build(db_path: Path) -> int:
    try:
        report = build_index(db_path, repo=REPO)
    except CorpusError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(
        f"indexed {report.chunks} chunks from {report.documents} documents "
        f"-> {report.db_path} ({report.index_digest})"
    )
    return 0


def search(db_path: Path, query: str, k: int, scope: str | None) -> int:
    try:
        hits = search_index(
            query, db_path=db_path, repo=REPO, k=k, scope=scope)
    except CorpusError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not hits:
        print("(no hits)")
        return 0
    for hit in hits:
        location = hit.path + (f"#{hit.heading}" if hit.heading else "")
        print(f"[{hit.bm25:6.2f}] {location} [{hit.kind}/{hit.status}]")
        excerpt = " ".join(hit.excerpt.split())
        print(f"         {excerpt[:260]}")
    return 0


def doctor(db_path: Path) -> int:
    report = inspect_corpus(db_path, repo=REPO)
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return 0 if report.ok else 1


def _request(ns: argparse.Namespace) -> CorpusRequest:
    goal = ns.goal or ns.query
    if not goal:
        raise CorpusError("packet/shadow requires --goal or a positional query")
    return CorpusRequest(
        repository_root=str(REPO), goal=goal, stage=ns.stage,
        category=ns.category,
        doctrine_could_change_decision=(True if ns.material else False),
        materiality_reason=ns.materiality_reason,
        paths=tuple(ns.path), signals=tuple(ns.signal),
        engine=ns.engine, surface=ns.surface,
        verification_command=ns.verification_command,
        exclude_chunk_ids=tuple(ns.exclude_chunk),
    )


def packet_command(ns: argparse.Namespace, *, shadow: bool) -> int:
    try:
        request = _request(ns)
        packet = make_packet(request, db_path=ns.db, repo=REPO)
    except (CorpusError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if shadow:
        path, receipt = record_shadow(request, packet)
        print(json.dumps({
            "status": "recorded", "packet_status": packet.status,
            "packet_digest": packet.packet_digest,
            "receipt": receipt, "path": path.as_posix(),
        }, sort_keys=True))
        return 0
    if ns.json:
        print(json.dumps(packet.to_dict(), indent=2, sort_keys=True))
    elif packet.status == "ready":
        print(packet.render())
    else:
        print(json.dumps({
            "status": packet.status, "reason": packet.trigger_reason,
            "degraded_reason": packet.degraded_reason,
        }, sort_keys=True))
    return 0 if packet.status != "degraded" else 2


def eval_command(ns: argparse.Namespace) -> int:
    try:
        cases = json.loads(ns.cases.read_text(encoding="utf-8"))
        result = evaluate(cases, db_path=ns.db, repo=REPO)
    except (OSError, json.JSONDecodeError, CorpusError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 3


def _add_packet_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("query", nargs="?", default="")
    parser.add_argument("--goal", default="")
    parser.add_argument("--category", default=None)
    parser.add_argument("--material", action="store_true")
    parser.add_argument("--materiality-reason", default=None)
    parser.add_argument("--stage", choices=sorted(STAGES), required=True)
    parser.add_argument("--path", action="append", default=[])
    parser.add_argument("--signal", action="append", default=[])
    parser.add_argument("--engine", default=None)
    parser.add_argument("--surface", default=None)
    parser.add_argument("--verification-command", default=None)
    parser.add_argument("--exclude-chunk", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    build_parser = sub.add_parser("build")
    build_parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    search_parser = sub.add_parser("search")
    search_parser.add_argument("query")
    search_parser.add_argument("-k", type=int, default=8)
    search_parser.add_argument("--scope", default=None)
    search_parser.add_argument("--json", action="store_true")
    search_parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    doctor_parser = sub.add_parser("doctor")
    doctor_parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    packet_parser = sub.add_parser("packet")
    _add_packet_arguments(packet_parser)
    shadow_parser = sub.add_parser("shadow")
    _add_packet_arguments(shadow_parser)

    eval_parser = sub.add_parser("eval")
    eval_parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    eval_parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    ns = parser.parse_args(argv)
    if ns.command == "build":
        return build(ns.db)
    if ns.command == "doctor":
        return doctor(ns.db)
    if ns.command == "search":
        if ns.json:
            try:
                hits = search_index(
                    ns.query, db_path=ns.db, repo=REPO, k=ns.k,
                    scope=ns.scope)
            except CorpusError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(json.dumps([hit.to_dict() for hit in hits], indent=2, sort_keys=True))
            return 0
        return search(ns.db, ns.query, ns.k, ns.scope)
    if ns.command == "packet":
        return packet_command(ns, shadow=False)
    if ns.command == "shadow":
        return packet_command(ns, shadow=True)
    return eval_command(ns)


if __name__ == "__main__":
    raise SystemExit(main())
