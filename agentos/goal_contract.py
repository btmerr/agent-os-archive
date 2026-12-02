"""Optional owner Goal contracts. Parsing grants no execution authority."""

from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re

from .brain_trust import enforcement_path_matches
from .verification_preflight import blocking_findings, preflight_verification


@dataclass(frozen=True)
class GoalContract:
    acceptance: tuple[tuple[str, ...], ...] = ()
    derived_idea_budget: int = 0
    derivation_paths: tuple[str, ...] = ()
    findings: tuple[dict, ...] = ()
    repair_monitors: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {"acceptance": [list(argv) for argv in self.acceptance],
                "derived_idea_budget": self.derived_idea_budget,
                "derivation_paths": list(self.derivation_paths),
                "repair_monitors": list(self.repair_monitors),
                "findings": [dict(item) for item in self.findings]}


def current_use_findings(contract: GoalContract) -> tuple[dict, ...]:
    """Existing Goals retain usable fields after protected prefixes are removed.

    Parsing already excludes each whole protected prefix. Keep its finding in
    the raw contract; every other error still blocks use. New Goal creation
    continues to require an entirely valid raw contract.
    """
    return tuple(item for item in contract.findings
                 if item["code"] != "goal_contract.enforcement_path")


def parse_goal_contract(statement: str, *, repo_root: str | None = None) -> GoalContract:
    """Parse explicit Markdown sections without executing their commands."""
    sections: dict[str, list[tuple[int, str]]] = {}
    findings = []
    section = None

    def finding(code, number, line, detail):
        findings.append({"code": f"goal_contract.{code}", "line_number": number,
                         "line": line, "detail": detail})

    if not isinstance(statement, str):
        finding("statement_invalid", 0, "", "Goal statement must be text")
        return GoalContract(findings=tuple(findings))
    headings = {}
    for number, raw in enumerate(statement.splitlines(), 1):
        line = raw.strip()
        if line.startswith("#"):
            section = line[3:] if line in {
                "## Acceptance", "## Budget", "## Derivation paths", "## Repair monitors"} else None
            if section:
                if section in sections:
                    finding("duplicate_section", number, raw, "Section occurs more than once")
                sections.setdefault(section, [])
                headings[section] = (number, raw)
        elif section and line:
            sections[section].append((number, raw))
    for name, entries in sections.items():
        if not entries:
            finding("empty_section", *headings[name], "Remove the heading or supply its value")

    acceptance = []
    for number, line in sections.get("Acceptance", []):
        try:
            argv = json.loads(line)
        except (ValueError, RecursionError):
            argv = None
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(word, str) and word and "\0" not in word for word in argv)):
            finding("acceptance_invalid", number, line, "Expected a non-empty JSON argv list")
            continue
        checks = preflight_verification([argv], repo_root=repo_root)
        problems = blocking_findings(checks) + [
            item for item in checks if item.get("code") == "negated_check"]
        if PurePosixPath(argv[0]).name in {"open", "osascript", "xdg-open"}:
            problems.append({"code": "gui_launcher", "message": "GUI launchers are not acceptance checks"})
        if problems:
            finding("acceptance_invalid", number, line, problems)
        else:
            acceptance.append(tuple(argv))

    budget = 0
    for index, (number, line) in enumerate(sections.get("Budget", [])):
        match = re.fullmatch(r"derived_ideas ([0-9]+)", line.strip())
        if index or not match or len(match[1]) > 2 or int(match[1]) > 20:
            finding("budget_invalid", number, line, "Expected one derived_ideas N line, with N from 0 to 20")
        else:
            budget = int(match[1])

    paths = []
    for number, line in sections.get("Derivation paths", []):
        for entry in line.split(","):
            path = entry.strip()
            parts = PurePosixPath(path).parts
            if (not path or path.startswith("/") or not parts or ".." in parts
                    or any(char in path for char in "*?[]{}\\\0") or path in {".", "./"}):
                finding("path_invalid", number, line, "Use a repository-relative file or directory prefix, without globs or traversal")
            elif enforcement_path_matches([path]):
                finding("enforcement_path", number, line, "Derived work cannot reach an enforcement path")
            elif path not in paths:
                paths.append(path)
    monitors = _repair_monitors(sections.get("Repair monitors", []), finding)
    return GoalContract(tuple(acceptance), budget, tuple(paths), tuple(findings), monitors)


def _repair_monitors(entries, finding) -> tuple[str, ...]:
    monitors = []
    for number, raw in entries:
        condition = raw.strip()
        if condition != "front_door" or condition in monitors:
            finding("repair_monitor_invalid", number, raw,
                    "Use front_door once; other monitor conditions are not supported")
        else:
            monitors.append(condition)
    return tuple(monitors)
