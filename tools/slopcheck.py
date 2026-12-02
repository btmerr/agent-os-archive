#!/usr/bin/env python3
"""Measure code slop: erosion and verbosity, after SlopCodeBench.

Implements the two repository-level metrics from "SlopCodeBench: Benchmarking
How Coding Agents Degrade Over Long-Horizon Iterative Tasks"
(arXiv 2603.24755), stdlib-only:

  erosion   = sum(mass(f) for f with CC > 10) / sum(mass(f) for all f)
              where mass(f) = CC(f) * sqrt(SLOC(f))
  verbosity = |flagged lines  U  clone lines| / LOC   (bounded in [0, 1])

Reference points from the paper (Python corpora):
  human-maintained repos:  verbosity 0.15 +/- 0.06, erosion 0.31 +/- 0.17
  agent trajectories:      verbosity 0.33 +/- 0.10, erosion 0.68 +/- 0.20

Pattern flags and cyclomatic complexity are Python-only (ast). Clone
detection is language-agnostic line-window hashing, so .js/.ts files get a
clone-based verbosity and no erosion. The paper's core finding is that
degradation compounds across iterations, so the highest-signal mode is the
delta against a base revision:

  python3 tools/slopcheck.py agentos tools --baseline origin/main

Exit codes: 0 ok; 2 threshold breach (--max-* / --fail-on-worsen); 1 error.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import struct
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

# Grader-grade determinism contract: byte-identical output for the same
# corpus across runs and platforms. Bump SLOPCHECK_VERSION on any output or
# algorithm change, RULESET_VERSION whenever the flag set changes meaning.
SLOPCHECK_VERSION = "1.1.0"
RULESET_VERSION = "1"

HIGH_CC = 10           # Radon's established "high complexity" bound.
CLONE_WINDOW = 6       # consecutive significant lines per clone window
SIGNIFICANT_LEN = 8    # normalized chars for a line to count in a window
ELIF_LADDER = 8        # elif chain length that suggests a dispatch table
HUMAN_BASELINE = {"verbosity": 0.15, "erosion": 0.31}
AGENT_MEAN = {"verbosity": 0.33, "erosion": 0.68}

PY_SUFFIXES = {".py"}
CLONE_ONLY_SUFFIXES = {".js", ".mjs", ".jsx", ".ts", ".tsx"}
DEFAULT_EXCLUDED_DIRS = {
    ".git", "node_modules", "vendor", "__pycache__", ".venv", "venv",
    "dist", "build", ".mypy_cache", ".ruff_cache",
}
DEFAULT_EXCLUDED_MARKS = (".generated.", ".min.")


# -- cyclomatic complexity ---------------------------------------------------

def _cyclomatic_complexity(fn: ast.AST) -> int:
    """McCabe CC of one function, excluding nested function bodies."""
    cc = 1
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While,
                             ast.ExceptHandler, ast.IfExp, ast.Assert)):
            cc += 1
        elif isinstance(node, ast.BoolOp):
            cc += max(0, len(node.values) - 1)
        elif isinstance(node, ast.comprehension):
            cc += 1 + len(node.ifs)
        elif isinstance(node, ast.match_case):
            cc += 1
        stack.extend(ast.iter_child_nodes(node))
    return cc


def _functions(tree: ast.Module) -> list[tuple[str, ast.AST]]:
    found: list[tuple[str, ast.AST]] = []

    def walk(node: ast.AST, prefix: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = ".".join(prefix + [child.name])
                found.append((qual, child))
                walk(child, prefix + [child.name])
            elif isinstance(child, ast.ClassDef):
                walk(child, prefix + [child.name])
            else:
                walk(child, prefix)

    walk(tree, [])
    return found


# -- verbosity pattern flags (the high-signal subset of the paper's rules) ---

def _is_docstring(stmt: ast.stmt) -> bool:
    return (isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str))


def _trivial_wrapper(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """`def f(a, b): return g(a, b)` — a wrapper that adds nothing."""
    args = fn.args
    if (args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs
            or args.defaults or args.kw_defaults):
        return False
    body = fn.body[1:] if fn.body and _is_docstring(fn.body[0]) else fn.body
    if len(body) != 1 or not isinstance(body[0], ast.Return):
        return False
    call = body[0].value
    if (not isinstance(call, ast.Call) or call.keywords
            or not all(isinstance(a, ast.Name) for a in call.args)):
        return False
    params = [a.arg for a in args.args]
    names = [a.id for a in call.args]
    if not params:
        return False
    if names == params:
        return True
    # method forwarding: def m(self, a): return self.other(a)
    return (params[0] in ("self", "cls") and names == params[1:]
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == params[0])


def _elif_chain_length(node: ast.If) -> int:
    length = 1
    while len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
        node = node.orelse[0]
        length += 1
    return length


def _bool_constant_return(stmt: ast.stmt) -> bool:
    return (isinstance(stmt, ast.Return)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, bool))


def _flag_python(tree: ast.Module) -> list[tuple[int, str]]:
    """Return (line, rule) pairs for wasteful patterns."""
    flags: list[tuple[int, str]] = []
    elif_children: set[int] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.If) and len(node.orelse) == 1
                and isinstance(node.orelse[0], ast.If)):
            elif_children.add(id(node.orelse[0]))

    for node in ast.walk(tree):
        if isinstance(node, (ast.ListComp, ast.SetComp)):
            gen = node.generators[0] if len(node.generators) == 1 else None
            if (gen is not None and not gen.ifs and not gen.is_async
                    and isinstance(node.elt, ast.Name)
                    and isinstance(gen.target, ast.Name)
                    and node.elt.id == gen.target.id):
                flags.append((node.lineno, "identity-comprehension"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _trivial_wrapper(node):
                flags.append((node.lineno, "trivial-wrapper"))
        elif isinstance(node, ast.ExceptHandler):
            if all(isinstance(s, ast.Pass) for s in node.body):
                flags.append((node.lineno, "silent-except"))
            elif (len(node.body) == 1 and isinstance(node.body[0], ast.Raise)
                    and node.body[0].exc is None and node.name is None):
                flags.append((node.lineno, "reraise-only-except"))
        elif isinstance(node, ast.If):
            if (id(node) not in elif_children
                    and _elif_chain_length(node) >= ELIF_LADDER):
                flags.append((node.lineno, "elif-ladder"))
            if (len(node.body) == 1 and len(node.orelse) == 1
                    and _bool_constant_return(node.body[0])
                    and _bool_constant_return(node.orelse[0])):
                flags.append((node.lineno, "boolean-return-ladder"))
        elif isinstance(node, ast.Compare):
            if any(isinstance(c, ast.Constant) and isinstance(c.value, bool)
                   for c in node.comparators):
                if all(isinstance(op, (ast.Eq, ast.NotEq, ast.Is, ast.IsNot))
                       for op in node.ops):
                    flags.append((node.lineno, "compare-to-bool-literal"))
            elif (isinstance(node.left, ast.Call)
                    and isinstance(node.left.func, ast.Name)
                    and node.left.func.id == "len" and len(node.ops) == 1
                    and isinstance(node.ops[0], (ast.Eq, ast.NotEq, ast.Gt))
                    and isinstance(node.comparators[0], ast.Constant)
                    and node.comparators[0].value == 0):
                flags.append((node.lineno, "len-zero-check"))

    # single-use intermediate immediately returned: x = expr; return x
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for first, second in zip(body, body[1:]):
            if (isinstance(first, ast.Assign) and len(first.targets) == 1
                    and isinstance(first.targets[0], ast.Name)
                    and isinstance(second, ast.Return)
                    and isinstance(second.value, ast.Name)
                    and second.value.id == first.targets[0].id):
                flags.append((first.lineno, "assign-then-return"))
    return flags


# -- lines, comments, clones -------------------------------------------------

def _code_lines(text: str, suffix: str) -> dict[int, str]:
    """1-based line -> stripped source, comments and blanks removed."""
    out: dict[int, str] = {}
    in_block = False
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if suffix in CLONE_ONLY_SUFFIXES:
            if in_block:
                if "*/" in line:
                    line = line.split("*/", 1)[1].strip()
                    in_block = False
                else:
                    continue
            if line.startswith("//"):
                continue
            if "/*" in line and "*/" not in line:
                line = line.split("/*", 1)[0].strip()
                in_block = True
        elif line.startswith("#"):
            continue
        if line:
            out[number] = " ".join(line.split())
    return out


def _clone_windows(code_lines: dict[int, str]) -> dict[str, list[list[int]]]:
    """digest -> window line-number lists, over significant lines only.

    Content digests, not builtin hash(): string hashing is process-salted,
    so a salt-dependent collision could merge distinct windows in one run
    and not the next — the grader contract requires identical clone counts
    on every run.
    """
    ordered = [(n, s) for n, s in sorted(code_lines.items())
               if len(s) >= SIGNIFICANT_LEN
               and not s.startswith(("import ", "from ", "export "))]
    windows: dict[str, list[list[int]]] = defaultdict(list)
    for i in range(len(ordered) - CLONE_WINDOW + 1):
        chunk = ordered[i:i + CLONE_WINDOW]
        key = hashlib.sha256(
            "\n".join(s for _, s in chunk).encode()).hexdigest()[:16]
        windows[key].append([n for n, _ in chunk])
    return windows


# -- corpus analysis ---------------------------------------------------------

def analyze(corpus: list[tuple[str, str]]) -> dict:
    """Measure a corpus of (relative path, source text) pairs."""
    files: list[dict] = []
    global_windows: dict[str, list[tuple[str, list[int]]]] = defaultdict(list)
    functions: list[dict] = []
    rule_counts: Counter[str] = Counter()
    parse_failures: list[str] = []

    for path, text in corpus:
        suffix = Path(path).suffix
        code = _code_lines(text, suffix)
        entry = {"path": path, "loc": len(code), "flagged": set(),
                 "clone": set(), "language": (
                     "python" if suffix in PY_SUFFIXES else "clone-only")}
        if suffix in PY_SUFFIXES:
            try:
                tree = ast.parse(text)
            except SyntaxError:
                parse_failures.append(path)
                continue
            for line, rule in _flag_python(tree):
                if line in code:
                    entry["flagged"].add(line)
                    rule_counts[rule] += 1
            for qual, fn in _functions(tree):
                sloc = max(1, (fn.end_lineno or fn.lineno) - fn.lineno + 1)
                cc = _cyclomatic_complexity(fn)
                functions.append({
                    "path": path, "name": qual, "cc": cc, "sloc": sloc,
                    "mass": cc * math.sqrt(sloc), "line": fn.lineno,
                })
        for key, window_lines in _clone_windows(code).items():
            for lines in window_lines:
                global_windows[key].append((path, lines))
        files.append(entry)

    by_path = {entry["path"]: entry for entry in files}
    for occurrences in global_windows.values():
        if len(occurrences) < 2:
            continue
        for path, lines in occurrences:
            by_path[path]["clone"].update(lines)

    def summarize(language: str) -> dict:
        rows = [f for f in files if f["language"] == language]
        loc = sum(f["loc"] for f in rows)
        flagged = sum(len(f["flagged"]) for f in rows)
        clone = sum(len(f["clone"]) for f in rows)
        combined = sum(len(f["flagged"] | f["clone"]) for f in rows)
        return {
            "files": len(rows), "loc": loc, "flagged_lines": flagged,
            "clone_lines": clone,
            "test_clone_lines": sum(len(f["clone"]) for f in rows if _is_test_module(f["path"])),
            "verbosity": round(combined / loc, 4) if loc else 0.0,
        }

    total_mass = sum(f["mass"] for f in functions)
    high = [f for f in functions if f["cc"] > HIGH_CC]
    return {
        "slopcheck_version": SLOPCHECK_VERSION,
        "ruleset_version": RULESET_VERSION,
        "python": {
            **summarize("python"),
            "functions": len(functions),
            "high_cc_functions": len(high),
            "erosion": (round(sum(f["mass"] for f in high) / total_mass, 4)
                        if total_mass else 0.0),
        },
        "clone_only": summarize("clone-only"),
        "rules": dict(rule_counts.most_common()),
        "worst_functions": sorted(
            high, key=lambda f: (-f["mass"], f["path"], f["line"]))[:200],
        "worst_files": sorted(
            ({"path": f["path"], "loc": f["loc"],
              "verbose_lines": len(f["flagged"] | f["clone"])}
             for f in files if f["loc"]),
            key=lambda r: (-r["verbose_lines"] / r["loc"],
                           r["path"]))[:200],
        "parse_failures": parse_failures,
    }


# -- corpus loading ----------------------------------------------------------

def _wanted(path: str) -> bool:
    parts = Path(path).parts
    if any(p in DEFAULT_EXCLUDED_DIRS for p in parts):
        return False
    name = Path(path).name
    if any(mark in name for mark in DEFAULT_EXCLUDED_MARKS):
        return False
    return Path(path).suffix in PY_SUFFIXES | CLONE_ONLY_SUFFIXES


def tracked_paths(root: Path) -> list[str]:
    """Every path in the git index, read directly (index formats 2 and 3).

    Contained mission verification may not spawn processes, so the ratchet
    lane reads the index file itself. The listing equals ``git ls-files``:
    the index is kept sorted by path and lists conflict stages the same way.
    """
    dot_git = root / ".git"
    if dot_git.is_file():
        pointer = dot_git.read_text(encoding="utf-8").strip()
        if not pointer.startswith("gitdir: "):
            raise ValueError("git index unavailable")
        git_dir = Path(pointer[len("gitdir: "):])
        if not git_dir.is_absolute():
            git_dir = (root / git_dir).resolve()
    else:
        git_dir = dot_git
    data = (git_dir / "index").read_bytes()
    if data[:4] != b"DIRC":
        raise ValueError("git index unavailable")
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3):
        raise ValueError(f"git index format {version} unsupported")
    paths, offset = [], 12
    for _ in range(count):
        flags = struct.unpack(">H", data[offset + 60:offset + 62])[0]
        header = 64 if version == 3 and flags & 0x4000 else 62
        name_length = flags & 0x0FFF
        start = offset + header
        end = start + name_length if name_length < 0x0FFF else data.index(b"\x00", start)
        paths.append(data[start:end].decode("utf-8"))
        # Fixed header, name and NUL terminator, padded to a multiple of 8.
        offset += (end - offset + 1 + 7) // 8 * 8
    return paths


def tracked_listing(root: Path, targets: list[str]) -> list[str]:
    """Tracked paths under ``targets``; the index first, git only as fallback."""
    try:
        paths = tracked_paths(root)
    except (OSError, ValueError, UnicodeDecodeError, struct.error):
        listing = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--", *targets],
            capture_output=True, text=True, check=True)
        return listing.stdout.splitlines()
    wanted = [target.rstrip("/") for target in targets]
    if not wanted or "." in wanted:
        return paths
    return [path for path in paths
            if any(path == target or path.startswith(target + "/") for target in wanted)]


def load_worktree(root: Path, targets: list[str],
                  extra_excludes: list[str]) -> list[tuple[str, str]]:
    corpus = []
    for rel in tracked_listing(root, targets):
        if not _wanted(rel) or any(x in rel for x in extra_excludes):
            continue
        try:
            corpus.append((rel, (root / rel).read_text(encoding="utf-8")))
        except (UnicodeDecodeError, OSError):
            continue
    return corpus


def load_revision(root: Path, revision: str, targets: list[str],
                  extra_excludes: list[str]) -> list[tuple[str, str]]:
    listing = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "--name-only", revision,
         "--", *targets],
        capture_output=True, text=True, check=True)
    corpus = []
    for rel in listing.stdout.splitlines():
        if not _wanted(rel) or any(x in rel for x in extra_excludes):
            continue
        shown = subprocess.run(
            ["git", "-C", str(root), "show", f"{revision}:{rel}"],
            capture_output=True, text=True)
        if shown.returncode == 0:
            corpus.append((rel, shown.stdout))
    return corpus


# -- ratchet measures (merge-time baseline reconciliation) -------------------
#
# The structure ratchet (tests/test_structure_ratchet.py, tools/
# slopcheck_baselines.json) tracks a small set of (subject, measure) pairs:
# the repo-wide near-clone line count, and loc/high_cc_functions/
# high_cc_mass for each declared hotspot file. These helpers give both the
# live/historical measurement and the recorded-baseline read/write for any
# one pair, so a caller (a test, or agentos/runner/deliver.py's merge-time
# reconciliation) can compute deltas and predictions without duplicating the
# corpus-loading and report-shaping logic.

RATCHET_HOTSPOT_MEASURES = ("loc", "high_cc_functions", "high_cc_mass")
RATCHET_DELETION_MEASURES = (
    "mission_service_forwarding_methods",
    "required_dependency_getattr_fallbacks",
    "unknown_architecture_module_fields",
)
RATCHET_REPO_MEASURES = ("near_clone_lines", *RATCHET_DELETION_MEASURES)
RATCHET_BASELINES = "tools/slopcheck_baselines.json"
RATCHET_LEDGER = "tools/slopcheck_debt_ledger.json"
RATCHET_LEDGER_MAX_RECORDS = 128
RATCHET_LEDGER_MAX_BYTES = 128 * 1024
RATCHET_BASELINES_MAX_BYTES = 16 * 1024


def _tracked_text(root: Path, path: str, revision: str | None = None) -> str:
    if revision is None:
        return (root / path).read_text(encoding="utf-8")
    shown = subprocess.run(
        ["git", "-C", str(root), "show", f"{revision}:{path}"],
        capture_output=True, text=True, check=True)
    return shown.stdout


def _method_body(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    return node.body[1:] if node.body and _is_docstring(node.body[0]) else node.body


def _composed_owner_call(call: ast.Call) -> bool:
    """Whether a call terminates at a MissionService composed owner.

    Direct owner calls and the established ``self._admission_controller()``
    accessor are both forwarding seams. Calls back to another ordinary
    MissionService method are deliberately not classified as composition.
    """
    func = call.func
    if not isinstance(func, ast.Attribute):
        return False
    value = func.value
    if (isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and value.value.id == "self"):
        return value.attr in {
            "_admission", "_mission_settlement", "_summary_pages",
            "_workflow_effect_queue",
        }
    return (isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "self"
            and value.func.attr == "_admission_controller")


def measure_mission_service_forwarding_methods(
    root: Path, *, revision: str | None = None,
) -> int:
    try:
        tree = ast.parse(_tracked_text(root, "agentos/service.py", revision))
    except (OSError, subprocess.CalledProcessError):
        return 0
    service = next(
        (node for node in tree.body
         if isinstance(node, ast.ClassDef) and node.name == "MissionService"),
        None)
    if service is None:
        return 0
    count = 0
    for node in service.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = _method_body(node)
        if (len(body) == 1 and isinstance(body[0], ast.Return)
                and isinstance(body[0].value, ast.Call)
                and _composed_owner_call(body[0].value)):
            count += 1
    return count


def measure_required_dependency_getattr_fallbacks(
    root: Path, *, revision: str | None = None,
) -> int:
    """Count production ``getattr(self, name, default)`` dependency seams."""
    count = 0
    paths = ([path for path, _ in load_revision(root, revision, ["agentos"], [])]
             if revision is not None else
             [path for path, _ in load_worktree(root, ["agentos"], [])])
    for path in sorted(path for path in paths if path.endswith(".py")):
        try:
            tree = ast.parse(_tracked_text(root, path, revision))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and len(node.args) >= 3
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == "self"):
                count += 1
    return count


def measure_unknown_architecture_module_fields(
    root: Path, *, revision: str | None = None,
) -> int:
    try:
        payload = json.loads(_tracked_text(
            root, "agentos/architecture_modules.json", revision))
    except (OSError, subprocess.CalledProcessError):
        return 0
    return sum(
        1 for module in payload.get("modules", [])
        for key, value in module.items()
        if key != "path" and isinstance(value, dict)
        and value.get("status") == "unknown"
    )


def measure_deletion_counters(
    root: Path, *, revision: str | None = None,
) -> dict[str, int]:
    return {
        "mission_service_forwarding_methods":
            measure_mission_service_forwarding_methods(root, revision=revision),
        "required_dependency_getattr_fallbacks":
            measure_required_dependency_getattr_fallbacks(root, revision=revision),
        "unknown_architecture_module_fields":
            measure_unknown_architecture_module_fields(root, revision=revision),
    }


def ratchet_values(baselines: dict, section: str = "ceilings") -> dict:
    """Return one canonical section, accepting legacy fixtures in callers."""
    value = baselines.get(section)
    return value if isinstance(value, dict) else baselines


def _canonical_number(value):
    if isinstance(value, float):
        value = round(value, 4)
        return 0.0 if value == 0 else value
    return value


def canonical_json(payload: dict) -> str:
    return json.dumps(
        payload, allow_nan=False, indent=1, sort_keys=True,
        separators=(",", ": ")) + "\n"


def load_debt_ledger(path: Path) -> dict:
    raw = path.read_bytes()
    if len(raw) > RATCHET_LEDGER_MAX_BYTES:
        raise ValueError("debt ledger exceeds 128 KiB")
    try:
        ledger = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"debt ledger is not valid JSON: {exc}") from exc
    if (not isinstance(ledger, dict)
            or ledger.get("schema") != "agentos.slopcheck-debt-ledger.v1"
            or not isinstance(ledger.get("records"), list)):
        raise ValueError("debt ledger must use agentos.slopcheck-debt-ledger.v1")
    records = ledger["records"]
    if len(records) > RATCHET_LEDGER_MAX_RECORDS:
        raise ValueError("debt ledger exceeds 128 records")
    for index, record in enumerate(records):
        if not isinstance(record, dict) or not isinstance(record.get("kind"), str):
            raise ValueError(f"debt ledger record {index} is malformed")
        if record["kind"] == "ceiling_authorization":
            required = {"kind", "owner_decision", "subject", "measure", "ceiling"}
            if (set(record) != required
                    or not isinstance(record["owner_decision"], str)
                    or not record["owner_decision"].strip()
                    or not isinstance(record["subject"], str)
                    or not isinstance(record["measure"], str)
                    or isinstance(record["ceiling"], bool)
                    or not isinstance(record["ceiling"], (int, float))
                    or not math.isfinite(record["ceiling"])):
                raise ValueError(
                    f"debt ledger ceiling authorization {index} is malformed")
        elif record["kind"] == "debt_explanations":
            if (set(record) != {"kind", "subject", "exceptions"}
                    or not isinstance(record["subject"], str)
                    or not isinstance(record["exceptions"], dict)
                    or not all(isinstance(k, str) and k.startswith("_")
                               and isinstance(v, str)
                               for k, v in record["exceptions"].items())):
                raise ValueError(
                    f"debt ledger explanation record {index} is malformed")
        else:
            raise ValueError(f"debt ledger record {index} has unknown kind")
    return ledger


def _ceiling_authorized(ledger: dict, subject: str, measure: str, value) -> bool:
    return any(
        record.get("kind") == "ceiling_authorization"
        and record.get("subject") == subject
        and record.get("measure") == measure
        and record.get("ceiling") == value
        for record in ledger["records"])


# Owner ruling 2026-09-24 (Brian): a hotspot's line count may grow by a
# small amount per change without authorization, as long as its complexity
# does not grow. Complexity and near-clone ceilings stay strict.
LOC_GROWTH_ALLOWANCE = 50


def loc_growth_allowed(grown_by, complexity: dict, ceilings: dict) -> bool:
    """True when ``grown_by`` extra lines fit the allowance and every
    complexity measure is within its ceiling."""
    return (0 < grown_by <= LOC_GROWTH_ALLOWANCE and all(
        measure in complexity and measure in ceilings
        and complexity[measure] <= ceilings[measure]
        for measure in ("high_cc_functions", "high_cc_mass")))


def ceiling_growth_failures(current: dict, previous: dict,
                            ledger: dict) -> list[str]:
    """Reject hand-raised ceilings without an exact ledger authorization."""
    failures = []
    current_values = _measure_only(ratchet_values(current))
    previous_values = _measure_only(ratchet_values(previous))
    for subject, measure, ceiling in _ratchet_pairs(current_values):
        old = get_ratchet_value(previous, subject, measure)
        if (measure == "loc" and old is not None and loc_growth_allowed(
                ceiling - old, current_values["hotspots"].get(subject, {}),
                previous_values["hotspots"].get(subject, {}))):
            continue
        if (old is not None and ceiling > old
                and not _ceiling_authorized(
                    ledger, subject, measure, ceiling)):
            failures.append(
                f"structure ratchet: {subject} {measure} ceiling increased "
                f"from {old} to {ceiling} without authorization. Remedy: "
                "shrink the measure or add a matching owner-decision "
                f"authorization to {RATCHET_LEDGER}.")
    return failures


def previous_ratchet_baselines(root: Path, current: dict) -> dict | None:
    """Read the checked predecessor for worktree and committed gate runs."""
    head = subprocess.run(
        ["git", "-C", str(root), "show", f"HEAD:{RATCHET_BASELINES}"],
        capture_output=True, text=True, check=False)
    if head.returncode != 0:
        return None
    try:
        head_payload = json.loads(head.stdout)
    except json.JSONDecodeError:
        return None
    revision = "HEAD^" if head_payload == current else "HEAD"
    previous = subprocess.run(
        ["git", "-C", str(root), "show", f"{revision}:{RATCHET_BASELINES}"],
        capture_output=True, text=True, check=False)
    if previous.returncode != 0:
        return None
    try:
        payload = json.loads(previous.stdout)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _hotspot_measures(report: dict, path: str) -> dict:
    """loc/high_cc_functions/high_cc_mass for one hotspot's slopcheck report."""
    if Path(path).suffix in PY_SUFFIXES:
        py = report["python"]
        high_cc_mass = round(
            sum(fn["mass"] for fn in report["worst_functions"]), 4)
        return {"loc": py["loc"], "high_cc_functions": py["high_cc_functions"],
                "high_cc_mass": high_cc_mass}
    co = report["clone_only"]
    return {"loc": co["loc"], "high_cc_functions": 0, "high_cc_mass": 0.0}


def measure_hotspot(root: Path, path: str, *, revision: str | None = None) -> dict:
    """Live (``revision=None``) or historical loc/high_cc_functions/
    high_cc_mass for one ratcheted hotspot file."""
    corpus = (load_revision(root, revision, [path], []) if revision is not None
              else load_worktree(root, [path], []))
    return _hotspot_measures(analyze(corpus), path)


def _is_test_module(path: str) -> bool:
    return path.startswith("tests/")


def _clone_split(root: Path, revision: str | None) -> tuple[int, int]:
    corpus = (load_revision(root, revision, ["."], []) if revision is not None
              else load_worktree(root, ["."], []))
    report = analyze(corpus)
    total = report["python"]["clone_lines"] + report["clone_only"]["clone_lines"]
    tests = report["python"]["test_clone_lines"] + report["clone_only"]["test_clone_lines"]
    return total - tests, tests


def measure_near_clone_lines(root: Path, *, revision: str | None = None) -> int:
    """Live or historical repo-wide near-clone line count in production files.

    Clone lines inside tests/ are advisory (measure_test_near_clone_lines):
    shared setup in a second test case moved the repo ceiling and failed
    landings with no behavioral defect (PR #1248, change 2). A window that a
    production file shares with a test still counts on the production side.
    """
    return _clone_split(root, revision)[0]


def measure_test_near_clone_lines(root: Path, *, revision: str | None = None) -> int:
    """Advisory near-clone lines inside tests/; reported, never ratcheted."""
    return _clone_split(root, revision)[1]


def measure_ratchet_subject(root: Path, subject: str, measure: str, *,
                            revision: str | None = None):
    """Live or historical value for one (subject, measure) ratchet pair.

    ``subject`` is ``"repo"`` for the repo-wide near_clone_lines measure, or
    a hotspot's path for its loc/high_cc_functions/high_cc_mass.
    """
    if subject == "repo" and measure == "near_clone_lines":
        return measure_near_clone_lines(root, revision=revision)
    if subject == "repo" and measure in RATCHET_DELETION_MEASURES:
        return measure_deletion_counters(root, revision=revision)[measure]
    return measure_hotspot(root, subject, revision=revision)[measure]


def get_ratchet_value(baselines: dict, subject: str, measure: str):
    """Recorded baseline value for one (subject, measure) pair, or None
    when the subject or measure is not present in `baselines`."""
    values = ratchet_values(baselines)
    if subject == "repo":
        return values.get(measure)
    hotspot = (values.get("hotspots") or {}).get(subject)
    return hotspot.get(measure) if isinstance(hotspot, dict) else None


def set_ratchet_value(baselines: dict, subject: str, measure: str, value) -> None:
    """Write one (subject, measure) ratchet value into `baselines` in place."""
    values = ratchet_values(baselines)
    if subject == "repo":
        values[measure] = _canonical_number(value)
    else:
        values.setdefault("hotspots", {}).setdefault(subject, {})[measure] = (
            _canonical_number(value))


def ratchet_measurements(root: Path, hotspots: list[str] | tuple[str, ...], *,
                         revision: str | None = None) -> dict:
    observations = {
        "hotspots": {
            path: {key: _canonical_number(value) for key, value in
                   measure_hotspot(root, path, revision=revision).items()}
            for path in sorted(hotspots)
        },
        "near_clone_lines": measure_near_clone_lines(root, revision=revision),
        **measure_deletion_counters(root, revision=revision),
    }
    return observations


def _ratchet_pairs(values: dict):
    for measure in RATCHET_REPO_MEASURES:
        if measure in values:
            yield "repo", measure, values[measure]
    for subject, entry in sorted((values.get("hotspots") or {}).items()):
        for measure in RATCHET_HOTSPOT_MEASURES:
            if measure in entry:
                yield subject, measure, entry[measure]


def _measure_only(values: dict) -> dict:
    result = {"hotspots": {}}
    for measure in RATCHET_REPO_MEASURES:
        if measure in values:
            result[measure] = _canonical_number(values[measure])
    for subject, entry in sorted((values.get("hotspots") or {}).items()):
        result["hotspots"][subject] = {
            measure: _canonical_number(entry[measure])
            for measure in RATCHET_HOTSPOT_MEASURES if measure in entry
        }
    return result


def generate_ratchet_baselines(
    root: Path, *, baselines: dict | None = None, ledger: dict | None = None,
    reconciliation: dict | None = None, validate_previous: bool = True,
) -> tuple[dict, list[list[object]]]:
    """Explicitly tighten ceilings; live observations are never checked in.

    Existing ceilings ratchet down automatically. Growth requires either
    the LOC allowance or an exact owner-decision record in the debt ledger.
    Missing measures are initial pins and therefore do not constitute a
    ceiling raise.
    """
    baseline_path = root / RATCHET_BASELINES
    if baselines is None:
        baselines = json.loads(baseline_path.read_text(encoding="utf-8"))
    if ledger is None:
        ledger = load_debt_ledger(root / RATCHET_LEDGER)
    if validate_previous and "ceilings" in baselines:
        previous = previous_ratchet_baselines(root, baselines)
        if previous is not None:
            failures = ceiling_growth_failures(baselines, previous, ledger)
            if failures:
                raise ValueError("\n".join(failures))
    old_ceilings = _measure_only(ratchet_values(baselines, "ceilings"))
    hotspots = sorted((old_ceilings.get("hotspots") or {}).keys())
    observations = ratchet_measurements(root, hotspots)
    ceilings = json.loads(json.dumps(old_ceilings))
    changes: list[list[object]] = []
    for subject, measure, live in _ratchet_pairs(observations):
        old = get_ratchet_value({"ceilings": ceilings}, subject, measure)
        if old is None or live < old:
            set_ratchet_value({"ceilings": ceilings}, subject, measure, live)
        elif live > old:
            allowed_loc = measure == "loc" and loc_growth_allowed(
                live - old, observations["hotspots"][subject],
                old_ceilings["hotspots"][subject])
            if not allowed_loc and not _ceiling_authorized(ledger, subject, measure, live):
                raise ValueError(
                    f"structure ratchet: {subject} {measure} grew by "
                    f"{live - old} (live {live} > ceiling {old}). Remedy: "
                    "shrink the measure or add a matching owner-decision "
                    f"authorization to {RATCHET_LEDGER}.")
            set_ratchet_value({"ceilings": ceilings}, subject, measure, live)
        new = get_ratchet_value({"ceilings": ceilings}, subject, measure)
        if old != new:
            label = measure if subject == "repo" else f"{subject} {measure}"
            changes.append([label, old, new])
    result = {
        "ceilings": ceilings,
        "slopcheck_version": SLOPCHECK_VERSION,
        "update_rule": (
            "Reductions pass without re-recording. Explicit updates lower ceilings. "
            "A file's LOC ceiling may increase by up to 50 per change while complexity "
            "remains within its ceilings; other increases require a matching owner-decision authorization in "
            "tools/slopcheck_debt_ledger.json."
        ),
    }
    if reconciliation is not None:
        result["reconciliation"] = reconciliation
    elif isinstance(baselines.get("reconciliation"), dict):
        result["reconciliation"] = baselines["reconciliation"]
    encoded = canonical_json(result).encode("utf-8")
    if len(encoded) > RATCHET_BASELINES_MAX_BYTES:
        raise ValueError("slopcheck baselines exceed 16 KiB")
    return result, changes


def write_ratchet_baselines(root: Path) -> list[list[object]]:
    result, changes = generate_ratchet_baselines(root)
    (root / RATCHET_BASELINES).write_text(
        canonical_json(result), encoding="utf-8")
    return changes


def predict_ratchet_measure(
    root: Path, subject: str, measure: str, *, recorded_candidate,
    approved_base: str, main_tip: str,
) -> dict:
    """This mission's own approved delta for one ratchet measure, and the
    expected composed-tree value once ``main_tip`` already carries whatever
    a concurrent sibling mission independently, legally landed.

    ``recorded_candidate`` is the value THIS mission's own diff recorded for
    the measure (read from its own tools/slopcheck_baselines.json). Uses
    load_revision/analyze only: no worktree checkout of ``approved_base`` or
    ``main_tip`` is required.
    """
    live_at_base = measure_ratchet_subject(
        root, subject, measure, revision=approved_base)
    delta = recorded_candidate - live_at_base
    if isinstance(delta, float):
        delta = round(delta, 4)
    live_at_main_tip = measure_ratchet_subject(
        root, subject, measure, revision=main_tip)
    expected = live_at_main_tip + delta
    if isinstance(expected, float):
        expected = round(expected, 4)
    return {
        "live_at_approved_base": live_at_base, "mission_delta": delta,
        "live_at_main_tip": live_at_main_tip, "expected_composed": expected,
    }


# -- hotspots and deadness (deslop M2) ----------------------------------------

def file_churn(root: Path, since: str) -> Counter[str]:
    """Commits touching each path since REV or a '<N>d' day window."""
    if since.endswith("d") and since[:-1].isdigit():
        window = ["--since", f"{since[:-1]} days ago"]
    else:
        window = [f"{since}..HEAD"]
    log = subprocess.run(
        ["git", "-C", str(root), "log", "--name-only",
         "--pretty=format:", *window],
        capture_output=True, text=True, check=True)
    return Counter(line for line in log.stdout.splitlines() if line)


def rank_hotspots(functions: list[dict], churn: Counter[str],
                  covered: dict[str, set[int]] | None) -> list[dict]:
    """The deslop work-queue: mass x file-churn, coverage-qualified.

    Functions in files nobody edits are stable debt, not compounding debt;
    the paper's degradation lives where mass and churn overlap. A target
    whose region shows no line coverage is marked needs-tests-first and is
    not eligible for a refactor mission until the safety net exists.
    """
    rows = []
    for fn in functions:
        commits = churn.get(fn["path"], 0)
        if fn["cc"] <= HIGH_CC or commits == 0:
            continue
        row = {**fn, "commits": commits,
               "hotspot": round(fn["mass"] * commits, 1)}
        if covered is None:
            row["coverage"] = "unknown"
        else:
            lines = covered.get(fn["path"], set())
            span = set(range(fn["line"], fn["line"] + fn["sloc"]))
            row["coverage"] = ("covered" if lines & span
                               else "needs-tests-first")
        rows.append(row)
    return sorted(rows, key=lambda r: (-r["hotspot"], r["path"], r["line"]))


def _load_coverage(data_file: Path) -> dict[str, set[int]]:
    """path -> executed line numbers from a coverage.py data file."""
    try:
        from coverage import CoverageData
    except ImportError:
        raise SystemExit(
            "deadness/coverage modes need the 'coverage' package "
            "(see docs/DEPENDENCY_POLICY.md); install it or drop "
            "--coverage-data")
    data = CoverageData(basename=str(data_file))
    data.read()
    covered: dict[str, set[int]] = {}
    for measured in data.measured_files():
        lines = data.lines(measured) or []
        covered[str(Path(measured))] = set(lines)
    return covered


def _new_lines_by_file(root: Path, diff_base: str) -> dict[str, set[int]]:
    """path -> added line numbers in diff_base..worktree, python files only."""
    diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--unified=0", diff_base, "--"],
        capture_output=True, text=True, check=True)
    added: dict[str, set[int]] = defaultdict(set)
    current = ""
    for line in diff.stdout.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
        elif line.startswith("@@") and current.endswith(".py"):
            # @@ -a,b +start,count @@
            plus = line.split("+", 1)[1].split(" ", 1)[0]
            start, _, count = plus.partition(",")
            begin = int(start)
            span = int(count) if count else 1
            added[current].update(range(begin, begin + span))
    return dict(added)


def deadness(root: Path, covered: dict[str, set[int]],
             diff_base: str) -> dict:
    """uncovered_new_lines / new_lines for the diff against diff_base."""
    by_abs = {str((root / rel).resolve()): lines
              for rel, lines in _new_lines_by_file(root, diff_base).items()}
    new_total = sum(len(v) for v in by_abs.values())
    uncovered = sum(
        len(lines - covered.get(path, set()))
        for path, lines in by_abs.items())
    return {
        "new_lines": new_total,
        "uncovered_new_lines": uncovered,
        "deadness": round(uncovered / new_total, 4) if new_total else 0.0,
    }


# -- reporting ---------------------------------------------------------------

def _print_summary(label: str, report: dict, top: int) -> None:
    py = report["python"]
    print(f"== {label} ==")
    print(f"python: {py['files']} files, {py['loc']} LOC, "
          f"{py['functions']} functions "
          f"({py['high_cc_functions']} with CC > {HIGH_CC})")
    print(f"  erosion   {py['erosion']:.3f}   "
          f"(human ~{HUMAN_BASELINE['erosion']}, "
          f"agent mean ~{AGENT_MEAN['erosion']})")
    print(f"  verbosity {py['verbosity']:.3f}   "
          f"(human ~{HUMAN_BASELINE['verbosity']}, "
          f"agent mean ~{AGENT_MEAN['verbosity']})  "
          f"[flags {py['flagged_lines']}, clone lines {py['clone_lines']}]")
    co = report["clone_only"]
    if co["files"]:
        print(f"js/ts (clone-only): {co['files']} files, {co['loc']} LOC, "
              f"clone verbosity {co['verbosity']:.3f}")
    if report["rules"]:
        shown = ", ".join(f"{k} x{v}" for k, v in
                          list(report["rules"].items())[:8])
        print(f"  top flags: {shown}")
    if report["worst_functions"]:
        print(f"  heaviest high-CC functions (top {top}):")
        for fn in report["worst_functions"][:top]:
            print(f"    CC {fn['cc']:>3}  {fn['path']}:{fn['line']}  "
                  f"{fn['name']}  ({fn['sloc']} lines)")
    if report["parse_failures"]:
        print(f"  unparsed: {', '.join(report['parse_failures'][:5])}")


def _print_delta(current: dict, baseline: dict) -> dict:
    deltas = {}
    for metric in ("erosion", "verbosity"):
        deltas[metric] = round(
            current["python"][metric] - baseline["python"][metric], 4)
    print("== delta (current - baseline) ==")
    for metric, value in deltas.items():
        direction = "WORSE" if value > 0 else ("better" if value < 0 else "flat")
        print(f"  {metric:<9} {value:+.4f}  {direction}")
    grew = (current["python"]["high_cc_functions"]
            - baseline["python"]["high_cc_functions"])
    print(f"  high-CC functions {grew:+d} "
          f"({baseline['python']['high_cc_functions']} -> "
          f"{current['python']['high_cc_functions']})")
    return deltas


# -- self test ---------------------------------------------------------------

_SLOPPY = '''
def keep(values):
    result = [v for v in values]
    return result

def wrapper(a, b):
    return real(a, b)

def is_big(n):
    if n > 10:
        return True
    else:
        return False

def risky():
    try:
        launch()
    except Exception:
        pass

def branchy(v):
    if v and v > 1 and v > 2:
        for i in range(v):
            while i:
                if i == 1:
                    i = 0
                elif i == 2:
                    i = 0
                elif i == 3:
                    i = 0
                elif i == 4:
                    i = 0
                elif i == 5:
                    i = 0
                elif i == 6:
                    i = 0
                elif i == 7:
                    i = 0
                elif i == 8:
                    i = 0
    return v

def duplicated_one(order):
    total_price_amount = order.price * order.quantity_value
    discount_rate_value = lookup_discount(order.customer_account)
    shipping_cost_value = shipping_table[order.region_code]
    tax_amount_value = total_price_amount * tax_rate_for(order)
    grand_total_value = total_price_amount + shipping_cost_value
    return grand_total_value - discount_rate_value + tax_amount_value

def duplicated_two(order):
    total_price_amount = order.price * order.quantity_value
    discount_rate_value = lookup_discount(order.customer_account)
    shipping_cost_value = shipping_table[order.region_code]
    tax_amount_value = total_price_amount * tax_rate_for(order)
    grand_total_value = total_price_amount + shipping_cost_value
    return grand_total_value - discount_rate_value + tax_amount_value
'''

_CLEAN = '''
def keep(values):
    return sorted(values, key=str.lower)

def is_big(n):
    return n > 10

def totals(order):
    price = order.price * order.quantity
    return price + shipping_table[order.region] - lookup_discount(order)
'''


def _self_test() -> int:
    sloppy = analyze([("sloppy.py", _SLOPPY)])
    clean = analyze([("clean.py", _CLEAN)])
    checks = {
        "identity comprehension flagged":
            sloppy["rules"].get("identity-comprehension", 0) == 1,
        "assign-then-return flagged":
            sloppy["rules"].get("assign-then-return", 0) >= 1,
        "trivial wrapper flagged":
            sloppy["rules"].get("trivial-wrapper", 0) == 1,
        "boolean return ladder flagged":
            sloppy["rules"].get("boolean-return-ladder", 0) == 1,
        "silent except flagged":
            sloppy["rules"].get("silent-except", 0) == 1,
        "elif ladder flagged":
            sloppy["rules"].get("elif-ladder", 0) == 1,
        "clone lines detected":
            sloppy["python"]["clone_lines"] >= 2 * CLONE_WINDOW,
        "erosion nonzero on branchy corpus":
            0 < sloppy["python"]["erosion"] <= 1,
        "clean corpus unflagged":
            clean["python"]["verbosity"] == 0.0
            and clean["python"]["erosion"] == 0.0,
        # Grader contract: same corpus, byte-identical result — clone keys
        # are content digests, orderings carry total tie-breaks.
        "repeat analysis is byte-identical":
            json.dumps(sloppy, sort_keys=True, default=sorted)
            == json.dumps(analyze([("sloppy.py", _SLOPPY)]),
                          sort_keys=True, default=sorted),
        "output stamps tool and ruleset versions":
            sloppy["slopcheck_version"] == SLOPCHECK_VERSION
            and sloppy["ruleset_version"] == RULESET_VERSION,
        "equal-mass ordering is total":
            (lambda rows: rows == sorted(
                rows, key=lambda f: (-f["mass"], f["path"], f["line"])))(
                analyze([("b.py", _SLOPPY), ("a.py", _SLOPPY)])
                ["worst_functions"]),
        "hotspots rank by mass x churn with coverage qualification":
            (lambda rows: [(r["path"], r["coverage"]) for r in rows]
             == [("hot.py", "needs-tests-first"), ("cool.py", "covered")])(
                rank_hotspots(
                    [{"path": "hot.py", "name": "f", "cc": 20, "sloc": 25,
                      "mass": 100.0, "line": 1},
                     {"path": "cool.py", "name": "g", "cc": 20, "sloc": 25,
                      "mass": 100.0, "line": 1},
                     {"path": "calm.py", "name": "h", "cc": 5, "sloc": 4,
                      "mass": 10.0, "line": 1}],
                    Counter({"hot.py": 9, "cool.py": 2}),
                    {"cool.py": {1, 2, 3}})),
    }
    failed = [name for name, ok in checks.items() if not ok]
    for name in checks:
        print(("ok  " if name not in failed else "FAIL") + " " + name)
    return 1 if failed else 0


# -- entry -------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "ratchet-baselines":
        ratchet_parser = argparse.ArgumentParser(
            prog="slopcheck.py ratchet-baselines")
        ratchet_parser.add_argument("--root", default=".")
        ratchet_parser.add_argument("--write", action="store_true")
        ratchet_args = ratchet_parser.parse_args(argv[1:])
        root = Path(ratchet_args.root).resolve()
        try:
            if ratchet_args.write:
                changes = write_ratchet_baselines(root)
                print(json.dumps(changes, separators=(",", ":")))
                print(f"advisory: tests/ near-clone lines {measure_test_near_clone_lines(root)} "
                      "(reported, not ratcheted)", file=sys.stderr)
            else:
                result, _ = generate_ratchet_baselines(root)
                print(canonical_json(result), end="")
        except (OSError, ValueError, json.JSONDecodeError,
                subprocess.CalledProcessError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("targets", nargs="*", default=["."],
                        help="files or directories relative to --root")
    parser.add_argument("--root", default=".", help="repository root")
    parser.add_argument("--baseline", metavar="REV",
                        help="also measure this git revision and print deltas")
    parser.add_argument("--rev", metavar="REV",
                        help="measure this git revision instead of the "
                             "worktree (for rev-vs-rev audits)")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--top", type=int, default=8,
                        help="worst functions to list (default 8)")
    parser.add_argument("--exclude", action="append", default=[],
                        help="substring to exclude from paths (repeatable)")
    parser.add_argument("--max-verbosity", type=float)
    parser.add_argument("--max-erosion", type=float)
    parser.add_argument("--hotspots", action="store_true",
                        help="rank high-CC functions by mass x file-churn "
                             "(the deslop work-queue)")
    parser.add_argument("--since", default="90d", metavar="REV|Nd",
                        help="churn window for --hotspots (default 90d)")
    parser.add_argument("--coverage-data", metavar="FILE",
                        help="coverage.py data file; qualifies hotspots and "
                             "enables --diff-base deadness")
    parser.add_argument("--diff-base", metavar="REV",
                        help="with --coverage-data: report deadness = "
                             "uncovered new lines / new lines vs REV")
    parser.add_argument("--max-deadness", type=float,
                        help="with deadness: exit 2 above this ratio")
    parser.add_argument("--fail-on-worsen", action="store_true",
                        help="with --baseline: exit 2 if either metric "
                             "worsens by more than 0.01")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    root = Path(args.root).resolve()
    targets = args.targets or ["."]
    if args.rev:
        current = analyze(load_revision(root, args.rev, targets, args.exclude))
        current_label = f"revision {args.rev}"
    else:
        current = analyze(load_worktree(root, targets, args.exclude))
        current_label = "current worktree"
    baseline = None
    if args.baseline:
        baseline = analyze(load_revision(
            root, args.baseline, targets, args.exclude))

    if args.as_json:
        payload = {"current": current}
        if baseline is not None:
            payload["baseline"] = baseline
        print(json.dumps(payload, indent=2))
    else:
        if baseline is not None:
            _print_summary(f"baseline {args.baseline}", baseline, args.top)
            print()
        _print_summary(current_label, current, args.top)

    status = 0
    if baseline is not None:
        if not args.as_json:
            print()
        deltas = _print_delta(current, baseline)
        if args.fail_on_worsen and any(v > 0.01 for v in deltas.values()):
            status = 2
    py = current["python"]
    if args.max_verbosity is not None and py["verbosity"] > args.max_verbosity:
        print(f"verbosity {py['verbosity']:.3f} exceeds "
              f"--max-verbosity {args.max_verbosity}")
        status = 2
    if args.max_erosion is not None and py["erosion"] > args.max_erosion:
        print(f"erosion {py['erosion']:.3f} exceeds "
              f"--max-erosion {args.max_erosion}")
        status = 2

    covered = (_load_coverage(Path(args.coverage_data))
               if args.coverage_data else None)
    if args.hotspots:
        rows = rank_hotspots(
            current["worst_functions"], file_churn(root, args.since), covered)
        print(f"\n== hotspots (mass x commits, since {args.since}) ==")
        for row in rows[:args.top]:
            print(f"  {row['hotspot']:>9.1f}  CC {row['cc']:>3}  "
                  f"x{row['commits']:<3} {row['path']}:{row['line']}  "
                  f"{row['name']}  [{row['coverage']}]")
        if not rows:
            print("  none: no high-CC function changed in the window")
    if args.diff_base:
        if covered is None:
            raise SystemExit("--diff-base requires --coverage-data")
        dead = deadness(root, covered, args.diff_base)
        print(f"\ndeadness vs {args.diff_base}: {dead['deadness']:.3f} "
              f"({dead['uncovered_new_lines']} of {dead['new_lines']} "
              "new lines uncovered)")
        if (args.max_deadness is not None
                and dead["deadness"] > args.max_deadness):
            print(f"deadness exceeds --max-deadness {args.max_deadness}")
            status = 2
    return status


if __name__ == "__main__":
    sys.exit(main())
