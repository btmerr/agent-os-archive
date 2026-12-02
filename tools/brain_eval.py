#!/usr/bin/env python3
"""Run, record, and compare the isolated Operator Brain evaluation lane."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.brain_eval import (  # noqa: E402
    compare_runs, load_cases, record_run, run_deterministic, run_shadow,
)
from agentos.paths import state_root  # noqa: E402
from agentos.storage.database import StorageError  # noqa: E402


def _codex_transport(model: str | None, effort: str | None):
    from agentos.oracle.transport import CodexOracleTransport
    from agentos.runner.codex import CodexAdapter
    kwargs = {"executable": CodexAdapter().resolve_executable()}
    if model:
        kwargs["model"] = model
    if effort:
        kwargs["reasoning_effort"] = effort
    return CodexOracleTransport(**kwargs)


def _transport(engine: str, *, model: str | None, effort: str | None):
    if engine == "codex":
        return _codex_transport(model, effort)
    raise ValueError(f"shadow eval engine is not read-only: {engine}")


@contextmanager
def _disposable_projects():
    """A private PostgreSQL cluster for the deterministic cases, removed after.

    The cases never open the live graph; only ``record_run`` writes there.
    """
    from psycopg.conninfo import make_conninfo
    from agentos.brain_eval import fresh_projects
    from agentos.storage.database import Database
    from tools.postgres_rehearsal import native_fixture
    from tools.release_gate import postgres_binaries

    with native_fixture(postgres_binaries()) as (dsn, admin):
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            yield fresh_projects(admin, database)
        finally:
            database.close()


def _deterministic():
    with _disposable_projects() as graphs:
        return run_deterministic(graphs)


def _summary(results: list[dict]) -> dict:
    passed = sum(row.get("passed") is True for row in results)
    return {"total": len(results), "passed": passed,
            "failed": len(results) - passed,
            "pass_rate": passed / len(results) if results else 0.0}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test", action="store_true",
        help="run the eight deterministic cases in temporary state only")
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="run and record a brain_eval_run Evidence")
    run.add_argument("--mode", choices=("deterministic", "shadow"),
                     default="shadow")
    run.add_argument("--engine", choices=("codex",), default="codex")
    run.add_argument("--model")
    run.add_argument("--effort")
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--graph", type=Path)
    compare = sub.add_parser("compare", help="compare two recorded eval runs")
    compare.add_argument("first_id")
    compare.add_argument("second_id")
    compare.add_argument("--graph", type=Path)
    canary_start = sub.add_parser(
        "canary-start", help="record an exact five-queued-Idea cohort")
    canary_start.add_argument("idea_ids", nargs=5)
    canary_start.add_argument("--repo-root", type=Path, default=ROOT)
    canary_start.add_argument("--goal-id", required=True)
    canary_start.add_argument("--actor", default="brian")
    canary_start.add_argument("--graph", type=Path)
    canary_report = sub.add_parser(
        "canary-report", help="record a graph-derived cohort report")
    canary_report.add_argument("start_id")
    canary_report.add_argument("--actor", default="brain_canary")
    canary_report.add_argument("--graph", type=Path)
    sub.add_parser("cases", help="print the versioned case corpus")
    return parser


def _self_test() -> int:
    results = _deterministic()
    report = {"suite_version": load_cases()[0],
              "mode": "deterministic-self-test",
              "aggregate": _summary(results), "results": results}
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["aggregate"]["failed"] == 0 else 1


def _cases() -> int:
    version, cases = load_cases()
    print(json.dumps({"suite_version": version, "cases": cases}, indent=2))
    return 0


def _compare(args) -> int:
    with closing(_native_graph(args.graph)) as graph:
        try:
            report = compare_runs(graph, args.first_id, args.second_id)
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 2
    print(json.dumps(report, indent=2, default=str))
    return 0


def _canary_start(args) -> int:
    from agentos.brain_canary import start_canary
    graph = _native_graph(args.graph)
    try:
        node = start_canary(
            graph, idea_ids=args.idea_ids,
            repo_root=str(args.repo_root.resolve()), actor=args.actor,
            goal_id=args.goal_id)
        print(json.dumps({
            "start_id": node.id, "status": "started",
            "idea_ids": node.payload["idea_ids"],
            "goal_statement": node.payload["goal_statement"],
        }, indent=2))
        return 0
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    finally:
        graph.close()


def _canary_report(args) -> int:
    from agentos.brain_canary import record_report
    graph = _native_graph(args.graph)
    try:
        node = record_report(graph, args.start_id, actor=args.actor)
        print(json.dumps({"report_id": node.id, **dict(node.payload)},
                         indent=2, default=str))
        return 0 if node.payload.get("status") != "failed" else 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    finally:
        graph.close()


def _run(args) -> int:
    if args.repeats < 1:
        print(json.dumps({"error": "repeats must be positive"}), file=sys.stderr)
        return 2
    if args.mode == "deterministic":
        results, engine, model = _deterministic(), "scripted", None
    else:
        transport = _transport(args.engine, model=args.model, effort=args.effort)
        results = run_shadow(transport, repeats=args.repeats, repo_root=ROOT)
        engine = args.engine
        model = args.model or getattr(transport, "model", None)
    graph = _native_graph(args.graph)
    try:
        node = record_run(
            graph, mode=args.mode, results=results, engine=engine, model=model)
    finally:
        graph.close()
    report = {"evidence_id": node.id, "mode": args.mode,
              "engine": engine, "aggregate": _summary(results)}
    print(json.dumps(report, indent=2))
    return 0 if report["aggregate"]["failed"] == 0 else 1


def _native_graph(path):
    """The PostgreSQL project graph that the state root holding ``path`` selects.

    Without ``path``, use the live state root. A state root with no
    PostgreSQL configuration is refused: the SQLite graph is retired.
    """
    from agentos.storage.runtime import open_graph, selected_config
    root = Path(path).parent if path is not None else state_root()
    if selected_config(root) is None:
        raise StorageError(f"brain_eval.native_graph_required:{root}")
    return open_graph(root)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    handlers = {"cases": lambda _args: _cases(), "compare": _compare,
                "canary-start": _canary_start,
                "canary-report": _canary_report, "run": _run}
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        return 2
    try:
        return handler(args)
    except StorageError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
