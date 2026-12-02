#!/usr/bin/env python3
"""Prepare, execute offline, and compare a frozen paired instruction experiment.

The pinned image must contain an offline agent driver. The driver receives
/input/request.json and may write .agentos-observation.json with identity,
tool_calls, tokens, cost_usd, and interventions. These measurements are explicitly
agent-reported. The independent acceptance script runs in a second container.
"""
from __future__ import annotations

import sys

# Keep tools/operator.py from shadowing the Python standard library.
if __package__ in (None, ""):
    sys.path.pop(0)

import argparse
import json
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentos import instruction_experiments as experiments


def _read(path):
    return json.loads(experiments.read_text(path, limit=300_000_000))


def _write(path, data):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    for flag in ("repo", "task", "instruction", "old", "new", "identity",
                 "agent-command", "acceptance-file", "acceptance-criteria", "output"):
        prepare.add_argument("--" + flag, required=True)
    prepare.add_argument("--repeats", type=int, default=3)
    prepare.add_argument("--timeout", type=int, default=600)
    prepare.add_argument("--safety-related", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("--experiment", required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--execute", action="store_true")
    run.add_argument("--scratch-root", help="Existing private directory shared with the local Docker daemon")
    native = commands.add_parser("run-native", help="read-only replay on an existing registered worker")
    native.add_argument("--experiment", required=True)
    native.add_argument("--output", required=True)
    native.add_argument("--core-app", default="agentos-core")
    native.add_argument("--worker", required=True)
    native.add_argument("--verifier-image", required=True)
    native.add_argument("--scratch-root", required=True)
    native.add_argument("--execute", action="store_true")
    compare = commands.add_parser("compare")
    compare.add_argument("--experiment", required=True)
    compare.add_argument("--results", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            manifest = experiments.prepare(
                args.repo, task=experiments.read_text(args.task), instruction=args.instruction,
                original=experiments.read_text(args.old).rstrip("\n"),
                replacement=experiments.read_text(args.new).rstrip("\n"),
                identity=_read(args.identity), agent_command=_read(args.agent_command),
                acceptance_file=args.acceptance_file,
                acceptance_criteria=experiments.read_text(args.acceptance_criteria),
                repeats=args.repeats, timeout=args.timeout,
                safety_related=args.safety_related)
            _write(args.output, manifest)
            print(json.dumps({"experiment_digest": manifest["digest"], "output": args.output}))
        elif args.command in {"run", "run-native"}:
            if args.command == "run-native":
                from tools.instruction_native import NativeRunner
                runner = NativeRunner(core_app=args.core_app, worker=args.worker,
                    verifier_image=args.verifier_image, execute=args.execute)
            else:
                runner = experiments.DockerRunner(execute=args.execute)
            result = experiments.run(_read(args.experiment),
                                     runner,
                                     execute=args.execute, scratch_root=args.scratch_root)
            _write(args.output, result)
            print(json.dumps({"results_digest": result["digest"], "output": args.output}))
        else:
            print(json.dumps(experiments.compare(_read(args.experiment), _read(args.results)), indent=2))
    except (experiments.ExperimentError, OSError, ValueError, KeyError) as error:
        print(f"instruction experiment refused: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
