"""A source-bound code and impact map (roadmap E13).

Built from what the repository already records, not a new graph engine: the
architecture registry (agentos/architecture_modules.json: purpose, owner,
focused tests) and the static import graph of the agentos package (every
``import`` and ``from ... import`` in each module, including the ones inside
functions). For a list of paths, either a plan's writable paths or the files
a change touched, ``impact`` reports each path's registry entry, whether it
is risk-sensitive (guarded, enforcement or agent-instruction paths), the
modules that import it, and the tests whose evidence the change makes stale.
A path the registry does not describe is reported as unknown, never guessed.
Every map names its source: the checkout's HEAD commit (null outside Git)
and the sha256 of the registry it read, since both describe the working tree
on disk rather than any other commit.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
from pathlib import Path
import re
import subprocess

REGISTRY = "agentos/architecture_modules.json"


def module_map(root) -> dict[str, dict]:
    data = json.loads((Path(root) / REGISTRY).read_text())
    return {row["path"]: row for row in data["modules"]}


def _git(root, *args) -> str | None:
    """One line of git output for ``root``, or None when git cannot answer."""
    try:
        result = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(root), *args],
                                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def head_commit(root) -> str | None:
    return _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")


def resolve_commit(root, revision: str) -> str | None:
    return _git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{revision}^{{commit}}")


def source(root) -> dict:
    """The commit and registry a map was read from."""
    digest = hashlib.sha256((Path(root) / REGISTRY).read_bytes()).hexdigest()
    return {"commit": head_commit(root), "registry_digest": "sha256:" + digest}


def _module_name(path: str) -> str:
    return path[:-3].replace("/", ".").removesuffix(".__init__")


def _imports(path: Path, name: str) -> set[str]:
    try:
        tree = ast.parse(path.read_text())
    except (OSError, SyntaxError):
        return set()
    package = name.rsplit(".", 1)[0] if "." in name else name
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names if alias.name.startswith("agentos"))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[:len(base) - (node.level - 1)] if node.level > 1 else base
                target = ".".join([*base, node.module] if node.module else base)
            else:
                target = node.module or ""
            if target.startswith("agentos"):
                found.add(target)
                found.update(f"{target}.{alias.name}" for alias in node.names)
    return found


def import_graph(root) -> dict[str, set[str]]:
    """Module name -> the agentos modules that import it."""
    root = Path(root)
    names = {_module_name(str(path.relative_to(root))): path for path in (root / "agentos").rglob("*.py")}
    importers: dict[str, set[str]] = {name: set() for name in names}
    for name, path in names.items():
        for target in _imports(path, name):
            if target in importers and target != name:
                importers[target].add(name)
    return importers


def _risk(path: str) -> list[str]:
    from . import policy
    labels = []
    for label, patterns in (("agent_instructions", policy.AGENT_INSTRUCTION_PATHS),
                            ("enforcement_core", policy.GOVERNANCE_GUARDED_PATHS),
                            ("guarded", policy.REGISTRY["workflow.guarded_paths"].default)):
        if any(fnmatch.fnmatch(path, pattern) or (pattern.endswith("/*") and path.startswith(pattern[:-1]))
               for pattern in patterns):
            labels.append(label)
    return labels


def impact(root, paths) -> dict:
    root = Path(root)
    modules, importers = module_map(root), import_graph(root)
    rows, stale = [], set()
    for path in sorted(dict.fromkeys(str(p) for p in paths)):
        entry = modules.get(path)
        name = _module_name(path) if path.endswith(".py") else None
        dependents = sorted(importers.get(name, ())) if name else []
        tests = set((entry or {}).get("focused_test_modules") or [])
        for dependent in dependents:
            tests.update((modules.get(dependent.replace(".", "/") + ".py") or {}).get("focused_test_modules") or [])
        stale.update(tests)
        rows.append({
            "path": path, "known": entry is not None,
            "purpose": (entry or {}).get("purpose") if isinstance((entry or {}).get("purpose"), str) else None,
            "owner": (entry or {}).get("domain_owner") if isinstance((entry or {}).get("domain_owner"), str) else None,
            "risk": _risk(path), "imported_by": dependents, "tests": sorted(tests),
            **({} if entry is not None else {"unknown": "not in the architecture registry; edges not mapped"}),
        })
    return {"schema": "agentos.impact-map.v1", "source": source(root), "paths": rows,
            "stale_tests": sorted(stale), "unknown": [row["path"] for row in rows if not row["known"]]}


def changed_paths(root, base, head) -> list[str]:
    output = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(root), "diff", "--name-only", base, head],
                            capture_output=True, text=True, check=True, timeout=60).stdout
    return [line for line in output.splitlines() if line]


def _command_tests(command) -> list[str]:
    """Named modules in a Python unittest argv, in the registry's test_x form."""
    argv = [str(token) for token in command]
    if not argv or Path(argv[0]).name not in ("python", "python3"):
        return []
    try:
        runner = argv.index("-m")
    except ValueError:
        return []
    flags = ("-B", "-E", "-I", "-s", "-S", "-u", "-O", "-OO")
    if argv[runner + 1:runner + 2] != ["unittest"] or any(arg not in flags for arg in argv[1:runner]):
        return []
    return sorted({match[1] for arg in argv[runner + 2:]
                   if (match := re.fullmatch(r"tests\.(test_\w+)(?:\.\w+)*", arg))})


def _criterion_trace(criterion, command_coverage, paths) -> dict:
    commands = [list(command) for command, covered in command_coverage if criterion in covered]
    return {"criterion": criterion, "commands": commands,
            "tests": sorted({test for command in commands for test in _command_tests(command)}),
            "paths": paths}


def trace(root, payload, changed_paths=None) -> dict:
    """Trace each requirement to mapped checks and planned path impact.

    The contract maps commands to criteria, but does not map individual paths
    to criteria: every row carries the complete planned path map. Optional
    observed paths are compared literally with the plan's writable paths.
    This describes coverage and staleness; it does not claim checks passed.
    """
    from .mission_contract import mission_contract
    contract = mission_contract(payload)
    plan = impact(root, contract.writable_paths)
    command_coverage = list(zip(contract.verification_commands, contract.criteria_coverage))
    criteria = [_criterion_trace(criterion, command_coverage, plan["paths"])
                for criterion in contract.success_criteria]
    mapped_tests = {test for row in criteria for test in row["tests"]}
    result = {"schema": "agentos.impact-trace.v1", "source": plan["source"], "criteria": criteria, "plan": plan,
              "stale_tests_unmapped": sorted(set(plan["stale_tests"]) - mapped_tests),
              "unknown": plan["unknown"]}
    if changed_paths is not None:
        observed = impact(root, changed_paths)
        changed = {row["path"] for row in observed["paths"]}
        planned = set(contract.writable_paths)
        result["observed"] = {
            **observed, "changed": sorted(changed),
            "unplanned": sorted(changed - planned), "untouched": sorted(planned - changed),
            "stale_tests_unmapped": sorted(set(observed["stale_tests"]) - mapped_tests),
        }
    return result


def plan_section(root, payload) -> dict:
    """The plan trace when ``root`` is a checkout on disk, else why it is unavailable."""
    if root and Path(root).is_dir() and (Path(root) / REGISTRY).is_file():
        return trace(root, payload)
    return {"available": False, "reason": "repository checkout not on disk"}


def add_cli(sub):
    mapped = sub.add_parser("code-map", help="impact of a change or a plan's paths on modules, risk and tests")
    mapped.add_argument("--repo", type=Path, default=Path("."))
    mapped.add_argument("--base")
    mapped.add_argument("--head", help="must be the checkout's HEAD commit: the map reads the working tree")
    mapped.add_argument("--mission", type=Path, metavar="FILE",
                        help="trace this Mission JSON's criteria; --base/--head become the observed change")
    mapped.add_argument("paths", nargs="*", help="planned writable paths (instead of --base/--head)")


def cli(args, out=None, err=None):
    import sys
    out, err = out or sys.stdout, err or sys.stderr
    if args.head:
        wanted, checkout = resolve_commit(args.repo, args.head), head_commit(args.repo)
        if wanted is None or wanted != checkout:
            print(f"code-map: --head {args.head} is {wanted or 'not a commit'}, but the checkout is at "
                  f"{checkout or 'no commit'}; the map reads the working tree, so check out the head first",
                  file=err)
            return 2
    observed = changed_paths(args.repo, args.base, args.head) if args.base and args.head else None
    if args.mission is not None:
        if args.paths:
            print("code-map: --mission takes no path arguments; give --base/--head for the observed change",
                  file=err)
            return 2
        try:
            payload = json.loads(args.mission.read_text())
        except (OSError, ValueError) as exc:
            print(f"code-map: cannot read Mission {args.mission}: {exc}", file=err)
            return 2
        if not isinstance(payload, dict):
            print(f"code-map: Mission {args.mission} is not a JSON object", file=err)
            return 2
        print(json.dumps(trace(args.repo, payload, observed), indent=2), file=out)
        return 0
    paths = list(args.paths) or observed or []
    print(json.dumps(impact(args.repo, paths), indent=2), file=out)
    return 0
