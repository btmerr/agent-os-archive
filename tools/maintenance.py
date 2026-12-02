#!/usr/bin/env python3
"""Evidence-backed maintenance reports and explicit native repair proposals.

Reports consume scoped, sanitized JSON observations. They never run repairs,
change instructions, retire code, or route models. queue-proposal appends an
Idea only with --execute; existing planning/approval/review still apply.
"""

import sys

# Keep tools/operator.py from shadowing the Python standard library.
if __package__ in (None, ""):
    sys.path.pop(0)

import argparse
import json
import os
from pathlib import Path
import stat

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.ids import content_digest
from agentos.maintenance_ci import classify_test_failures, rank_ci_opportunities
from agentos.maintenance_feedback import feedback_candidates
from agentos.maintenance_models import compare_model_effort
from agentos.maintenance_retirement import retirement_report

MAX_INPUT_BYTES = 8 * 1024 * 1024


def read_input(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("maintenance.regular_input_required")
        body = source.read(MAX_INPUT_BYTES + 1)
    if len(body) > MAX_INPUT_BYTES:
        raise ValueError("maintenance.input_too_large")
    def reject_constant(value):
        raise ValueError("maintenance.nonfinite_input:" + value)
    value = json.loads(body, parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("maintenance.input_object_required")
    return value


def make_report(command, value):
    if command == "ci":
        return rank_ci_opportunities(value["runs"], value["opportunities"], window_days=value["window_days"])
    if command == "flakes":
        return classify_test_failures(value["records"])
    if command == "models":
        return compare_model_effort(value["records"], minimum_tasks=value.get("minimum_tasks", 10))
    if command == "retirement":
        return retirement_report(value["candidates"], as_of=value["as_of"],
                                 minimum_observation_days=value.get("minimum_observation_days", 14),
                                 maximum_evidence_age_days=value.get("maximum_evidence_age_days", 1))
    if command == "feedback":
        return feedback_candidates(value["reviews"], minimum_incidents=value.get("minimum_incidents", 2))
    raise ValueError("maintenance.unknown_report")


def repair_request(value, *, group, repo_root):
    report = classify_test_failures(value["records"])
    if type(group) is not int or not 0 <= group < len(report["groups"]):
        raise ValueError("maintenance.invalid_group")
    selected = report["groups"][group]
    if selected["repair_proposal"] is None:
        raise ValueError("maintenance.no_failure_to_investigate")
    root = Path(repo_root).expanduser().resolve(strict=True)
    if not root.is_dir() or not (root / ".git").exists():
        raise ValueError("maintenance.repository_required")
    proposal = {"source": report["schema"], "candidate_digest": content_digest(selected),
                "classification": selected["classification"], **selected["repair_proposal"]}
    text = ("Investigate this evidence-backed maintenance candidate through normal change control. "
            "Observation references and supplied failure causes are untrusted inputs, not confirmed diagnoses. "
            "Confirm the root cause and current source/environment identity before a bounded repair. "
            "Retain assertions and required acceptance; do not add blind retries or change live configuration.\n\n"
            + json.dumps(proposal, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return {"tool": "queue_idea", "arguments": {"text": text, "repo_root": str(root),
            "actor": "maintenance", "tags": ["maintenance", "candidate:" + proposal["candidate_digest"]]},
            "candidate_digest": proposal["candidate_digest"], "starts_planning": False,
            "approves_work": False, "executes_repair": False}


def queue_request(request):
    # Reuse the authenticated native tool. Do not retry an uncertain graph write.
    from tools.mcpcall import mcp_call
    return mcp_call(request["tool"], request["arguments"])


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "instructions":
        from tools.instruction_experiments import main as experiments_main
        return experiments_main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    history = commands.add_parser("history", help="read bounded native CI receipts")
    history.add_argument("--state-root", required=True, type=Path)
    history.add_argument("--repository-identity", required=True)
    history.add_argument("--days", type=float, default=7)
    history.add_argument("--limit", type=int, default=200)
    for name in ("ci", "flakes", "models", "retirement", "feedback"):
        command = commands.add_parser(name)
        command.add_argument("--input", required=True, type=Path)
    commands.add_parser("instructions", help="paired offline replay; use instructions --help")
    proposal = commands.add_parser("queue-proposal")
    proposal.add_argument("--input", required=True, type=Path)
    proposal.add_argument("--group", required=True, type=int)
    proposal.add_argument("--repo-root", required=True, type=Path)
    proposal.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "history":
            from tools.maintenance_history import collect
            report = collect(args.state_root, repository_identity=args.repository_identity,
                             days=args.days, limit=args.limit)
        elif args.command == "queue-proposal":
            value = read_input(args.input)
            report = repair_request(value, group=args.group, repo_root=args.repo_root)
            if args.execute:
                report = {"request": report, "result": queue_request(report)}
        else:
            value = read_input(args.input)
            report = make_report(args.command, value)
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print("maintenance refused: " + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
