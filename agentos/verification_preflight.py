"""Static preflight for a mission's verification commands.

A verification command that cannot run, or that passes for the wrong reason,
is worse than no verification at all: it produces a green Evidence node while
proving nothing. This module turns the Oracle's prose rules about
verification_commands into a mechanical gate applied at approval time.

It is pure static analysis plus binary resolution — it never executes a
verification command. Binaries are resolved against the SAME PATH the
VerificationRunner will use (`SAFE_ENV`), not the ambient one, because the
ambient PATH of whatever process happens to call approve() is not the PATH the
command will actually see.
"""

from __future__ import annotations

from pathlib import Path
import ast
import contextvars
import posixpath
import re
import shlex
import shutil
import subprocess
from contextlib import contextmanager

from . import move_proof
from . import static_facts
from .mission import Scout
from .review_lenses import ReviewLensError, project_impact_dossier
from .repo_identity import resolve_repository_identity
from .runner.verify import SAFE_ENV

DELIVERED_RE = re.compile(
    r"\b(shipped|renders|implemented|proof\s+complete|delivered)\b", re.I)
INTENT_RE = re.compile(r"\b(planned|proposed|will)\b", re.I)
PATH_LINE_RE = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)+[\w.-]+):(\d+)(?![\w:])")
SYMBOL_RE = re.compile(
    r"(?:\b(?:symbol|code[- ]symbol)\s*(?::|=)\s*`?"
    r"|\bsymbol\s+`)([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)`?", re.I)
SOURCE_SUFFIXES = frozenset({
    ".py", ".js", ".ts", ".tsx", ".jsx", ".swift", ".go", ".rs",
    ".java", ".c", ".cc", ".cpp", ".h", ".hpp", ".rb", ".sh",
})

#: Trees exempt from the ungrounded-delivered-claim block: the corpus holds
#: freeform meta-knowledge (notes, plans, research, reviews, postmortems)
#: that the 2026-08 gate audit found was paying citation ceremony only
#: release-facing docs/ reference files need.
DOC_CLAIM_EXEMPT_PREFIXES = ("corpus/",)


def check_candidate_doc_claims(
    repository: str, base_commit: str, head_commit: str,
) -> list[dict]:
    """Check newly-added achieved-reality prose in docs Markdown at HEAD.

    All candidate bytes, citation targets, and symbol declarations are read
    from Git objects. Any inability to establish that observation fails closed.
    """
    try:
        diff = _git(repository, "diff", "--unified=0", "--no-ext-diff",
                    base_commit, head_commit, "--", "docs/**/*.md", "docs/*.md")
        added = _added_markdown_lines(diff)
        findings = []
        for path, line_numbers in added.items():
            if path.startswith(DOC_CLAIM_EXEMPT_PREFIXES):
                continue
            text = _git(repository, "show", f"{head_commit}:{path}")
            lines = text.splitlines()
            masked = _mask_markdown_code(lines)
            for line_no in sorted(line_numbers):
                if line_no < 1 or line_no > len(lines):
                    raise ValueError(f"diff line {path}:{line_no} is absent at head")
                prose = masked[line_no - 1]
                for match in DELIVERED_RE.finditer(prose):
                    paragraph = _paragraph(masked, line_no - 1)
                    # Intent exempts only statements where it precedes the
                    # achieved-reality phrase. "planned, and now shipped" is
                    # therefore still an achieved assertion.
                    before = paragraph[:paragraph.find(prose) + match.start()]
                    if (INTENT_RE.search(before)
                            and not re.search(r"\b(now|already|currently)\b", before, re.I)):
                        continue
                    problem = _validate_claim_citation(
                        repository, head_commit, paragraph)
                    if problem:
                        findings.append(_claim_finding(
                            path, line_no, match.group(0), problem))
        return findings
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return [_claim_finding(
            "docs/", 0, "candidate inspection",
            f"candidate-head inspection was ambiguous: {exc}",
            code="doc_claim_inspection_failed")]


def _git(repository: str, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repository, text=True, capture_output=True,
        env={**SAFE_ENV, "GIT_EXTERNAL_DIFF": ""},
    )
    if result.returncode:
        raise subprocess.CalledProcessError(
            result.returncode, result.args, result.stdout, result.stderr)
    return result.stdout


def _added_markdown_lines(diff: str) -> dict[str, set[int]]:
    current = None
    line_no = 0
    out: dict[str, set[int]] = {}
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if not match:
                raise ValueError("unparseable diff hunk")
            line_no = int(match.group(1))
        elif current and line.startswith("+") and not line.startswith("+++"):
            out.setdefault(current, set()).add(line_no)
            line_no += 1
        elif current and not line.startswith("-"):
            line_no += 1
    return out


def _mask_markdown_code(lines: list[str]) -> list[str]:
    masked, fenced = [], False
    for line in lines:
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
            masked.append("")
        elif fenced:
            masked.append("")
        else:
            # Keep the identifier bytes of an explicitly labelled symbol
            # citation while suppressing every other inline-code example.
            masked.append(re.sub(
                r"`([^`\n]*)`",
                lambda match: match.group(1)
                if re.search(r"(?:symbol|code[- ]symbol)\s*(?::|=)\s*$",
                             line[:match.start()], re.I) else "",
                line))
    return masked


def _paragraph(lines: list[str], index: int) -> str:
    start = index
    while start and lines[start - 1].strip():
        start -= 1
    end = index + 1
    while end < len(lines) and lines[end].strip():
        end += 1
    return "\n".join(lines[start:end])


def _validate_claim_citation(repository: str, head: str, paragraph: str) -> str | None:
    path_refs = PATH_LINE_RE.findall(paragraph)
    symbol_refs = SYMBOL_RE.findall(paragraph)
    if not path_refs and not symbol_refs:
        return "no repository path:line or explicit symbol citation"
    problems = []
    for path, raw_line in path_refs:
        try:
            target = _git(repository, "show", f"{head}:{path}").splitlines()
            if int(raw_line) < 1 or int(raw_line) > len(target):
                problems.append(f"citation {path}:{raw_line} is out of range")
            else:
                return None
        except subprocess.CalledProcessError:
            problems.append(f"citation path {path} does not exist at candidate head")
    for symbol in symbol_refs:
        if _symbol_declared(repository, head, symbol):
            return None
        problems.append(f"symbol {symbol} has no declaration at candidate head")
    return "; ".join(problems)


def _symbol_declared(repository: str, head: str, symbol: str) -> bool:
    names = _git(repository, "ls-tree", "-r", "--name-only", head).splitlines()
    leaf = symbol.rsplit(".", 1)[-1]
    declaration = re.compile(
        rf"^\s*(?:async\s+)?(?:def|class|function|const|let|var|struct|enum|"
        rf"protocol|interface|type|func)\s+{re.escape(leaf)}\b", re.M)
    for path in names:
        if posixpath.splitext(path)[1].lower() not in SOURCE_SUFFIXES:
            continue
        try:
            if declaration.search(_git(repository, "show", f"{head}:{path}")):
                return True
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"could not inspect symbol source {path}") from exc
    return False


#: The one claim finding that blocks: the candidate could not be read.
DOC_CLAIM_INSPECTION_FAILED = "doc_claim_inspection_failed"


def _claim_finding(path: str, line: int, phrase: str, problem: str,
                   *, code: str = "ungrounded_delivered_claim") -> dict:
    location = f"{path}:{line}" if line else path
    return {
        "code": code, "path": path,
        "severity": "blocking" if code == DOC_CLAIM_INSPECTION_FAILED else "warning",
        "line": line, "phrase": phrase,
        "message": f"{location}: `{phrase}` claim blocked: {problem}",
    }

#: A mission's deliverable_class value for a pure code relocation, verified
#: by agentos.move_proof instead of ordinary diff-based judgment.
MOVE_ONLY_DELIVERABLE_CLASS = "move-only"

#: Violation kinds move_proof can report from the base tree alone, before any
#: candidate exists — the only ones meaningful at approval-time preflight,
#: when the declared new_module has not been written yet and a full verdict
#: would always fail (new_module_missing_in_candidate, etc.).
_MOVE_ONLY_BASE_TREE_VIOLATIONS = frozenset({
    "old_module_missing_in_base", "symbol_missing_in_base",
})


def check_move_only_lane(
    payload: dict, *, repo_root: str | None, candidate_root: str | None = None,
) -> list[dict]:
    """Verify a `deliverable_class: move-only` spec's declared move map.

    Without a candidate (approval-time preflight, ``candidate_root=None``),
    only the base-tree violations apply: the declared new_module does not
    exist yet, so the full move_proof verdict would always fail on a clean,
    not-yet-executed mission. With a candidate (ship-mirror time, after the
    mission ran), the full verdict applies — smuggled content, an undeclared
    file change, or a moved symbol that changed anything all block. A
    non-move spec is untouched: this returns immediately with no findings
    and no filesystem access.
    """
    if not isinstance(payload, dict):
        return []
    if payload.get("deliverable_class") != MOVE_ONLY_DELIVERABLE_CLASS:
        return []
    move_map = payload.get("move_map")
    if not isinstance(move_map, dict) or not move_map.get("moves"):
        return [_move_only_finding(
            "move_only_map_missing",
            "deliverable_class: move-only requires a move_map with at "
            "least one declared move; none was declared")]
    if not repo_root:
        return []
    base_only = candidate_root is None
    try:
        report = move_proof.verify_move(
            move_map, repo_root, candidate_root or repo_root)
    except ValueError as exc:
        return [_move_only_finding("move_only_map_invalid", str(exc))]
    violations = report["violations"]
    if base_only:
        violations = [
            v for v in violations if v["kind"] in _MOVE_ONLY_BASE_TREE_VIOLATIONS
        ]
    return [_move_only_violation_finding(v) for v in violations]


#: One message per structural problem `Scout.containment_problems` can
#: report, named so a Scout finding reads as a specific correction rather
#: than a bare problem code.
_SCOUT_CONTAINMENT_MESSAGES = {
    "invalid:writable_paths": (
        "Scout missions must declare an empty writable_paths list"),
    "invalid:network": "Scout missions must declare network: false",
    "invalid:containment_profile": (
        "Scout missions must declare containment_profile: "
        f'"{Scout.CONTAINMENT_PROFILE}"'),
}


def check_scout_containment(payload: dict, *, repo_root: str | None = None) -> list[dict]:
    """Verify a Scout mission's read-only containment profile.

    A non-Scout spec is untouched: this returns immediately with no
    findings and no filesystem access. A Scout spec must declare empty
    writable_paths, network: false, and the Scout containment profile —
    checked once in `agentos.mission.Scout.containment_problems` so
    approval-time payload validation, this preflight, and spec_gate's
    readiness check cannot drift from each other.
    """
    if not isinstance(payload, dict) or not Scout.is_scout(payload):
        return []
    return [
        {
            "code": f"scout_{problem.split(':', 1)[1]}",
            "severity": "blocking",
            "message": _SCOUT_CONTAINMENT_MESSAGES.get(problem, problem),
        }
        for problem in Scout.containment_problems(payload)
    ]


def count_novel_lines(move_map: dict, candidate_root) -> int:
    """Sum the novel import/``__all__`` lines move_proof's own budget counts,
    across a move map's declared new modules in `candidate_root`.

    Used to measure a move-only mission's checkpoint size independent of
    whether the move has fully landed: a new_module not yet written counts
    as zero, so mechanical relocation never trips a size threshold on its
    file count alone.
    """
    if not isinstance(move_map, dict):
        return 0
    root = Path(candidate_root)
    new_modules = sorted({
        move.get("new_module") for move in (move_map.get("moves") or [])
        if isinstance(move, dict) and isinstance(move.get("new_module"), str)
    })
    total = 0
    for dotted in new_modules:
        module_ast = move_proof._load_module(root, dotted)
        if module_ast is None:
            continue
        for index, stmt in enumerate(module_ast.body):
            if index == 0 and move_proof._is_docstring(stmt):
                continue
            if (isinstance(stmt, (ast.Import, ast.ImportFrom))
                    or move_proof._is_dunder_all(stmt)):
                total += move_proof._line_span(stmt)
    return total


def _move_only_finding(code: str, message: str) -> dict:
    return {"code": code, "severity": "blocking", "message": message}


def _move_only_violation_finding(violation: dict) -> dict:
    location = violation.get("module") or ""
    if violation.get("symbol"):
        location = (f"{location}:{violation['symbol']}" if location
                    else str(violation["symbol"]))
    detail = violation.get("detail") or ""
    message = f"move_proof.{violation['kind']}"
    if location:
        message += f" ({location})"
    if detail:
        message += f": {detail}"
    return {
        "code": f"move_proof.{violation['kind']}",
        "severity": "blocking",
        "message": message,
        "move_proof_violation": violation,
    }


#: Executable basenames that take a script string via `-c`.
SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash"})

#: Shell builtins and keywords: present by definition, never on PATH.
SHELL_BUILTINS = frozenset({
    ":", ".", "[", "[[", "alias", "bg", "break", "case", "cd", "command",
    "continue", "declare", "do", "done", "echo", "elif", "else", "esac",
    "eval", "exec", "exit", "export", "false", "fi", "for", "function",
    "getopts", "hash", "if", "in", "jobs", "kill", "let", "local", "printf",
    "pwd", "read", "readonly", "return", "select", "set", "shift", "source",
    "test", "then", "time", "times", "trap", "true", "type", "typeset",
    "ulimit", "umask", "unalias", "unset", "until", "wait", "while",
})

#: Keywords that merely PREFIX a command; the real head follows them.
PREFIX_KEYWORDS = frozenset({
    "if", "elif", "then", "else", "while", "until", "do", "{", "(", "time",
})

#: Segments headed by these are pure syntax, not commands: a loop or case
#: header, or a block terminator. They are skipped outright — neither resolved
#: nor counted toward vacuity, so `sh -c 'if true; then echo ok; fi'` reduces
#: to the heads `true` and `echo` and is still recognized as vacuous.
STRUCTURAL_HEADS = frozenset({
    "fi", "done", "esac", ";;", "}", ")", "for", "in", "case", "select",
})

#: Heads whose whole effect is "succeed and prove nothing".
VACUOUS_HEADS = frozenset({"echo", "true", ":"})

#: Tokens that separate one command from the next inside a script string.
SEGMENT_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n"})

BROWSER_EXECUTABLES = frozenset({
    "chrome", "chrome-canary", "chromedriver", "chromium",
    "chromium-browser", "google chrome", "google-chrome", "google-chrome-beta",
    "google-chrome-dev", "google-chrome-stable", "playwright",
    "playwright-core", "puppeteer", "puppeteer-core", "safari", "safaridriver",
})
PYTHON_RUNNERS = frozenset({"python", "python2", "python3", "pypy", "pypy3"})
JS_PACKAGE_RUNNERS = frozenset({"npx", "npm", "pnpm", "yarn", "bunx"})


def resolve_binary(name: str) -> str | None:
    """Resolve `name` exactly as VerificationRunner's environment would."""
    if not name:
        return None
    return shutil.which(name, path=SAFE_ENV["PATH"])


def preflight_verification(
    commands: list[list[str]], *, writable_paths: list[str] | None = None,
    repo_root: str | None = None, payload: dict | None = None,
) -> list[dict]:
    """Analyze verification argv lists; return findings, worst-first.

    Each finding carries a stable `code`, a `severity` of "blocking" or
    "warning", the offending command or writable-path location, and a
    human-readable `message` naming the specific problem.

    When `repo_root` is given, the mission's repository is also read for the
    two hazard classes that only make sense against real sources: test lanes
    the deploy gate cannot see (the #278/#279 failure class) and
    verification commands naming modules that cannot run inside contained
    verification (supervisor- or nested-gate-spawning, or
    candidate-mutating).

    When `payload` is given, a `deliverable_class: move-only` spec's move
    map is verified by the move-proof checker (see `check_move_only_lane`);
    a `deliverable_class: scout` spec's read-only containment profile is
    verified by `check_scout_containment`; any other spec is untouched.
    """
    findings: list[dict] = _check_writable_paths(writable_paths or [])
    if payload is not None:
        from .oracle.verification_dry_run import infrastructure_failure
        observed = payload.get('planning_verification_dry_run') or {}
        if infrastructure_failure(observed):
            findings.append({'code': 'verification.runtime_unavailable', 'severity': 'blocking',
                'message': 'The recorded base check could not run in containment. Qualify the verification runtime and replan; do not treat it as passing proof.'})
        from .live_proof import preflight as live_preflight
        findings.extend(live_preflight(payload))
        from .criterion_proof import authored_findings
        findings.extend(authored_findings(payload))
        from .planning_consistency import preflight as planning_preflight
        findings.extend(planning_preflight(payload, repo_root))
        from .criterion_browser import preflight as browser_preflight
        findings.extend(browser_preflight(payload))
        findings.extend(check_move_only_lane(payload, repo_root=repo_root))
        findings.extend(check_scout_containment(payload, repo_root=repo_root))
        findings.extend(check_impact_dossier(payload))
        if repo_root:
            findings.extend(_check_agent_api_doc_scope(
                payload, writable_paths or [], repo_root))
            findings.extend(_check_gate_only_criterion_proof(
                payload, commands or [], repo_root))
    if repo_root:
        findings.extend(_check_lane_gaps(writable_paths or [], repo_root))
        findings.extend(
            _check_proof_digest_hazards(writable_paths or [], repo_root))
        findings.extend(_check_proof_source_digest(
            writable_paths or [], commands or [], repo_root))
        findings.extend(_check_drift_gate_pins(writable_paths or [], repo_root))
        findings.extend(
            _check_generated_copy_scope(writable_paths or [], repo_root))
        findings.extend(
            _check_feature_claim_scope(writable_paths or [], repo_root))
        findings.extend(_check_web_markup_pins(writable_paths or [], repo_root))
        findings.extend(_check_slopcheck_toll(writable_paths or [], repo_root))
        findings.extend(_check_gate_only_module_proof(
            writable_paths or [], commands or [], repo_root, payload))
        findings.extend(_check_deploy_context_proof_scope(
            writable_paths or [], repo_root))
        findings.extend(_check_gate_lane_characterization_coverage(
            writable_paths or [], commands or [], repo_root))
    for index, command in enumerate(commands or []):
        findings.extend(_check_command(
            index, list(command or []), repo_root=repo_root))
    if repo_root:
        findings.extend(_check_containment_hazards(commands or [], repo_root))
        findings.extend(_check_missing_test_modules(
            commands or [], writable_paths or [], repo_root))
        from .verification_readiness import command_findings, install_findings
        install_kwargs = {'network': payload.get('network')} if isinstance(payload, dict) else {}
        findings.extend(install_findings(commands or [], repo_root, **install_kwargs))
        findings.extend(command_findings(commands or [], repo_root, skip={
            f.get('command_index') for f in findings if f['severity'] == 'blocking'}))
    blocking = [f for f in findings if f["severity"] == "blocking"]
    warnings = [f for f in findings if f["severity"] != "blocking"]
    return blocking + warnings


def check_impact_dossier(payload: dict) -> list[dict]:
    """Keep incomplete or stale impact visible as its own pre-approval fact."""
    if not isinstance(payload, dict) or "impact_dossier" not in payload:
        return []
    repository = dict(payload.get("repository") or {})
    for source, target in (
        ("impact_source_digest", "source_digest"),
        ("source_digest", "source_digest"),
        ("tree_digest", "tree_digest"),
        ("changed_manifest_digest", "manifest_digest"),
        ("manifest_digest", "manifest_digest"),
    ):
        if payload.get(source) is not None:
            repository[target] = payload[source]
    try:
        projection = project_impact_dossier(
            payload["impact_dossier"], repository=repository)
    except ReviewLensError as exc:
        return [{
            "code": "impact_dossier_unsupported",
            "severity": "blocking",
            "message": f"impact dossier cannot support approval: {exc}",
        }]

    findings = []
    freshness = projection["freshness"]
    if freshness["status"] != "current":
        findings.append({
            "code": "impact_dossier_stale",
            "severity": "blocking",
            "dossier_identity": projection["dossier_identity"],
            "dossier_digest": projection["dossier_digest"],
            "freshness": freshness,
            "message": "impact dossier is stale for this proposal: "
                       + ", ".join(freshness["problems"]),
        })
    limits = projection["support_limits"]
    if any(item.get("truncated") for item in limits):
        findings.append({
            "code": "impact_dossier_truncated", "severity": "warning",
            "dossier_identity": projection["dossier_identity"],
            "support_limits": limits,
            "message": "impact dossier traversal was truncated; omitted impact remains unknown",
        })
    unknown = projection["groups"]["unknown_regions"]
    unsupported = [
        item for item in unknown["items"]
        if not (isinstance(item, dict) and item.get("kind") == "truncated")
    ]
    if unsupported:
        kinds = sorted({
            str(item.get("kind") or "unknown") if isinstance(item, dict)
            else "unknown" for item in unsupported
        })
        findings.append({
            "code": ("impact_dossier_unknown" if kinds == ["unknown"]
                     else "impact_dossier_unsupported"),
            "severity": "warning",
            "dossier_identity": projection["dossier_identity"],
            "unknown_regions": unknown,
            "message": "impact dossier has unknown or unsupported regions: "
                       + ", ".join(kinds),
        })
    return findings


def blocking_findings(findings: list[dict]) -> list[dict]:
    return [f for f in findings if f.get("severity") == "blocking"]


def format_findings(findings: list[dict]) -> str:
    return "; ".join(str(f.get("message", f.get("code"))) for f in findings)


# -- internals -------------------------------------------------------------
def _check_writable_paths(paths: list[str]) -> list[dict]:
    findings = []
    for index, path in enumerate(paths):
        text = str(path)
        # Mission paths use repository-relative POSIX spelling. normpath
        # recognizes harmless equivalent spellings such as tests/ and
        # ./tests without mistaking a nested test directory for the root.
        if posixpath.normpath(text) == "tests":
            findings.append({
                "code": "broad_tests_path",
                "severity": "blocking",
                "path_index": index,
                "writable_path": path,
                "message": (
                    f"writable path `{path}` leases the repository's entire "
                    "tests directory; list each required test file "
                    "individually (for example, tests/test_<feature>.py)"
                ),
            })
            continue
        reason = _glob_reason(text)
        if reason is None:
            continue
        findings.append({
            "code": "glob_writable_path",
            "severity": "blocking",
            "path_index": index,
            "writable_path": path,
            "message": (
                f"writable path `{path}` {reason}, which overseer.path_allowed "
                "can never match: a writable_paths entry must be an exact "
                "file path or a bare directory prefix, never a glob"
            ),
        })
    return findings


def _glob_reason(path: str) -> str | None:
    """Name why `path` can never satisfy the exact-or-prefix contract.

    Trailing `/` is a normal directory-prefix spelling throughout this
    codebase's specs (e.g. `apps/ios/`, `docs/design/ios-proof/`) and
    overseer.path_allowed strips it before matching, so it is not a hazard
    on its own — only the glob metacharacters are, since path_allowed does
    plain string comparison and never expands them.
    """
    if "*" in path:
        return "contains `*`"
    if "?" in path:
        return "contains `?`"
    return None


#: Sole lane registry the deploy gate derives its shards from (#683).
GATE_MANIFEST = static_facts.GATE_MANIFEST

#: The banned module's dotted path. A test module spawns the REAL detached
#: supervisor — which cannot run inside the Seatbelt process tree — only by
#: really importing this module, never by merely mentioning its dotted path
#: in a comment, docstring, or string literal.
SUPERVISOR_MODULE = "agentos.runner.process"

#: Substring markers used ONLY as the fail-closed fallback when a test
#: source cannot be parsed by ast (conservative: a mention anywhere still
#: flags, same as before this module's source-scanning became ast-based).
SUPERVISOR_MARKERS = ("agentos.runner.process", "agentos.runner import process")

#: Call sites that reach a NESTED canonical-verification subprocess through
#: the worktrees/service redelivery seams: WorktreeManager.mechanical_redelivery
#: runs subprocess.run(canonical_argv, ...) (agentos/runner/worktrees.py) and
#: MissionService._reconcile_conflicting's compatibility fallback runs
#: subprocess.run(canonical_argv, ...) (agentos/service.py). A test module
#: calling either spawns the real deploy gate one Seatbelt level too deep —
#: the same nested-Seatbelt crash class as the supervisor markers. Keyed on
#: the CALL, never the import: modules that merely import
#: agentos.runner.worktrees without reaching these call sites stay clean.
NESTED_GATE_MARKERS = (
    ".mechanical_redelivery(",
    "._reconcile_conflicting(",
)

#: The attribute names themselves, matched as real attribute-reference
#: nodes (access or call) rather than as a substring of the source text.
NESTED_GATE_ATTRS = frozenset({"mechanical_redelivery", "_reconcile_conflicting"})

#: Test modules that run an operator brain or service against the candidate
#: repository, violating verification's immutable-candidate check even when
#: every test passes. test_gate spawns the full sharded gate over the candidate
#: worktree: mission 01KZMX8KHE3MB7B5DGSMBD3V41 (2026-08-10) ran its 5 tests OK
#: and the semantic immutability check still refused the result with exit 126.
CANDIDATE_MUTATING_MODULES = frozenset({"test_gate", "test_server"})

#: test_apns enumerates the live state root, which Seatbelt denies.
#: test_test_impact calls build_repository_index without a state_root override,
#: so it writes its cache under the ambient AGENTOS_STATE_ROOT. Pointing that
#: variable into the candidate caused a writable-path failure in mission
#: 01M24E97EQRDJQEBWPGRRWY1QP. Adapter scratch-root tests do not exercise this
#: module's full contained lane; they cannot establish its eligibility.
#: Both modules run at the uncontained deploy gate.
#: test_brain_server binds a loopback ThreadingHTTPServer in setUpClass; the contained verification sandbox denies socket bind (PermissionError: Operation not permitted) so both classes error before any test runs (mission 01M25XY54Z4WB5F0CYS8XZB3AM, 2026-09-10). It runs green at the uncontained deploy gate.
#: test_planning_interview_host is predeclared before its file exists, so a
#: writable proposal for that host-only module defers to the uncontained
#: deploy gate. The original test_planning_interview module stays out.
#: test_remote_canary builds its controller fixture in a temporary directory
#: under the owner's home and runs the real /usr/bin/sandbox-exec; inside the
#: contained verification Seatbelt both are denied, so the module failed
#: mission 01M4F5YVNS577EYAMZRX14TW8F while passing uncontained (2026-10-08).
#: test_recovery drives real supervisors through test_service_loop's StubEngine
#: fixtures; on the check cell it slept 44 min waiting for one and was never
#: killed (mission 01M654W8EEQJMYFFBKCYHRZT66, 2026-10-30). It passes
#: uncontained in about 30 s.
#: test_brain_browser_native and test_browser_sessions_native drive a real
#: headless Chromium through Playwright; the Linux check cell has neither, so a
#: contained run failed mission 01M81NDTEM with "No module named 'playwright'"
#: (2026-11-22). The merge gate runs them on the Mac.
#: test_release_gate drives the real gate runner on fixture repositories; on
#: the check cell it failed 8 tests and errored 2 (fixture modules not
#: importable, no Fly token, runner exit 2) for a candidate whose local run
#: matched main's exactly (mission 01M654WQJY64XY8F1G8FMBK6RC, 2026-10-30).
NON_HERMETIC_MODULES = frozenset({"test_apns", "test_brain_server", "test_test_impact", "test_workflow_profiles",
                                  "test_planning_interview_host", "test_remote_canary", "test_recovery",
                                  "test_release_gate", "test_brain_browser_native",
                                  "test_browser_sessions_native"})


def _check_lane_gaps(paths: list[str], repo_root: str) -> list[dict]:
    """Writable test modules the deploy gate cannot see (#278/#279 class).

    Twice a mission added tests/test_*.py without registering the module in
    the gate lane registry; the first thing that noticed was the deploy
    gate, after merge. Since #683 the sole registry is
    tests/gate_manifest.json: a writable tests/test_*.py path whose module
    is neither already registered nor accompanied by a writable
    tests/gate_manifest.json is refused here, at approval. Only meaningful
    where the registry lives, so a repository without it is not linted.

    A writable tests/gate_manifest.json waives the unregistered-module
    check (registration is presumed to happen in the mission), but it does
    not waive _check_lane_count_divergence: a mission must not be able to
    make an already-divergent manifest writable and carry that mismatch
    through review.
    """
    normalized = [str(path) for path in paths]
    if any(static_facts.covers(path, GATE_MANIFEST) for path in normalized):
        return _check_lane_count_divergence(repo_root)
    registered = static_facts.gate_registered_modules(repo_root)
    if registered is None:
        return []
    findings = []
    for index, path in enumerate(normalized):
        name = posixpath.basename(path)
        if (path.startswith("tests/test_") and path.endswith(".py")
                and name[:-3] not in registered):
            findings.append({
                "code": "unregistered_test_lane",
                "severity": "blocking",
                "path_index": index,
                "writable_path": path,
                "message": (
                    f"writable path `{path}` adds a test module the deploy "
                    f"gate cannot see: `{name[:-3]}` is not registered in "
                    f"{GATE_MANIFEST} canonical_lanes; append it exactly "
                    "once to an existing canonical_lanes lane (which "
                    f"requires making {GATE_MANIFEST} writable) or drop the "
                    "module"
                ),
            })
    return findings


def _check_lane_count_divergence(repo_root: str) -> list[dict]:
    """Block an already-divergent writable manifest.

    tools/test_gate.py's fixed SHARD_COUNT partitions exactly
    len(canonical_lanes) lanes (partition_modules raises otherwise, at gate
    runtime, after merge). A mission that makes tests/gate_manifest.json
    writable while the committed canonical_lanes count already differs
    from SHARD_COUNT would carry that mismatch through review with nothing
    catching it until the deploy gate; refused here instead, at approval.
    Not applicable when either fact is unavailable (foreign repository, or
    a manifest/registry not yet present).
    """
    lane_count = static_facts.gate_manifest_lane_count(repo_root)
    shard_count = static_facts.gate_shard_count(repo_root)
    if lane_count is None or shard_count is None or lane_count == shard_count:
        return []
    return [{
        "code": "gate_lane_count_mismatch",
        "severity": "blocking",
        "writable_path": GATE_MANIFEST,
        "message": (
            f"{GATE_MANIFEST} canonical_lanes has {lane_count} top-level "
            f"lane(s) but {static_facts.GATE_REGISTRY} SHARD_COUNT is "
            f"{shard_count}; the gate partitions exactly SHARD_COUNT lanes, "
            "so the committed manifest must already match before it is "
            "made writable -- reconcile the two counts in this mission"
        ),
    }]


def _bound_host_modules(payload: dict | None) -> frozenset[str]:
    """Whole modules covered by required, bound, runnable host commands."""
    from . import proof_stages
    from .mission_contract import mission_contract
    payload = payload or {}
    criteria = mission_contract(payload).success_criteria
    limits = proof_stages.landing_capabilities()
    modules = set()
    for row in proof_stages.requirements(payload):
        if (row.get("criterion") not in criteria
                or (row["stage"], row["environment"]) != ("pre_landing", "host")
                or row.get("required_proof_type", row.get("proof_type")) != "command"
                or row.get("required", not row.get("advisory", False)) is not True):
            continue
        names = proof_stages.host_checks(row.get("command"))
        if names and all(proof_stages.host_route(name, limits) is not None for name in names):
            modules.update(name for name in names if name.startswith("test_"))
    return frozenset(modules)


def _gate_only_proof_gaps(
    paths, commands, repo_root: str, payload: dict | None = None,
) -> dict[str, str]:
    """Writable gate-only module -> covering path without bound host proof.

    A contained command cannot satisfy a gate-only module's host proof.
    """
    gate_only = static_facts.gate_only_modules(repo_root)
    if gate_only is None:
        return {}
    overlaps = {
        module: next((str(path) for path in paths
                      if _covers(str(path), f"tests/{module}.py")), None)
        for module in gate_only
    }
    overlaps = {module: path for module, path in overlaps.items() if path}
    if not overlaps:
        return {}
    host_modules = _bound_host_modules(payload)
    return {
        module: overlaps[module] for module in sorted(overlaps)
        if module not in host_modules
    }


def _check_gate_only_module_proof(
    paths: list[str], commands: list[list[str]], repo_root: str, payload: dict | None = None,
) -> list[dict]:
    """Warn when writable gate-only modules are absent from declared proof."""
    uncovered = _gate_only_proof_gaps(paths, commands, repo_root, payload)
    if not uncovered:
        return []
    named = ", ".join(f"`{module}`" for module in uncovered)
    return [{
        "code": "gate_only_module_proof_gap",
        "severity": "warning",
        "writable_path": next(iter(uncovered.values())),
        "message": (
            f"writable paths cover gate-only test module(s) {named} without "
            "required whole-module pre_landing/host proof; bind a runnable "
            "host command to a success criterion"
        ),
    }]


#: A test a command selects or a criterion names: tests/test_x.py,
#: tests.test_x, and its class or method selections (`.` or pytest `::`).
_QUALIFIED_TEST = (r"tests[./](test_[A-Za-z0-9_]+)(?:\.py)?"
                   r"((?:(?:\.|::)[A-Za-z_][A-Za-z0-9_]*)*)")
_SELECTED_TEST = re.compile(_QUALIFIED_TEST)
#: The same forms in prose, plus a bare test_x module token.
_CRITERION_TEST = re.compile(
    rf"(?<![\w./-])(?:{_QUALIFIED_TEST}|(test_[A-Za-z0-9_]+)(?:\.py)?)(?![\w/-])")


def _selected_tests(command) -> list[tuple[str, str]]:
    """(module, class or method selector) for each test a runner selects;
    a unittest discover selects every module, written ("*", "")."""
    from .spec_gate import _runner_selection
    selection = _runner_selection([str(token).replace("\\", "/") for token in command])
    if selection is None:
        return []
    runner, args = selection
    selected = [(match.group(1), _selector(match.group(2)))
                for match in map(_SELECTED_TEST.fullmatch, args) if match]
    return selected + [("*", "")] * (runner == "unittest" and "discover" in args)


def _selector(text: str | None) -> str:
    return (text or "").replace("::", ".").lstrip(".")


def _selector_covers(run: str, named: str) -> bool:
    """A run selection covers a named test when either encloses the other."""
    return (not named or run == named or named.startswith(run + ".")
            or run.startswith(named + "."))


def _check_gate_only_criterion_proof(
    payload: dict, commands: list[list[str]], repo_root: str,
) -> list[dict]:
    """Block a behavioral criterion whose only named tests are gate-only.

    Candidate review never observes a module that contained verification
    cannot run, so a criterion proved only by such a module reaches review
    unverified (Builds 01M6Y0JXMT and 01M6XRFH82). A gate-only test counts as
    proved when a verification command runs it in containment, when
    criteria_coverage maps the criterion to a command that runs a contained
    test, or when a required pre_landing host proof bound to the criterion
    runs its module. A criterion that also names a test a verification
    command runs in containment is proved there.
    """
    from . import proof_stages, spec_gate
    from .mission_contract import mission_contract
    hazardous = hazardous_test_modules(repo_root)
    gate_only = hazardous | spec_gate.mac_only_modules()
    mission = mission_contract(payload)
    tests_dir = Path(repo_root) / "tests"

    def contained(module: str, selector: str) -> bool:
        return module not in hazardous and (module not in gate_only or bool(selector))

    def normalized(text: object) -> str:
        return " ".join(str(text).split())

    covering = {normalized(criterion)
                for command, row in zip(commands, mission.criteria_coverage)
                if any(contained(module, selector) for module, selector in _selected_tests(command))
                for criterion in row}
    host_rows = [row for row in proof_stages.authored_rows(payload)
                 if proof_stages.placement(row)[0] == "pre_landing"
                 and row.get("environment") in (None, "host")
                 and row.get("required", True) is not False
                 and isinstance(row.get("command"), (list, tuple))]
    findings = []
    for index, criterion in enumerate(mission.success_criteria):
        if criterion.startswith(spec_gate.HOST_PROOF_CLAUSE):
            continue
        # A bare token is a module only when it names a gate-only or existing
        # test module; otherwise it is usually a test method's name.
        references = [
            (match.group(1), _selector(match.group(2))) if match.group(1)
            else (match.group(3), "")
            for match in _CRITERION_TEST.finditer(criterion)
            if match.group(1) or match.group(3) in gate_only
            or (tests_dir / f"{match.group(3)}.py").is_file()]
        gated = [(module, selector) for module, selector in references if module in gate_only]
        if not gated or normalized(criterion) in covering:
            continue
        if any(spec_gate._command_exercises(tuple(command), f"tests.{module}")
               for module, selector in references if module not in gate_only
               for command in commands):
            continue
        bound = [tuple(row["command"]) for row in host_rows
                 if normalized(row.get("criterion") or "") == normalized(criterion)]
        unproved = sorted({
            module for module, selector in gated
            if not any(spec_gate._command_exercises(command, f"tests.{module}") for command in bound)
            and not (module not in hazardous and any(
                ran == module and run and _selector_covers(run, selector)
                for command in commands for ran, run in _selected_tests(command)))})
        if not unproved:
            continue
        named = ", ".join(f"`{module}`" for module in unproved)
        host = " ".join(["python3", "-m", "unittest", *(f"tests.{module}" for module in unproved)])
        findings.append({
            "code": "gate_only_module_proof_gap",
            "severity": "blocking",
            "criterion_index": index,
            "criterion": criterion,
            "modules": unproved,
            "message": (
                f"success criterion `{criterion}` is proved only by gate-only test "
                f"module(s) {named}, which contained verification cannot run and no "
                "required pre_landing host proof bound to this criterion runs; put the "
                "criterion's test in a module contained verification runs and name that "
                "module in verification_commands, or bind the criterion to a required "
                f"pre_landing host proof that runs the module (`{host}`)"
            ),
        })
    return findings


def _check_deploy_context_proof_scope(paths: list[str], repo_root: str) -> list[dict]:
    """Warn when a writable agentos/ module is imported by an unwritable proof.

    tools/*_proof.py and tools/*_checks.py run only at the deploy-context
    gate, outside the mission sandbox. A spec that can edit an agentos/
    module but not the proof whose own source directly imports it learns
    about a contradicted proof assertion only at the pre-landing gate;
    naming the coupling at submission lets the author add the proof to
    writable_paths instead. Advisory only — a direct import does not prove
    the change contradicts what the proof asserts. Selection is a direct
    import scan of the proof's own source: no transitive closure, no
    SAFETY_CHECKS/SUPPORT_CHECKS mapping. A repository that cannot be
    inspected (or any selection failure) yields no warning: this check must
    never block a submission.
    """
    try:
        normalized = [str(path) for path in paths]
        modules = sorted({
            path for path in normalized
            if path.startswith("agentos/") and path.endswith(".py")
        })
        if not modules:
            return []
        proofs = sorted({
            file for pattern in ("*_proof.py", "*_checks.py")
            for file in (Path(repo_root) / "tools").glob(pattern)
        })
        findings: list[dict] = []
        for proof in proofs:
            proof_path = f"tools/{proof.name}"
            if any(_covers(path, proof_path) for path in normalized):
                continue
            try:
                tree = ast.parse(proof.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            nodes = list(ast.walk(tree))
            for module_path in modules:
                dotted = module_path[:-3].replace("/", ".")
                if not any(_imports_banned_module(node, dotted)
                           for node in nodes):
                    continue
                findings.append({
                    "code": "deploy_context_proof_out_of_scope",
                    "severity": "warning",
                    "writable_path": module_path,
                    "message": (
                        f"writable path `{module_path}` is directly imported "
                        f"by deploy-context proof `{proof_path}`, which runs "
                        "only at the deploy-context gate and is not writable; "
                        "if this change alters behavior the proof asserts, "
                        f"add `{proof_path}` to writable_paths so the proof "
                        "can be updated in the same mission"
                    ),
                })
        return findings
    except Exception:
        # Advisory only: an uninspectable repository or a failed selection
        # must never block submission.
        return []


#: Simulator-proof manifest whose global source_digest pins every listed
#: source file byte-for-byte (tools/verify_ios_proof.py).
PROOF_MANIFEST = static_facts.PROOF_MANIFEST

#: Suites that pin surfaces with literal assertions, mapped to the path
#: prefixes those pins cover. A mission editing a pinned surface without the
#: pinning module writable cannot update pins its change may contradict —
#: the class behind three of the five deploy-gate reds on 2026-08-02.
#: Self-drift of this map is pinned by DriftGateMapConsistencyTest.
DRIFT_GATES = {
    "test_panel_parity": ("agentos/web/app.js",),
    "test_ios_theme": ("apps/ios/", "docs/design/DESIGN_SYSTEM.md",
                       "agentos/web/style.css"),
    "test_docs_consistency": ("agentos/server.py", "agentos/mcp.py", "docs/"),
    "test_posture_consistency": ("AGENTS.md", ".claude/skills/",
                                 "agentos/server.py", "agentos/deploy.py",
                                 "agentos/policy.py"),
    "test_monitor_registry": ("tools/infra_watchdog.py",
                              "agentos/monitor_registry.py"),
}

#: Committed files generated from a source file, mapped to the generated copy
#: and the command that regenerates it. Editing the source without the copy
#: writable leaves the copy stale and reds its freshness check after merge
#: (2026-11-01). Self-drift is pinned by DriftGateMapConsistencyTest.
GENERATED_COPIES = {
    "agentos/invariants.py": (
        "docs/INVARIANTS.md", "python3 -m agentos.invariants --write-doc"),
    "agentos/feature_registry.py": (
        "docs/FEATURES.md", "python3 -m agentos.feature_registry --write-doc"),
}

#: Every module in the architecture map must be claimed by a feature, or
#: tests/test_feature_registry.py fails at the merge gate (2026-11-07: Build
#: 01M6VPN5ZP added agentos/handoff_summary.py without a claim).
FEATURE_REGISTRY = "agentos/feature_registry.py"


def _covers(writable: str, path: str) -> bool:
    """True when the writable path grants the mission write access to path."""
    return static_facts.covers(writable, path)


def _check_proof_digest_hazards(paths: list[str], repo_root: str) -> list[dict]:
    """Writable sources pinned by the simulator-proof digest (#326 class).

    The proof manifest's source_digest hashes every listed source file, so a
    mission that edits one — even a one-line server-side change invisible to
    the native app — reds NativeProofFreshnessTest after merge unless the
    same mission advances the digest. Deterministically predictable from the
    writable set, so it is refused here, at approval. Waived when the
    manifest itself is writable; not linted where no manifest exists.
    """
    normalized = [str(path) for path in paths]
    if any(_covers(path, PROOF_MANIFEST) for path in normalized):
        return []
    try:
        facts = static_facts.proof_manifest_facts(repo_root)
    except (OSError, ValueError):
        # Absent: foreign repository. Unparseable: NativeProofFreshnessTest
        # already reports a corrupt manifest with better context.
        return []
    sources = facts["source_files"]
    # Per-capture provenance binds some sources byte-for-byte to the exact
    # commit their pixels came from: git diff <commit> -- <source> must stay
    # empty, so for THESE files only recapture helps — advancing the global
    # digest cannot (proven by the first pinned-by mission, 2026-08-03).
    provenance_bound = facts["provenance_bound"]
    findings = []
    for index, path in enumerate(normalized):
        pinned = sorted(s for s in sources if _covers(path, s))
        if not pinned:
            continue
        bound = sorted(s for s in pinned if s in provenance_bound)
        shown = ", ".join(pinned[:3]) + (" …" if len(pinned) > 3 else "")
        if bound:
            remedy = (
                f"({', '.join(bound[:3])}) carry per-capture provenance — "
                "any edit, even a comment, requires regenerating the bound "
                "simulator captures; advancing the digest cannot bless them. "
                "The operator recaptures them on a qualified Mac before landing "
                "(a pre_landing/host obligation running tests.test_ios_theme), "
                "or drop those paths"
            )
        else:
            remedy = (
                f"make {PROOF_MANIFEST} writable and advance the digest in "
                "the same mission (`python3 tools/verify_ios_proof.py "
                "--advance-source-digest` after re-proving any iOS-visible "
                "change) and add `" + PROOF_SOURCE_DIGEST_CHECK + "` to the "
                "verification commands, or drop the pinned paths"
            )
        findings.append({
            "code": "proof_digest_invalidation",
            "severity": "blocking",
            "path_index": index,
            "writable_path": path,
            "message": (
                f"writable path `{path}` covers simulator-proof pinned "
                f"sources ({shown}); editing one invalidates the "
                f"{PROOF_MANIFEST} source_digest and reds "
                f"NativeProofFreshnessTest after merge (burned: #326). "
                + remedy
            ),
        })
    return findings


#: Contained, read-only proof that the manifest's source_digest still hashes
#: its listed sources (tools/verify_ios_proof.py check_source_digest).
PROOF_SOURCE_DIGEST_CHECK = (
    "python3 tools/verify_ios_proof.py --check-source-digest")


def _check_proof_source_digest(
        paths: list[str], commands: list[list[str]], repo_root: str,
) -> list[dict]:
    """Writable proof manifest without a contained source_digest check.

    A writable manifest waives proof_digest_invalidation on the promise that
    the mission advances the digest, but nothing before review proved the
    digest it leaves behind matches the sources: a stale one reds
    NativeProofFreshnessTest only after merge. Demand the read-only check
    among the verification commands so the reviewer sees it run.
    """
    normalized = [str(path) for path in paths]
    covering = next((path for path in normalized
                     if _covers(path, PROOF_MANIFEST)), None)
    if covering is None or not (Path(repo_root) / PROOF_MANIFEST).is_file():
        return []
    for command in commands:
        argv = [str(token) for token in command or []]
        if "tools/verify_ios_proof.py" in argv and "--check-source-digest" in argv:
            return []
    return [{
        "code": "proof_source_digest_unchecked",
        "severity": "blocking",
        "path_index": normalized.index(covering),
        "writable_path": covering,
        "message": (
            f"writable path `{covering}` covers {PROOF_MANIFEST}, but no "
            "verification command proves its source_digest still matches "
            "the listed sources; a stale digest reds NativeProofFreshnessTest "
            f"after merge. Add `{PROOF_SOURCE_DIGEST_CHECK}` to the "
            "verification commands"
        ),
    }]


#: Candidate impact selection uses this marker to require prompt pin proof.
#: Running that proof does not grant permission to edit its fixture.
PROMPT_REGISTRAR_MARKER = "register_prompt" + "("


def _check_drift_gate_pins(paths: list[str], repo_root: str) -> list[dict]:
    """Warn when a spec edits a surface a literal drift gate pins.

    Three deploy-gate reds in one landing (2026-08-02) were slices changing
    a pinned construct — placePanels, LabeledContent provenance rows, a
    fixed lineLimit — without the pinning suite writable, so the mission
    could not have updated the pins even had it known. The pins are
    construct-specific literals, so overlap is advisory, never blocking.
    """
    normalized = [str(path) for path in paths]
    findings = []
    for module, prefixes in sorted(DRIFT_GATES.items()):
        gate_path = f"tests/{module}.py"
        if any(_covers(path, gate_path) for path in normalized):
            continue
        if not (Path(repo_root) / gate_path).is_file():
            continue
        overlap = sorted({
            path for path in normalized for prefix in prefixes
            if _covers(path, prefix) or _covers(prefix, path)
        })
        if not overlap:
            continue
        shown = ", ".join(f"`{path}`" for path in overlap[:3])
        findings.append({
            "code": "pinned_surface_overlap",
            "severity": "warning",
            "writable_path": overlap[0],
            "message": (
                f"writable paths {shown} touch surfaces pinned by literal "
                f"assertions in {gate_path}, which is not writable; a change "
                "contradicting a pin reds the deploy gate after merge "
                "(2026-08-02: three reds in one landing). Consider adding "
                f"{gate_path} to writable_paths"
            ),
        })
    return findings


def _check_feature_claim_scope(paths: list[str], repo_root: str) -> list[dict]:
    """Refuse a spec that names a new agentos module but cannot claim its feature.

    A new module is a writable ``agentos/**.py`` file that does not exist yet.
    Editing existing modules or existing architecture-map rows needs no claim,
    and a directory prefix names no new file, so both stay quiet. Quiet where
    the registry is absent (foreign repository).
    """
    root = Path(repo_root)
    if not (root / FEATURE_REGISTRY).is_file():
        return []
    normalized = [str(path) for path in paths]
    if any(_covers(path, FEATURE_REGISTRY) for path in normalized):
        return []
    new = sorted(path for path in normalized
                 if path.startswith("agentos/") and path.endswith(".py") and not (root / path).exists())
    if not new:
        return []
    shown = ", ".join(f"`{path}`" for path in new[:3])
    return [{
        "code": "feature_claim_out_of_scope",
        "severity": "blocking",
        "writable_path": new[0],
        "message": (
            f"writable paths name new module(s) {shown}, but {FEATURE_REGISTRY} is not "
            "writable; every module in agentos/architecture_modules.json must be claimed by "
            "a feature, or test_feature_registry fails at the merge gate (2026-11-07). Add "
            f"{FEATURE_REGISTRY} and docs/FEATURES.md to writable_paths, name the module in "
            "its feature's modules, and run `python3 -m agentos.feature_registry --write-doc`"
        ),
    }]


#: tests/test_docs_consistency.py requires docs/AGENT_API.md to describe
#: exactly the /api/agent/v1 routes agentos/server.py dispatches.
AGENT_API_SERVER = "agentos/server.py"
AGENT_API_DOC = "docs/AGENT_API.md"
AGENT_API_PATH = re.compile(r"/api/agent/v1/[^\s`'\"(),;]+")


def _check_agent_api_doc_scope(
    payload: dict, paths: list[str], repo_root: str,
) -> list[dict]:
    """Refuse a spec that can add an agent API route but not document it.

    A spec naming an ``/api/agent/v1/`` path in its goal, outcome, included
    scope, or success criteria with the server writable will usually change
    the dispatched routes, which test_docs_consistency then requires the API
    reference to match. Quiet where the reference is absent (foreign
    repository).
    """
    if not (Path(repo_root) / AGENT_API_DOC).is_file():
        return []
    normalized = [str(path) for path in paths]
    if not any(_covers(path, AGENT_API_SERVER) for path in normalized):
        return []
    if any(_covers(path, AGENT_API_DOC) for path in normalized):
        return []
    texts = []
    for field in ("goal", "outcome", "included_scope", "success_criteria"):
        value = payload.get(field)
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, (list, tuple)):
            texts.extend(str(item) for item in value)
    named = next((match.group(0).rstrip(".:") for text in texts
                  for match in AGENT_API_PATH.finditer(text)), None)
    if named is None:
        return []
    return [{
        "code": "agent_api_doc_scope",
        "severity": "blocking",
        "writable_path": AGENT_API_SERVER,
        "message": (
            f"the spec names agent API path `{named}` and makes {AGENT_API_SERVER} "
            f"writable, but {AGENT_API_DOC} is not writable; test_docs_consistency "
            f"requires {AGENT_API_DOC} to describe exactly the routes the server "
            f"dispatches. Add {AGENT_API_DOC} to writable_paths"
        ),
    }]


def _check_generated_copy_scope(paths: list[str], repo_root: str) -> list[dict]:
    """Refuse a spec that can edit a source but not its generated copy.

    The copy is regenerated from the source byte-for-byte, so a source edit
    without the copy writable cannot land green. Quiet where either file is
    absent (foreign repository).
    """
    normalized = [str(path) for path in paths]
    findings = []
    for source, (copy, command) in sorted(GENERATED_COPIES.items()):
        if not ((Path(repo_root) / source).is_file()
                and (Path(repo_root) / copy).is_file()):
            continue
        covering = [path for path in normalized if _covers(path, source)]
        if not covering or any(_covers(path, copy) for path in normalized):
            continue
        findings.append({
            "code": "generated_copy_out_of_scope",
            "severity": "blocking",
            "writable_path": covering[0],
            "message": (
                f"writable path `{covering[0]}` covers {source}, whose "
                f"generated copy {copy} is not writable; a source change "
                f"leaves {copy} stale (2026-11-01: a stopped Build). Add "
                f"{copy} to writable_paths and regenerate it with "
                f"`{command}`, or drop {source}"
            ),
        })
    return findings


#: Markup-shaped assert needles: HTML attribute syntax, angle-bracket tag
#: fragments, and id/class/data-* selector tokens. Generic prose words that
#: merely substring-match asset text (e.g. "MIT", "Brian", "codex") stay out.
#: Selector tokens must begin the literal or follow a CSS combinator/space so
#: bare filenames like `app.js` are not misread as a `.js` class selector.
_MARKUP_SHAPED_RE = re.compile(
    r"(?:"
    r"[A-Za-z_:][\w:.-]*=([\"'])(?:(?!\1).)*\1"  # name="value" / name='value'
    r"|</?[A-Za-z!][^>]*>?"                      # tag fragment
    r"|(?:^|[\s>+~,])[#.][A-Za-z_][\w-]*"        # #id / .class selector token
    r"|\[data-[\w-]+"                            # [data-* selector start
    r")"
)

#: Writable web asset suffixes scanned for markup pin overlap.
_WEB_MARKUP_SUFFIXES = (".html", ".js", ".css")


def _is_markup_shaped(literal: str) -> bool:
    """True when a string literal looks like markup/selector, not plain prose."""
    return bool(literal) and bool(_MARKUP_SHAPED_RE.search(literal))


def _assert_in_string_literals(source: str) -> list[str]:
    """First-arg string literals of assertIn / assertNotIn call sites."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    literals: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            name = func.attr
        elif isinstance(func, ast.Name):
            name = func.id
        else:
            continue
        if name not in ("assertIn", "assertNotIn"):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            literals.append(first.value)
    return literals


def _check_web_markup_pins(paths: list[str], repo_root: str) -> list[dict]:
    """Warn when a writable web asset's markup is pinned by a non-writable test.

    Drift gates cover a static surface map; this catches the dynamic class: a
    mission edits agentos/web markup whose attribute, tag, or selector strings
    are assertIn/assertNotIn-pinned by a test module the mission cannot update.
    Advisory only — substring overlap does not prove the pin will break.
    """
    normalized = [str(path) for path in paths]
    web_assets = sorted({
        path for path in normalized
        if path.startswith("agentos/web/") and path.endswith(_WEB_MARKUP_SUFFIXES)
    })
    if not web_assets:
        return []
    try:
        sources = sorted((Path(repo_root) / "tests").glob("test_*.py"))
    except OSError:
        return []
    pins: list[tuple[str, str]] = []
    for source in sources:
        gate_path = f"tests/{source.name}"
        if any(_covers(path, gate_path) for path in normalized):
            continue
        try:
            text = source.read_text()
        except OSError:
            continue
        for literal in _assert_in_string_literals(text):
            if _is_markup_shaped(literal):
                pins.append((gate_path, literal))
    if not pins:
        return []
    findings: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for asset in web_assets:
        try:
            content = (Path(repo_root) / asset).read_text()
        except (OSError, UnicodeDecodeError):
            continue
        for gate_path, literal in pins:
            if literal not in content:
                continue
            key = (asset, gate_path)
            if key in seen:
                continue
            seen.add(key)
            findings.append({
                "code": "markup_literal_pin_overlap",
                "severity": "warning",
                "writable_path": asset,
                "message": (
                    f"writable path `{asset}` contains markup-shaped literal "
                    f"`{literal}` pinned by assertIn/assertNotIn in "
                    f"{gate_path}, which is not writable; a change "
                    "contradicting a pin reds the deploy gate after merge. "
                    f"Consider adding {gate_path} to writable_paths"
                ),
            })
    return findings


#: Slopcheck structure-ratchet baselines. Its `hotspots` dict keys are the
#: tracked hotspot paths — read at check time, never hardcoded here.
SLOPCHECK_BASELINES = static_facts.SLOPCHECK_BASELINES


def _check_slopcheck_toll(paths: list[str], repo_root: str) -> list[dict]:
    """Warn when a spec churns ratcheted surfaces without the baselines writable.

    LiveBaselinesTest reds the deploy gate when a merged change moves a
    recorded slopcheck measure without re-recording it in the same change:
    hotspot churn risks loc/high_cc_functions/high_cc_mass. Test-side clone
    counts are advisory; actual production clone changes remain gated.
    The tracked set is the
    baselines file's own hotspots keys, so a foreign repository is not
    linted and a new hotspot needs no change here. Advisory only — like
    the drift-gate pins, overlap does not prove the measure will move.
    """
    normalized = [str(path) for path in paths]
    if any(_covers(path, SLOPCHECK_BASELINES) for path in normalized):
        return []
    try:
        baselines = static_facts.load_slopcheck_baselines(repo_root)
    except (OSError, ValueError):
        # Absent or unparseable: foreign repository — the same silence the
        # sibling repo_root-gated checks keep.
        return []
    hotspots = baselines.get("ceilings", {}).get("hotspots")
    if not isinstance(hotspots, dict):
        return []
    exposed: dict[str, str] = {}
    for hotspot in sorted(hotspots):
        if any(_covers(path, hotspot) or _covers(hotspot, path)
               for path in normalized):
            exposed[hotspot] = "loc/high_cc_functions/high_cc_mass"
    if not exposed:
        return []
    shown = "; ".join(
        f"`{path}` ({measures})" for path, measures in exposed.items())
    return [{
        "code": "unpaid_slopcheck_toll",
        "severity": "warning",
        "writable_path": next(iter(exposed)),
        "message": (
            f"writable paths touch slopcheck-ratcheted surfaces: {shown}. "
            "A change that moves one of these measures reds "
            "LiveBaselinesTest at the deploy gate after merge. Add "
            f"{SLOPCHECK_BASELINES} to writable_paths and re-record the "
            "moved measure in the same change (shrink-and-record, never "
            "grow without an owner-reviewed raise)"
        ),
    }]


#: Gate-only composition surfaces whose only pin today is the gate-only
#: tests/test_server.py: server startup/shutdown's cooccurrence rebuild
#: lifecycle, the mission-collection route's page coalescing, the
#: cooccurrence rebuild worker itself, and a planning job's stream_path
#: projection. tests/test_gate_lane_characterization.py hermetically mirrors
#: those assertions so mission-level verification is not forced to spawn
#: the real supervisor to prove them.
GATE_LANE_CHARACTERIZATION_MODULE = "test_gate_lane_characterization"
GATE_LANE_CHARACTERIZATION_SURFACES = (
    "agentos/server.py",
    "agentos/mission_pages.py",
    "agentos/cooccurrence.py",
    "agentos/oracle/jobs.py",
)


def _check_gate_lane_characterization_coverage(
    paths: list[str], commands: list[list[str]], repo_root: str,
) -> list[dict]:
    """Warn when a spec touches a gate-only composition surface without
    proving tests.test_gate_lane_characterization.

    agentos/server.py, agentos/mission_pages.py, agentos/cooccurrence.py,
    and agentos/oracle/jobs.py compose server startup/shutdown, mission-page
    coalescing, cooccurrence rebuild lifecycle, and planning-job stream_path
    projection — surfaces the gate-only tests/test_server.py pins alone. A
    spec editing one of them without also proving the hermetic mirror can
    drift the two suites apart with nothing catching it until the deploy
    gate runs test_server after merge. Advisory only, like the sibling
    drift-gate and slopcheck-toll checks: overlap does not prove the mirror
    is stale, only that it was not exercised. Not linted where the mirror
    module does not exist in the repository.
    """
    gate_lane_path = f"tests/{GATE_LANE_CHARACTERIZATION_MODULE}.py"
    if not (Path(repo_root) / gate_lane_path).is_file():
        return []
    normalized = [str(path) for path in paths]
    overlap = sorted({
        path for path in normalized
        for surface in GATE_LANE_CHARACTERIZATION_SURFACES
        if _covers(path, surface) or _covers(surface, path)
    })
    if not overlap:
        return []
    for command in commands or []:
        text = " ".join(str(token) for token in command or [])
        if GATE_LANE_CHARACTERIZATION_MODULE in text:
            return []
    shown = ", ".join(f"`{path}`" for path in overlap[:3])
    return [{
        "code": "gate_lane_characterization_gap",
        "severity": "warning",
        "writable_path": overlap[0],
        "message": (
            f"writable paths {shown} touch a gate-only composition surface "
            "(server startup/shutdown, mission-page coalescing, "
            "cooccurrence rebuild lifecycle, or planning-job stream_path "
            f"projection) whose only pin today is the gate-only test_server; "
            f"no verification command names {gate_lane_path}'s hermetic "
            "mirror. Consider adding "
            "tests.test_gate_lane_characterization to verification_commands"
        ),
    }]


def _imports_banned_module(node: ast.AST, banned: str) -> bool:
    """True when `node` is a real import statement reaching `banned`.

    Covers both `import banned` (and submodules of it, since importing one
    still executes `banned`) and `from <prefix> import <name>` where the
    joined dotted path equals `banned`, including aliased forms — the alias
    target (`asname`) never affects what was actually imported. A relative
    import (`from . import x`) cannot reach an absolute dotted path and is
    never treated as a match.
    """
    if isinstance(node, ast.Import):
        return any(
            alias.name == banned or alias.name.startswith(banned + ".")
            for alias in node.names
        )
    if isinstance(node, ast.ImportFrom):
        if node.level:
            return False
        module = node.module or ""
        if module == banned or module.startswith(banned + "."):
            return True
        return any(
            (f"{module}.{alias.name}" if module else alias.name) == banned
            for alias in node.names
        )
    return False


#: Fixtures that start a disposable PostgreSQL 18 cluster. A boundary without
#: the server cannot run a module that imports one; a check cell whose image
#: has it can (check_cell_postgres).
_POSTGRES_IMPORTS = ("tests.native_case", "native_case", "tools.postgres_rehearsal")
# Import classification runs only for these modules. The matcher itself is
# `_imports_banned_module`; nodes that cannot be imports never reach it.
_HAZARD_IMPORTS = (SUPERVISOR_MODULE, *_POSTGRES_IMPORTS)

_walk_counters = {
    "import_nodes": 0,
    "attribute_nodes": 0,
    "other_nodes": 0,
    "banned_checks": 0,
}
_inventory_counters = {"builds": 0, "scope_reuses": 0}
_hazard_scope: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "agentos_hazard_evaluation", default=None,
)


def _classify_source_uncached(text: str, imports: tuple[str, ...] = _HAZARD_IMPORTS) -> bool:
    """Parse `text` once and judge it. Import nodes are the only banned checks."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        markers = SUPERVISOR_MARKERS + NESTED_GATE_MARKERS
        return any(marker in text for marker in markers)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _walk_counters["import_nodes"] += 1
            for banned in imports:
                _walk_counters["banned_checks"] += 1
                if _imports_banned_module(node, banned):
                    return True
            continue
        if isinstance(node, ast.Attribute):
            _walk_counters["attribute_nodes"] += 1
            if node.attr in NESTED_GATE_ATTRS:
                return True
            continue
        _walk_counters["other_nodes"] += 1
    return False


def _source_is_hazardous(text: str) -> bool:
    """True when `text` really imports SUPERVISOR_MODULE or reaches a
    nested-gate attribute surface (NESTED_GATE_ATTRS) as an actual
    attribute reference or call — never on a mention inside a comment,
    docstring, or string/bytes literal.

    A source that fails to parse falls back to the prior, conservative
    substring behavior (fail-closed): anything that cannot be proven safe
    by structure is treated as hazardous.

    Repeated calls reuse that boolean only for the same source bytes.
    """
    return static_facts.cached_source_classification(
        text, _classify_source_uncached)


def _read_test_sources(repo_root: str) -> list[tuple[Path, str | None]]:
    """Live `tests/test_*.py` rows. Unreadable paths stay in the inventory
    with `None` text so a later successful read cannot reuse a stale fact.
    """
    try:
        sources = sorted((Path(repo_root) / "tests").glob("test_*.py"))
    except OSError:
        return []
    rows: list[tuple[Path, str | None]] = []
    for source in sources:
        try:
            rows.append((source, source.read_text()))
        except OSError:
            rows.append((source, None))
    return rows


def _read_helper_sources(repo_root: str) -> list[tuple[Path, str | None]]:
    """Shared test helpers: ``tests/*.py`` that are not test modules and are
    not the native fixture itself (tests/factories.py re-exports it)."""
    try:
        sources = sorted(path for path in (Path(repo_root) / "tests").glob("*.py")
                         if not path.name.startswith("test_") and path.stem != "native_case")
    except OSError:
        return []
    rows: list[tuple[Path, str | None]] = []
    for source in sources:
        try:
            rows.append((source, source.read_text()))
        except OSError:
            rows.append((source, None))
    return rows


def _source_fingerprint(rows: list[tuple[Path, str | None]]) -> tuple:
    """Names plus content digests. Missing text is an empty slot, not a hash
    of a previous body. Modification time is not part of the key.
    """
    slots = []
    for source, text in rows:
        digest = "" if text is None else static_facts.source_content_digest(text)
        slots.append((source.name, digest))
    return tuple(slots)


def _repo_scan_key(repo_root: str) -> str:
    """Directory identity for one evaluation. Not a Git commit."""
    try:
        return str(Path(repo_root).expanduser().resolve())
    except OSError:
        return str(repo_root)


#: An import from the tests package: ``from tests import a, b``,
#: ``from tests.test_a import X`` or ``import tests.test_a``.
_TEST_IMPORT = re.compile(
    r"^[ \t]*(?:from[ \t]+tests(?:\.(\w+))?[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)"
    r"|import[ \t]+tests\.(\w+))", re.MULTILINE)
_TEST_NAME = re.compile(r"\b(?:test_\w+|native_case)\b")


def _test_imports(text: str) -> set[str]:
    """The tests/ modules a test source imports."""
    found = set()
    for package, names, module in _TEST_IMPORT.findall(text):
        found.update(name for name in (package, module) if name)
        if not package:
            found.update(_TEST_NAME.findall(names))
    return found


#: ``from [tests.]X import a, b as c`` or ``import [tests.]X [as Y]``; the
#: tests/ directory is on the lane path, so the bare spelling is common.
_SHARED_IMPORT = re.compile(
    r"^[ \t]*(?:from[ \t]+(?:tests\.)?(\w+)[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)"
    r"|import[ \t]+(?:tests\.)?(\w+)(?:[ \t]+as[ \t]+(\w+))?)", re.MULTILINE)
_IMPORTED_NAME = re.compile(r"(\w+|\*)(?:[ \t]+as[ \t]+(\w+))?")


def _helper_uses(text: str, helpers) -> dict[str, set[str]]:
    """The names a test source takes from each shared helper: imported names,
    ``*``, or the attributes it reads through a whole-module import."""
    uses: dict[str, set[str]] = {}
    for module, names, whole, alias in _SHARED_IMPORT.findall(text):
        if module in helpers:
            listed = re.sub(r"#[^\n]*", "", names)
            uses.setdefault(module, set()).update(
                name for name, _bound in _IMPORTED_NAME.findall(listed))
            continue
        bound = []
        if module == "tests":
            bound = [(name, as_name or name) for name, as_name
                     in _IMPORTED_NAME.findall(re.sub(r"#[^\n]*", "", names)) if name in helpers]
        elif whole in helpers:
            bound = [(whole, alias or whole)]
        for helper, local in bound:
            uses.setdefault(helper, set()).update(
                re.findall(rf"(?<![\w.]){re.escape(local)}\.(\w+)", text)
                + re.findall(rf"\btests\.{re.escape(helper)}\.(\w+)", text))
    return uses


def _helper_bindings(text: str):
    """(bound name -> (module, name or None for a whole module), class name ->
    base expressions) for one helper, or None when it does not parse."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    bindings: dict[str, tuple[str, str | None]] = {}
    classes: dict[str, list[ast.expr]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and not node.level and node.module:
            parts = node.module.split(".")
            if parts == ["tests"]:
                for alias in node.names:
                    bindings[alias.asname or alias.name] = (alias.name, None)
            elif len(parts) == 1 or (len(parts) == 2 and parts[0] == "tests"):
                for alias in node.names:
                    bindings[alias.asname or alias.name] = (parts[-1], alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if alias.asname and (len(parts) == 1 or (len(parts) == 2 and parts[0] == "tests")):
                    bindings[alias.asname] = (parts[-1], None)
        elif isinstance(node, ast.ClassDef):
            classes[node.name] = list(node.bases)
    return bindings, classes


def _helper_exports(facts, native: set[str], exported: dict) -> set[str] | None:
    """The names a helper exports that reach the native fixture. None means
    every name: a helper that does not parse is not proven safe."""
    if facts is None:
        return None
    bindings, classes = facts

    def reaches(module: str, name: str | None) -> bool:
        if module == "native_case" or module in native:
            return True
        names = exported.get(module, set())
        return names is None or (name is not None and name in names)

    found = {bound for bound, (module, name) in bindings.items() if reaches(module, name)}
    grew = True
    while grew:
        grew = False
        for cls, bases in classes.items():
            if cls in found:
                continue
            for base in bases:
                if ((isinstance(base, ast.Name) and base.id in found)
                        or (isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name)
                            and base.value.id in bindings
                            and bindings[base.value.id][1] is None
                            and reaches(bindings[base.value.id][0], base.attr))):
                    found.add(cls)
                    grew = True
                    break
    return found


def _native_modules(rows, helper_rows=()) -> tuple[frozenset[str], frozenset[str]]:
    """Test modules that build a disposable PostgreSQL 18 cluster: they import
    tests/native_case.py, a test module that does (test_brain_progress
    reuses native classes from two _native modules), or a native name from a
    shared helper (``NativeGraphCase`` from tests/factories.py, but not its
    ``make_service``). Second: the modules that reach the fixture by name
    through a shared helper, the same as a direct fixture import."""
    imports = {source.stem: _test_imports(text) for source, text in rows if text is not None}
    helpers = {source.stem: (None if text is None else _helper_bindings(text))
               for source, text in helper_rows}
    # The fixture itself exports nothing but native names, in any spelling.
    exported: dict[str, set[str] | None] = {stem: set() for stem in helpers}
    exported["native_case"] = None
    uses = {source.stem: _helper_uses(text, exported) for source, text in rows
            if text is not None and any(stem in text for stem in exported)}
    native = {stem for stem, names in imports.items() if "native_case" in names}

    def takes_native(stem: str) -> bool:
        for helper, names in uses.get(stem, {}).items():
            exports = exported[helper]
            if exports is None or names & exports or ("*" in names and exports):
                return True
        return False

    grew = True
    while grew:
        grew = False
        for helper, facts in helpers.items():
            current = exported[helper]
            found = _helper_exports(facts, native, exported)
            if current is not None and (found is None or found - current):
                exported[helper] = found
                grew = True
        for stem, names in imports.items():
            if stem not in native and (names & native or takes_native(stem)):
                native.add(stem)
                grew = True
    return frozenset(native), frozenset(stem for stem in uses if takes_native(stem))


def _test_source_classes(repo_root: str) -> tuple[frozenset[str], frozenset[str]]:
    """Supervisor-spawning and PostgreSQL-backed test modules, one read. A
    module that takes a native name from a shared helper spawns the cluster
    as a direct fixture import does (_supervisor_spawning_modules drops that
    reason on a check cell with the server)."""
    scope = _hazard_scope.get()
    rows = _read_test_sources(repo_root)
    helper_rows = _read_helper_sources(repo_root)
    fingerprint = _source_fingerprint(rows + helper_rows) if scope is not None else None
    if scope is not None:
        cached = scope.get(_repo_scan_key(repo_root))
        if cached is not None and cached[0] == fingerprint:
            _inventory_counters["scope_reuses"] += 1
            return cached[1], cached[2]
    native, through_helpers = _native_modules(rows, helper_rows)
    spawning = frozenset(source.stem for source, text in rows
                         if text is not None and _source_is_hazardous(text)) | through_helpers
    _inventory_counters["builds"] += 1
    if scope is not None:
        scope[_repo_scan_key(repo_root)] = (fingerprint, spawning, native)
    return spawning, native


def _supervisor_spawning_modules(repo_root: str) -> set[str]:
    spawning = set(_test_source_classes(repo_root)[0])
    if spawning and check_cell_host() and check_cell_postgres(repo_root):
        # The cell starts PostgreSQL itself, so a disposable-cluster import
        # alone is no hazard there.
        tests = Path(repo_root) / "tests"
        spawning = {stem for stem in spawning if _spawns_beyond_postgres(tests / f"{stem}.py")}
    return spawning


_beyond_postgres: dict[str, bool] = {}


def _spawns_beyond_postgres(source: Path) -> bool:
    """Hazardous for a reason other than a _POSTGRES_IMPORTS import. An
    unreadable source stays hazardous."""
    try:
        text = source.read_text()
    except OSError:
        return True
    digest = static_facts.source_content_digest(text)
    if digest not in _beyond_postgres:
        if len(_beyond_postgres) >= static_facts.SOURCE_SCAN_CACHE_MAX:
            _beyond_postgres.clear()
        _beyond_postgres[digest] = _classify_source_uncached(text, (SUPERVISOR_MODULE,))
    return _beyond_postgres[digest]


def check_cell_host() -> bool:
    """Whether this host verifies in a Fly check cell: the same two facts
    ``runner.fly_verify.verification_runner`` reads (no local boundary, and
    a check-cell app configured)."""
    import os
    from .runner import fly_verify, verify
    return (not verify._containment_provider()[1]
            and bool(os.environ.get(fly_verify.APP_ENV, "").strip()))


#: (repository, image commit) -> whether the worker image built from that
#: commit installs the PostgreSQL 18 server. A commit's files never change.
_cell_postgres: dict[tuple[str, str], bool] = {}


def check_cell_postgres(repo_root: str) -> bool:
    """Whether the check cell's image installs the PostgreSQL 18 server.

    The pinned image (``AGENTOS_FLY_CHECK_IMAGE``) names the commit it was
    built from in its ``worker-<commit>`` tag. The worker Dockerfile at that
    commit in ``repo_root`` must carry ``worker_contract.CELL_POSTGRES_LABEL``.
    An image without the tag (the bootstrap pin in fly.core.toml), a commit
    this repository lacks, or a failed read counts as no server."""
    import os
    from .runner import fly_verify, worker_contract
    commit = worker_contract.image_commit(os.environ.get(fly_verify.IMAGE_ENV, "").strip())
    if commit is None:
        return False
    key = (_repo_scan_key(repo_root), commit)
    if key not in _cell_postgres:
        try:
            dockerfile = _git(repo_root, "show", f"{commit}:{worker_contract.WORKER_DOCKERFILE}")
        except (OSError, subprocess.SubprocessError):
            return False
        _cell_postgres[key] = worker_contract.provides_postgres(dockerfile)
    return _cell_postgres[key]


def native_test_modules(repo_root: str) -> frozenset[str]:
    """PostgreSQL-backed test modules, on a host that verifies in a Fly
    check cell whose image lacks the PostgreSQL 18 server. Such a module
    failed there after the whole run (Build 01M67BRAZ2, 2026-10-30); it
    belongs in a pre-landing host proof on the core. Empty anywhere else,
    and empty once the cell image has the server (check_cell_postgres)."""
    if not check_cell_host():
        return frozenset()
    native = _test_source_classes(repo_root)[1]
    return native if native and not check_cell_postgres(repo_root) else frozenset()


@contextmanager
def hazard_evaluation_scope():
    """Share one test-file inventory across preflight and coverage.

    Nested enters reuse the same map. A source change, a new or deleted or
    renamed file, or another repository root misses. The map dies with the
    evaluation. It is not an approval cache.
    """
    active = _hazard_scope.get()
    if active is not None:
        yield active
        return
    token = _hazard_scope.set({})
    try:
        yield
    finally:
        _hazard_scope.reset(token)


def hazard_scan_measurement() -> dict[str, int]:
    """Work counts for the scanner. Separate from elapsed time."""
    measured = {
        "inventory_builds": _inventory_counters["builds"],
        "inventory_scope_reuses": _inventory_counters["scope_reuses"],
    }
    measured.update(_walk_counters)
    measured.update(static_facts.source_scan_counters())
    return measured


def reset_hazard_scan_measurement() -> None:
    for key in _walk_counters:
        _walk_counters[key] = 0
    _inventory_counters["builds"] = 0
    _inventory_counters["scope_reuses"] = 0
    static_facts.reset_source_scan_counters()


def hazardous_test_modules(repo_root: str) -> frozenset[str]:
    """The single containment-hazard inventory: test modules that cannot run
    inside contained verification.

    Union of the supervisor-/nested-gate-spawning modules detected from the
    repository's test sources, CANDIDATE_MUTATING_MODULES, and
    NON_HERMETIC_MODULES — the SAME three classes
    `_check_containment_hazards` refuses in declared verification lanes.
    Other consumers (test_impact's bounded-addition selector) import this
    function rather than re-deriving the hazard set, so extending any class
    here is the only change needed to exclude a new module everywhere it
    matters.
    """
    return (frozenset(_supervisor_spawning_modules(repo_root))
            | CANDIDATE_MUTATING_MODULES | NON_HERMETIC_MODULES
            | native_test_modules(repo_root))


def landing_hazard_modules(repo_root: str) -> frozenset[str]:
    """The modules a landing on the core proves on the Fly gate rather than
    on the core: the containment hazards and, on a check-cell host, every
    PostgreSQL-backed module. A cell that runs PostgreSQL changes what a
    Build may verify, not where a landing proves these modules."""
    hazards = hazardous_test_modules(repo_root)
    if check_cell_host():
        spawning, native = _test_source_classes(repo_root)
        hazards = hazards | spawning | native
    return hazards


#: Heads that read, list or compare files and never execute a test module;
#: the hazardous-module scan matches test names anywhere in a command's
#: text, which is right for a runner and wrong for these.
_NAMING_ONLY_HEADS = frozenset({
    "git", "grep", "rg", "ls", "cat", "head", "tail", "wc", "find", "diff", "stat", "test"})


def _check_containment_hazards(
    commands: list[list[str]], repo_root: str,
) -> list[dict]:
    """Verification commands that cannot succeed inside contained runs.

    Supervisor-spawning modules spawn the REAL detached supervisor, which
    cannot run inside the Seatbelt process tree. Nested-gate modules call
    WorktreeManager.mechanical_redelivery or
    MissionService._reconcile_conflicting, which run the canonical
    verification subprocess one containment level too deep — the same
    nested-Seatbelt crash class, reported under the same
    `supervisor_spawning_module` code because the severity and remedy are
    identical (one refusal vocabulary for one refusal). Candidate-mutating
    modules run an operator brain or service against the candidate
    repository, violating verification's immutable-candidate check even when
    every test passes (this exact class burned a guaranteed-red run on
    2026-08-01). Non-hermetic modules read the live state root, which
    Seatbelt denies. Prove mission-level behavior with a non-spawning,
    non-mutating module and let the deploy gate carry the hazardous modules
    uncontained.
    """
    spawning = _supervisor_spawning_modules(repo_root)
    native = native_test_modules(repo_root)
    findings: list[dict] = []
    for index, command in enumerate(commands or []):
        argv = list(command or [])
        if argv and _command_name(str(argv[0])) in _NAMING_ONLY_HEADS:
            # A command that only reads or lists paths runs no test module,
            # however many test files its arguments name (2026-10-27: a
            # `git ls-tree ... tests/test_portfolio_native.py` evidence
            # command was refused as "spawning" five replans in a row).
            continue
        text = " ".join(str(token) for token in argv)
        for modules, code, label in (
            (spawning, "supervisor_spawning_module",
             "supervisor- or nested-gate-spawning"),
            (CANDIDATE_MUTATING_MODULES,
             "candidate_mutating_module", "candidate-mutating"),
            (NON_HERMETIC_MODULES, "non_hermetic_module",
             "non-hermetic (reads the live state root)"),
            (native, "native_module",
             "PostgreSQL-backed (the check cell image lacks the PostgreSQL 18 server)"),
        ):
            # Whole-token match on the test module: listing test_gate must
            # not refuse test_gate_contracts, and tools/test_gate.py is the
            # gate runner script, not the tests/test_gate.py module.
            hits = sorted(module for module in modules
                          if re.search(rf"(?<!tools/)(?<![\w]){re.escape(module)}(?![\w])", text))
            if hits:
                findings.append(_finding(
                    code=code, severity="blocking", index=index, command=argv,
                    message=(
                        f"verification command #{index + 1} `{text}` names "
                        f"{label} test module(s) {', '.join(hits)}, which "
                        "cannot run inside contained verification; prove the "
                        "mission with a non-spawning, non-mutating module "
                        "and let the deploy gate carry the hazardous module "
                        "uncontained"
                    ),
                ))
    return findings


#: unittest options whose value is not a test target.
_UNITTEST_VALUE_OPTIONS = frozenset({"-k", "--durations"})


def _check_missing_test_modules(
    commands: list[list[str]], writable_paths: list[str], repo_root: str,
) -> list[dict]:
    """A unittest target tests.X needs tests/X.py at the base or in writable_paths.

    2026-11-19: approval accepted `python3 -m unittest tests.test_claude`, a
    module that does not exist, and verification failed on every run with
    ModuleNotFoundError. A target may add a Class or Class.method suffix.
    The lanes readiness closure itself adds are the harness's, not the
    plan's, and are left to it.
    """
    tests = Path(repo_root) / "tests"
    if not tests.is_dir():
        return []
    from .spec_gate import HARNESS_LANES
    harness = HARNESS_LANES | {f"tests.{GATE_LANE_CHARACTERIZATION_MODULE}"}
    findings: list[dict] = []
    for index, command in enumerate(commands or []):
        argv = [str(token) for token in command or []]
        if (not argv or not _is_python_runner(_command_name(argv[0])) or "-m" not in argv
                or argv[argv.index("-m") + 1:argv.index("-m") + 2] != ["unittest"]):
            continue
        targets, skip = [], False
        for token in argv[argv.index("-m") + 2:]:
            if skip or token.startswith("-"):
                skip = not skip and token in _UNITTEST_VALUE_OPTIONS
                continue
            targets.append(token)
        if targets[:1] == ["discover"]:
            continue
        for target in targets:
            match = re.fullmatch(r"tests\.(\w+)(?:\.\w+)*", target)
            if match is None:
                continue
            module = match[1]
            path = f"tests/{module}.py"
            if (f"tests.{module}" in harness or (tests / f"{module}.py").is_file()
                    or (tests / module / "__init__.py").is_file()
                    or any(_covers(writable, path) for writable in writable_paths or [])):
                continue
            findings.append(_finding(
                code="missing_test_module", severity="blocking", index=index, command=argv,
                message=(
                    f"verification command #{index + 1} `{' '.join(argv)}` runs "
                    f"tests.{module}, but {path} does not exist in the base commit "
                    "and is not in writable_paths; name an existing test module "
                    f"or add {path} to writable_paths"),
            ))
    return findings


def _finding(
    *, code: str, severity: str, index: int, command: list[str],
    message: str, binary: str | None = None, segment: str | None = None,
) -> dict:
    finding = {
        "code": code,
        "severity": severity,
        "command_index": index,
        "command": " ".join(command),
        "message": message,
    }
    if binary is not None:
        finding["binary"] = binary
    if segment is not None:
        finding["segment"] = segment
    return finding


def _check_command(
    index: int, command: list[str], *, repo_root: str | None = None,
) -> list[dict]:
    if not command:
        return [_finding(
            code="empty_command", severity="blocking", index=index,
            command=command,
            message=f"verification command #{index + 1} is empty and proves nothing",
        )]
    driver = _candidate_driver(command, repo_root)
    if driver:
        return [_finding(code="candidate_gate_driver", severity="blocking",
            index=index, command=command, binary=driver,
            message=f"verification command #{index + 1} launches `{driver}`; "
            "gate drivers cannot run inside candidate verification. Preserve "
            "required named host checks at pre_landing/host; the full release "
            "gate must still run through canonical landing and deployment.")]
    head = command[0]
    basename = head.rsplit("/", 1)[-1]
    browser = _browser_launcher(command)
    if browser is None:
        browser = _python_script_browser_launcher(command, repo_root)
    if browser is not None:
        return [_browser_finding(index, command, browser,
                                 segment=" ".join(command))]
    if basename in VACUOUS_HEADS:
        return [_finding(
            code="vacuous_command", severity="blocking", index=index,
            command=command, binary=basename,
            message=(
                f"verification command #{index + 1} `{' '.join(command)}` is "
                f"vacuous: `{basename}` always succeeds and proves nothing"
            ),
        )]
    # The outer executable is resolved either way: an `sh -c ...` whose `sh`
    # itself does not resolve fails before the script is ever read. `head` is
    # passed whole, not as a basename, so an explicit path that does not exist
    # cannot borrow the resolution of a same-named binary on PATH.
    findings = _resolve_head(index, command, head, negated=False,
                             segment=" ".join(command))
    script = _shell_script(command)
    if script is None:
        return findings
    return findings + _check_script(
        index, command, script, repo_root=repo_root)


def _candidate_driver(words: list[str], repo_root: str | None) -> str | None:
    """Recognize Agent OS gate launch targets, including shell wrappers."""
    if not words:
        return None
    head = _command_name(words[0])
    if head in {"env", "command", "exec"}:
        arguments = list(words[1:])
        while arguments and (arguments[0].startswith("-") or _is_assignment(arguments[0])):
            if arguments.pop(0) in {"-u", "--unset"} and arguments:
                arguments.pop(0)
        return _candidate_driver(arguments, repo_root)
    script = _shell_script(words)
    if script is not None:
        try:
            return next((driver for segment in _split_segments(_lex(script))
                         if (driver := _candidate_driver(_strip_prefixes(segment)[1], repo_root))), None)
        except ValueError:
            return None
    target = words[0]
    if _is_python_runner(head):
        arguments = iter(words[1:])
        for token in arguments:
            if token == "-c":
                return None
            if token == "-m":
                target = next(arguments, "").replace(".", "/") + ".py"
                break
            if token in {"-W", "-X"}:
                next(arguments, None)
            elif not token.startswith("-"):
                target = token
                break
    source_root = Path(__file__).resolve().parents[1]
    script = (Path(repo_root or source_root) / target).resolve()
    if script.parent.name != "tools" or script.name not in {
            "release_gate.py", "test_gate.py", "operator.py"}:
        return None
    return "tools/" + script.name if script.parent.parent == source_root or resolve_repository_identity(
        script.parent.parent) == "github.com/btmerr/agent-os-v1" else None


def _shell_script(command: list[str]) -> str | None:
    """The script string of an `sh -c '...'` style command, else None."""
    if command[0].rsplit("/", 1)[-1] not in SHELL_WRAPPERS:
        return None
    for position, token in enumerate(command[1:], start=1):
        if token == "-c" and position + 1 < len(command):
            return command[position + 1]
        # a short-flag cluster such as `-ec`, where -c still takes the script
        if (token.startswith("-") and not token.startswith("--")
                and token[1:].isalpha() and "c" in token[1:]
                and position + 1 < len(command)):
            return command[position + 1]
    return None


def _check_script(
    index: int, command: list[str], script: str, *, repo_root: str | None = None,
) -> list[dict]:
    try:
        tokens = _lex(script)
    except ValueError:
        return [_finding(
            code="shell_parse_failed", severity="warning", index=index,
            command=command,
            message=(
                f"verification command #{index + 1} `{' '.join(command)}` has a "
                f"shell script that could not be parsed; it was not checked"
            ),
        )]
    segments = _split_segments(tokens)
    findings: list[dict] = []
    heads: list[str] = []
    for segment in segments:
        negated, words = _strip_prefixes(segment)
        if not words:
            continue
        basename = words[0].rsplit("/", 1)[-1]
        if basename in STRUCTURAL_HEADS and "/" not in words[0]:
            continue
        heads.append(basename)
        browser = _browser_launcher(words)
        if browser is None:
            browser = _python_script_browser_launcher(words, repo_root)
        if browser is not None:
            findings.append(_browser_finding(
                index, command, browser, segment=" ".join(segment)))
            continue
        findings.extend(_resolve_head(
            index, command, words[0], negated=negated,
            segment=" ".join(segment),
        ))
    if heads and all(head in VACUOUS_HEADS for head in heads):
        findings.insert(0, _finding(
            code="vacuous_command", severity="blocking", index=index,
            command=command,
            message=(
                f"verification command #{index + 1} `{' '.join(command)}` reduces "
                f"to {'/'.join(sorted(set(heads)))}: it always succeeds and "
                f"proves nothing"
            ),
        ))
    return findings


def _browser_finding(
    index: int, command: list[str], browser: str, *, segment: str,
) -> dict:
    return _finding(
        code="browser_environment", severity="blocking", index=index,
        command=command, binary=browser, segment=segment,
        message=(
            f"verification command #{index + 1} `{' '.join(command)}` launches "
            f"browser tooling `{browser}`; browser proofs must be shipped as "
            "deliverables and executed by the supervising operator or an "
            "authorized external harness, never inside sandboxed verification"
        ),
    )


def _browser_launcher(words: list[str]) -> str | None:
    """Find explicitly named browser tooling without inspecting scripts."""
    if not words:
        return None
    head = _command_name(words[0])
    if _is_browser_name(head):
        return words[0]
    if head == "open":
        for position, token in enumerate(words[1:], start=1):
            names_app = token in {"-a", "--application"}
            if names_app and position + 1 < len(words):
                candidate = words[position + 1]
                if _is_browser_name(_command_name(candidate)):
                    return candidate
            if token.lower().endswith(".app") and _is_browser_name(
                    _command_name(token)):
                return token
    if _is_python_runner(head):
        for position, token in enumerate(words[1:], start=1):
            if token == "-m" and position + 1 < len(words):
                module = words[position + 1].split(".", 1)[0]
                if _is_browser_name(_command_name(module)):
                    return words[position + 1]
                break
            if not token.startswith("-"):
                break
    if head in JS_PACKAGE_RUNNERS:
        arguments = words[1:]
        if head == "npm" and arguments and arguments[0] == "run":
            if len(arguments) > 1 and _is_browser_name(
                    _command_name(arguments[1])):
                return arguments[1]
            return None
        for token in arguments:
            if token.startswith("-") or token in {"exec", "x", "dlx"}:
                continue
            if _is_browser_name(_command_name(token)):
                return token
            break
    if head in {"node", "nodejs", "bun"}:
        for token in words[1:]:
            if token.startswith("-"):
                continue
            lowered = token.lower().replace("\\", "/")
            if "/playwright/" in lowered or "/puppeteer/" in lowered:
                return token
            break
    return None


def _python_script_browser_launcher(
    words: list[str], repo_root: str | None,
) -> str | None:
    """Find a repository Python launcher that imports browser tooling."""
    if not words or not repo_root or not _is_python_runner(
            _command_name(words[0])):
        return None
    script = next((token for token in words[1:]
                   if not token.startswith("-") and token.endswith(".py")), None)
    if script is None:
        return None
    root = Path(repo_root).resolve()
    path = (root / script).resolve()
    try:
        path.relative_to(root)
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeError, ValueError):
        return None
    modules = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        str(node.module or "").split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    browser = next((name for name in sorted(modules)
                    if _is_browser_name(name)), None)
    return f"{script} (imports {browser})" if browser else None


def _command_name(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".app"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    return name


def _is_python_runner(name: str) -> bool:
    return name in PYTHON_RUNNERS or name.startswith("python3.")


def _is_browser_name(name: str) -> bool:
    return (name in BROWSER_EXECUTABLES or name.startswith("google-chrome-")
            or name.startswith("playwright-")
            or name.startswith("puppeteer-") or name.startswith("chromium-")
            or name.startswith("chrome-"))


def _resolve_head(
    index: int, command: list[str], head: str, *, negated: bool, segment: str,
) -> list[dict]:
    basename = head.rsplit("/", 1)[-1]
    if basename in SHELL_BUILTINS and "/" not in head:
        # A builtin is present by definition; nothing on PATH to resolve.
        return _negation_findings(index, command, basename, segment,
                                  negated=negated, resolved=True)
    resolved = resolve_binary(head) is not None
    findings: list[dict] = []
    if not resolved and not negated:
        findings.append(_finding(
            code="binary_not_found", severity="blocking", index=index,
            command=command, binary=head, segment=segment,
            message=(
                f"verification command #{index + 1} `{' '.join(command)}` uses "
                f"`{head}`, which does not resolve on this host under the "
                f"runner's PATH ({SAFE_ENV['PATH']}); it would exit 127"
            ),
        ))
    findings.extend(_negation_findings(index, command, head, segment,
                                       negated=negated, resolved=resolved))
    return findings


def _negation_findings(
    index: int, command: list[str], head: str, segment: str, *,
    negated: bool, resolved: bool,
) -> list[dict]:
    if not negated:
        return []
    if not resolved:
        return [_finding(
            code="vacuous_negation", severity="blocking", index=index,
            command=command, binary=head, segment=segment,
            message=(
                f"verification command #{index + 1} `{' '.join(command)}` negates "
                f"`{head}`, which does not resolve on this host under the "
                f"runner's PATH; the absent tool exits 127, the negation turns "
                f"that into a pass, and the check proves nothing"
            ),
        )]
    return [_finding(
        code="negated_check", severity="warning", index=index,
        command=command, binary=head, segment=segment,
        message=(
            f"verification command #{index + 1} `{' '.join(command)}` negates "
            f"`{head}`: the check also passes if `{head}` ever stops being "
            f"available, so its green is weaker than it looks"
        ),
    )]


def _lex(script: str) -> list[str]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _split_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in SEGMENT_SEPARATORS:
            if current:
                segments.append(current)
            current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments


def _strip_prefixes(words: list[str]) -> tuple[bool, list[str]]:
    """Peel `!`, keywords, and `VAR=value` off a segment to find its real head.

    `do python3 ...` inside a for-loop has `python3` as its command; stopping
    at the keyword would leave that binary unchecked.
    """
    negated = False
    remaining = list(words)
    while remaining:
        head = remaining[0]
        if head == "!":
            negated = True
            remaining = remaining[1:]
        elif head.startswith("!") and len(head) > 1:
            negated = True
            remaining = [head[1:], *remaining[1:]]
        elif head in PREFIX_KEYWORDS or _is_assignment(head):
            remaining = remaining[1:]
        else:
            break
    return negated, remaining


def _is_assignment(token: str) -> bool:
    name, separator, _ = token.partition("=")
    return bool(separator) and bool(name) and (
        name[0].isalpha() or name[0] == "_"
    ) and all(char.isalnum() or char == "_" for char in name)
