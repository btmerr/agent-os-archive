#!/usr/bin/env python3
"""Reviewer calibration harness — harvest / replay / report.

Read-only against the graph; follows the tools/*.py convention.

Every command that touches the production corpus goes through the one
strict loader and fails closed — exit 2, nothing replayed, no metric
printed — when the file cannot be vouched for.  Harvest, replay and
report all print represented mission classes, train/held-out counts and
missing splits, so an unready corpus cannot read as a passing one.

  python3 tools/reviewer_calibration.py harvest [--mission-ids ...] [--json]
  python3 tools/reviewer_calibration.py replay --corpus agentos/reviewer_calibration_cases.json [--repeat 1] [--json]
  python3 tools/reviewer_calibration.py report --corpus agentos/reviewer_calibration_cases.json [--json]
"""

from __future__ import annotations

import sys

# Direct script execution must not expose tools/operator.py as stdlib operator.
if __package__ in (None, ""):
    sys.path.pop(0)

import argparse
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.calibration import (  # noqa: E402
    CalibrationError,
    PRODUCTION_CORPUS_PATH,
    calibration_report,
    default_reviewer_config,
    harvest_calibration,
    load_production_corpus,
    production_corpus_document,
    replay_cases,
    validate_reviewer_config,
    reviewer_calibration_projection,
    validate_prediction_bundle,
)
from agentos.ids import content_digest
from agentos.report_graph import ReportGraphError, open_report_graph  # noqa: E402

DEFAULT_CORPUS = PRODUCTION_CORPUS_PATH
STATE_ROOT = Path(os.environ.get("AGENTOS_STATE_ROOT", str(Path.home() / ".local/state/agent-os-v1")))


def _stub_invoker(frozen, config) -> dict:
    goal = str(frozen.get("mission_goal") or "").lower()
    block_keywords = ("race", "enforcement", "security", "incident", "architecture", "defect")
    approve = not any(kw in goal for kw in block_keywords)
    if config.get("mode") == "always_approve":
        approve = True
    elif config.get("mode") == "always_block":
        approve = False
    return {"approve": bool(approve), "blockers": [] if approve else ["stub-blocker"], "notes": "stub"}


def _reviewer_config(args: argparse.Namespace) -> dict:
    if getattr(args, "config", None):
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        if args.mode:
            cfg = {**cfg, "mode": args.mode}
        return validate_reviewer_config(cfg)
    return default_reviewer_config(mode=args.mode or "default")


def _load_or_fail(path: Path) -> dict | None:
    try:
        return load_production_corpus(path)
    except CalibrationError as exc:
        print(json.dumps({"error": str(exc), "corpus": str(path), "ready": False}))
        return None


def _print_coverage(coverage: dict) -> None:
    classes = ", ".join(f"{name}={count}" for name, count in (coverage.get("mission_class_counts") or {}).items()) or "(none)"
    print(f"mission classes: {classes}")
    print(f"missing mission classes (reported, not required): {', '.join(coverage.get('missing_mission_classes') or []) or '(none)'}")
    print(f"splits: train={coverage.get('train_cases')} held_out={coverage.get('held_out_cases')} missing={', '.join(coverage.get('missing_splits') or []) or '(none)'}")
    print(f"missing categories: {', '.join(coverage.get('missing_categories') or []) or '(none)'}")


def cmd_harvest(args: argparse.Namespace) -> int:
    graph_path = Path(args.graph) if args.graph is not None else STATE_ROOT / "graph.sqlite3"
    try:
        with open_report_graph(graph_path, explicit=False) as graph:
            harvest = harvest_calibration(graph, args.mission_ids or None)
    except ReportGraphError as exc:
        print(json.dumps({"error": str(exc), "cases": []}))
        return 2
    cases = harvest["cases"]
    if args.json:
        print(json.dumps(harvest, indent=2))
    else:
        print(f"harvested {len(cases)} bound cases ({len(harvest['exclusions'])} excluded)")
        for case in cases[:20]:
            print(f"  {case['id']}  {case['category']}  {case['split']}  hidden={case['hidden_verdict']}")
        for excluded in harvest["exclusions"][:20]:
            print(f"  excluded {excluded.get('identity')}: {excluded['reason']}")
        _print_coverage(harvest["coverage"])
        print(f"ready: {harvest['readiness']['ready']}")
    if args.output:
        doc = production_corpus_document(cases)
        Path(args.output).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.output}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    corpus = _load_or_fail(Path(args.corpus) if args.corpus else DEFAULT_CORPUS)
    if corpus is None:
        return 2
    try:
        config = _reviewer_config(args)
        replay = replay_cases(corpus["cases"], config, _stub_invoker, repeat=args.repeat)
    except CalibrationError as exc:
        print(json.dumps({"error": str(exc), "ready": False}))
        return 2
    # replay_cases for production returns new shape
    if args.json:
        print(json.dumps({**replay, "coverage": corpus["coverage"], "readiness": corpus["readiness"]}, indent=2))
    else:
        # handle both shapes
        preds = replay.get("predictions", replay)
        if isinstance(preds, dict) and "predictions" not in replay:
            # legacy shape not expected here but handle
            preds = {k: v for k, v in replay.items() if not k.startswith("_")}
        else:
            preds = replay.get("predictions", {})
        print(f"replayed {len(preds)} cases with config {config} (version {replay.get('reviewer_config_version','')[:16]}…) repeat={args.repeat}")
        for cid, pred in list(preds.items())[:10]:
            print(f"  {cid}: {pred}")
        _print_coverage(corpus["coverage"])
        print(f"ready: {corpus['readiness']['ready']}")
    if args.output:
        Path(args.output).write_text(json.dumps(replay, indent=2) + "\n", encoding="utf-8")
    return 0


def _human_rate(value: object) -> str:
    if value is None:
        return "unavailable"
    return str(value)

def _build_bundle_for_report(corpus_result: dict, reviewer_config: dict, args: "argparse.Namespace") -> dict:
    from agentos.calibration import build_replay_request
    # If predictions file provided, load it
    if args.predictions:
        data = json.loads(Path(args.predictions).read_text(encoding="utf-8"))
        # If data is a wrapped bundle with required keys, use as-is (validate later)
        if isinstance(data, dict) and "predictions" in data and ("corpus_version" in data or "corpus_digest" in data):
            # honor embedded reviewer_config if present, else use CLI config
            if data.get("reviewer_config") and not args.config:
                # embedded config will be validated inside projection
                pass
            # repeated predictions may be embedded or separate file
            if args.repeated:
                rep = json.loads(Path(args.repeated).read_text(encoding="utf-8"))
                data = dict(data)
                data["repeated_predictions"] = rep
            return data
        # Raw predictions dict — wrap into strict bundle
        predictions = data if isinstance(data, dict) else {}
        # repeated file overrides
        repeated = None
        if args.repeated:
            repeated = json.loads(Path(args.repeated).read_text(encoding="utf-8"))
        # Use reviewer_config from file if embedded, else CLI config
        rc = reviewer_config
        if isinstance(data, dict) and data.get("reviewer_config"):
            try:
                rc = validate_reviewer_config(data["reviewer_config"])
            except Exception:
                rc = reviewer_config
        request_digests = {}
        for case in corpus_result["cases"]:
            request_digests[str(case.get("id"))] = build_replay_request(case, rc)["request_digest"]
        bundle: dict = {
            "corpus_version": corpus_result["version"],
            "reviewer_config": rc,
            "reviewer_config_version": content_digest(rc),
            "request_digests": request_digests,
            "predictions": dict(predictions),
            "repeat": int(args.repeat) if args.repeat else 1,
        }
        if repeated is not None:
            bundle["repeated_predictions"] = dict(repeated) if isinstance(repeated, dict) else {}
        return bundle
    # No predictions file — produce empty/incomplete bundle without stub generation
    rc = reviewer_config
    request_digests = {}
    for case in corpus_result["cases"]:
        request_digests[str(case.get("id"))] = build_replay_request(case, rc)["request_digest"]
    bundle_empty: dict = {
        "corpus_version": corpus_result["version"],
        "reviewer_config": rc,
        "reviewer_config_version": content_digest(rc),
        "request_digests": request_digests,
        "predictions": {},
        "repeat": int(args.repeat) if args.repeat else 1,
    }
    if args.repeated:
        rep = json.loads(Path(args.repeated).read_text(encoding="utf-8"))
        bundle_empty["repeated_predictions"] = dict(rep) if isinstance(rep, dict) else {}
    elif bundle_empty["repeat"] > 1:
        # repeat>1 without repeated data => unsupported_stability will be reported via readiness
        pass
    return bundle_empty

def cmd_report(args: argparse.Namespace) -> int:
    corpus_path = Path(args.corpus) if args.corpus else DEFAULT_CORPUS
    corpus = _load_or_fail(corpus_path)
    if corpus is None:
        return 2
    try:
        config = _reviewer_config(args)
        bundle = _build_bundle_for_report(corpus, config, args)
        # If bundle came from file with embedded rc, prefer that rc for display but validation will enforce digest
        if isinstance(bundle.get("reviewer_config"), dict):
            config = validate_reviewer_config(bundle["reviewer_config"])
        report = reviewer_calibration_projection(corpus, bundle)
    except CalibrationError as exc:
        print(json.dumps({"error": str(exc), "ready": False}))
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    # Human output — null rates rendered as unavailable, never zero/perfect
    print(f"corpus: {corpus_path} (version {report['corpus_version'][:16]}…)")
    print(f"reviewer_config: {config} (version {report['reviewer_config_version'][:16]}…)")
    print(f"cases: total={report['total_cases']} adjudicated={report['adjudicated_cases']} pending={report['pending_cases']} train={report['train_cases']} held_out={report['held_out_cases']}")
    # Represented / missing
    cov = report.get("coverage", {})
    print(f"represented categories: {', '.join(report.get('represented_categories') or []) or 'none'}")
    print(f"missing categories: {', '.join(report.get('missing_categories') or []) or 'none'}")
    print(f"represented risk_tiers: {', '.join(report.get('represented_risk_tiers') or []) or 'none'}")
    print(f"missing risk_tiers: {', '.join(report.get('missing_risk_tiers') or []) or 'none'}")
    print(f"block precision: {_human_rate(report.get('block_precision'))} recall: {_human_rate(report.get('block_recall'))}")
    print(f"approve precision: {_human_rate(report.get('approve_precision'))} recall: {_human_rate(report.get('approve_recall'))}")
    print(f"precision: {_human_rate(report.get('precision'))}")
    print(f"recall: {_human_rate(report.get('recall'))}")
    print(f"accuracy: {_human_rate(report.get('accuracy'))}")
    print(f"disagreement: {report['disagreement']} ({_human_rate(report.get('disagreement_rate'))})")
    if report.get("disagreement_vs_binding") is not None:
        print(f"disagreement_vs_binding: {_human_rate(report.get('disagreement_vs_binding'))}")
    print(f"severity-weighted calibration: precision={_human_rate(report.get('severity_weighted_precision'))} recall={_human_rate(report.get('severity_weighted_recall'))}")
    print(f"stability: {_human_rate(report.get('stability'))}")
    print(f"attention/cost: tokens={report.get('attention_tokens')} cost_usd={report.get('cost_usd')}")
    print(f"exclusions: {report.get('exclusions', 0)} {report.get('exclusions_by_reason') or {}}")
    print(f"conflicts: {report.get('conflicts', 0)} {report.get('conflicts_by_reason') or {}}")
    _print_coverage(cov)
    readiness = report.get("readiness", {})
    print(f"ready: {readiness.get('ready')} ({', '.join(readiness.get('reasons') or []) or 'no blockers'})")
    print("failure breakdown by mission risk_tier:")
    for tier, stats in (report.get("by_risk_tier") or {}).items():
        print(f"  {tier}: total={stats['total']} tp={stats['tp']} fp={stats['fp']} fn={stats['fn']} tn={stats['tn']} precision={_human_rate(stats['precision'])} recall={_human_rate(stats['recall'])} disagreement_rate={_human_rate(stats['disagreement_rate'])}")
    if not report.get("by_risk_tier"):
        print("  (no risk_tier cases with predictions)")
    print("failure breakdown by category:")
    for cat, stats in (report.get("by_category") or {}).items():
        print(f"  {cat}: total={stats['total']} failures={stats['failures']} precision={_human_rate(stats['precision'])} recall={_human_rate(stats['recall'])}")
    print("failure breakdown by split:")
    for sp, stats in (report.get("by_split") or {}).items():
        print(f"  {sp}: total={stats['total']} precision={_human_rate(stats['precision'])} recall={_human_rate(stats['recall'])}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_h = sub.add_parser("harvest", help="Harvest evidence-bound adjudicated cases")
    p_h.add_argument("--graph", help="path whose parent state root selects the native graph (default $AGENTOS_STATE_ROOT/graph.sqlite3)")
    p_h.add_argument("--mission-ids", nargs="*", default=None)
    p_h.add_argument("--output", help="write harvested cases JSON to file")
    p_h.add_argument("--json", action="store_true")
    p_h.set_defaults(func=cmd_harvest)
    p_r = sub.add_parser("replay", help="Replay corpus through pluggable reviewer invoker (stub by default)")
    p_r.add_argument("--corpus", help="corpus JSON path")
    p_r.add_argument("--config", help="reviewer config JSON path")
    p_r.add_argument("--mode", choices=sorted({"default", "always_approve", "always_block"}), help="stub mode override")
    p_r.add_argument("--repeat", type=int, default=1, help="repeat count for stability")
    p_r.add_argument("--output", help="write predictions JSON to file")
    p_r.add_argument("--json", action="store_true")
    p_r.set_defaults(func=cmd_replay)
    p_rep = sub.add_parser("report", help="Precision/recall report on frozen corpus")
    p_rep.add_argument("--corpus", help="corpus JSON path")
    p_rep.add_argument("--config", help="reviewer config JSON path")
    p_rep.add_argument("--predictions", help="predictions JSON path (else stub replay)")
    p_rep.add_argument("--repeated", help="repeated predictions JSON path for stability")
    p_rep.add_argument("--mode", choices=sorted({"default", "always_approve", "always_block"}), help="stub mode when no predictions file")
    p_rep.add_argument("--repeat", type=int, default=1, help="stub repeat count")
    p_rep.add_argument("--json", action="store_true")
    p_rep.set_defaults(func=cmd_report)
    args = parser.parse_args(argv)
    return args.func(args)

if __name__ == "__main__":
    raise SystemExit(main())
