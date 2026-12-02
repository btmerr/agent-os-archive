"""Fail-closed consistency gate for docs/SECURITY_THREAT_MODEL.md."""

import importlib
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from agentos.runner import sandbox

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "SECURITY_THREAT_MODEL.md"
ENFORCEMENT_CLASSES = {"OS-enforced", "process-enforced", "advisory"}
BACKTICK_SPAN = re.compile(r"`([^`]+)`", re.DOTALL)
SIDE_CHANNEL_HEADER = (
    "Side channel", "Darwin Seatbelt", "Linux bubblewrap", "Codex CLI sandbox",
    "Executor egress cell", "Hermes (uncontained)",
)
SIDE_CHANNELS = (
    "harness git, index and file-watch commands outside the sandbox",
    "repository config that executes commands (core.fsmonitor, hooks, filters) in cloned or nested repositories",
    "linked-worktree writes to the main repository's shared .git",
    "package proxies, registries and object stores reachable from the sandbox",
    "environment poisoning (PATH, GIT_*, interpreter variables)",
    "mutable tool descriptors and tool results",
    "scope of reachable credentials",
)
HERMES_MCP_PROOF = (
    "launch-input proof; real loader was not exercised here (Hermes unavailable); "
    "real-loader proof required when available"
)
ENGINES = {
    "codex": ("agentos.runner.codex", "CodexAdapter"),
    "claude": ("agentos.runner.claude", "ClaudeAdapter"),
    "grok": ("agentos.runner.grok", "GrokAdapter"),
    "opencode": ("agentos.runner.opencode", "OpenCodeAdapter"),
    "kimi": ("agentos.runner.kimi", "KimiAdapter"),
    "hermes": ("agentos.runner.hermes", "HermesAdapter"),
}


def section(text: str, heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}$(.*?)(?=^## |\Z)", text,
                      re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"expected a '## {heading}' section")
    return match.group(1)


def table_rows(body: str, expected_header: tuple[str, ...]) -> list[dict[str, str]]:
    parsed = []
    for line in body.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(not cell or set(cell) <= set("- :") for cell in cells):
            continue
        parsed.append(cells)
    if not parsed:
        raise AssertionError(f"table with header {expected_header!r} is missing")
    if tuple(parsed[0]) != expected_header:
        raise AssertionError(f"expected table header {expected_header!r}, got {parsed[0]!r}")
    rows = parsed[1:]
    if not rows:
        raise AssertionError(f"table {expected_header!r} has no data rows")
    for row in rows:
        if len(row) != len(expected_header):
            raise AssertionError(f"malformed table row: {row!r}")
    return [dict(zip(expected_header, row)) for row in rows]


def one_backtick(cell: str, row: dict[str, str], field: str) -> str:
    spans = BACKTICK_SPAN.findall(cell)
    if len(spans) != 1:
        raise AssertionError(f"row {row!r} needs one backticked {field}")
    return spans[0]


def validate_component(row: dict[str, str]) -> None:
    claim = one_backtick(row["Component"], row, "component")
    if ":" not in claim:
        raise AssertionError(f"component in row {row!r} must be path:symbol")
    path_text, symbol = claim.rsplit(":", 1)
    path = REPO_ROOT / path_text
    if not path.is_file():
        raise AssertionError(f"component path does not exist in row {row!r}: {path_text}")
    if not symbol or symbol not in path.read_text(encoding="utf-8"):
        raise AssertionError(f"component symbol does not exist in row {row!r}: {symbol}")


def validate_test_reference(row: dict[str, str]) -> None:
    reference = one_backtick(row["Test"], row, "test")
    match = re.fullmatch(r"(tests/[\w/]+\.py)::(\w+)\.(test_\w+)", reference)
    if not match:
        raise AssertionError(f"malformed test reference in row {row!r}: {reference}")
    path, class_name, method_name = match.groups()
    module = importlib.import_module(path[:-3].replace("/", "."))
    test_class = getattr(module, class_name, None)
    method = getattr(test_class, method_name, None) if test_class else None
    if not isinstance(test_class, type) or not callable(method):
        raise AssertionError(f"test method does not resolve in row {row!r}: {reference}")


def validate_enforcement_class(row: dict[str, str]) -> None:
    if row["Class"] not in ENFORCEMENT_CLASSES:
        raise AssertionError(f"unknown enforcement class in row {row!r}: {row['Class']}")


def requires_tested(index: int, tier: str) -> bool:
    """Whether a checklist cell must name tested enforcement, not a gap."""
    if index == 0 or (index, tier) == (5, SIDE_CHANNEL_HEADER[-1]):
        return True
    return index in (1, 2, 4, 5) and tier != SIDE_CHANNEL_HEADER[-1]


def validate_side_channel_cell(cell: str, *, require_test: bool = False) -> bool:
    """Resolve every claim and return whether the cell declares a gap."""
    if re.search(r"\buntested\b", cell, re.IGNORECASE):
        raise AssertionError("untested side-channel cell is forbidden")
    if cell == "not enforced":
        if require_test:
            raise AssertionError("side-channel cell requires tested enforcement")
        return True
    spans = BACKTICK_SPAN.findall(cell)
    components = [span for span in spans if span.startswith("agentos/")]
    tests = [span for span in spans if span.startswith("tests/")]
    if len(components) != 1 or len(tests) != 1 or len(spans) != 2:
        raise AssertionError("cell needs a component and test, or not enforced label")
    validate_component({"Component": f"`{components[0]}`"})
    validate_test_reference({"Test": f"`{tests[0]}`"})
    return False


def validate_side_channel_checklist(doc: str) -> None:
    rows = table_rows(section(doc, "Side-channel checklist"), SIDE_CHANNEL_HEADER)
    names = [re.sub(r" \(RR-\d{3}(?:, RR-\d{3})*\)$", "", row["Side channel"])
             for row in rows]
    if tuple(names) != SIDE_CHANNELS:
        raise AssertionError("side-channel row names or order drift")
    risks = table_rows(section(doc, "Residual risks"), ("ID", "Phase", "Risk", "Why accepted"))
    well_formed = {row["ID"] for row in risks
                   if re.fullmatch(r"RR-\d{3}", row["ID"]) and all(row.values())}
    for index, row in enumerate(rows):
        # Validate every cell even when an earlier cell already declares a gap.
        gaps = [validate_side_channel_cell(row[tier], require_test=requires_tested(index, tier))
                for tier in SIDE_CHANNEL_HEADER[1:]]
        if index == 5:
            cell = row[SIDE_CHANNEL_HEADER[-1]]
            citations = BACKTICK_SPAN.findall(cell)
            expected = (
                "`agentos/runner/hermes.py:isolated_hermes_home` — "
                "`tests/test_hermes.py::HermesMcpIsolationTest."
                "test_launch_sees_no_mcp_servers_despite_poisoned_selectors` — "
                + HERMES_MCP_PROOF)
            if len(citations) != 2 or cell != expected:
                raise AssertionError("Hermes MCP proof must distinguish launch inputs from real-loader proof")
        references = set(re.findall(r"\bRR-\d{3}\b", " ".join(row.values())))
        if any(gaps) and not references:
            raise AssertionError("side-channel gap row needs an RR ID")
        if not references <= well_formed:
            raise AssertionError("side-channel RR ID needs a well-formed residual-risk row")


def normalized_writable_root(path: Path, *, home: Path | None = None) -> str:
    """Render adapter paths without embedding the machine-specific home."""
    home = Path.home() if home is None else home
    try:
        relative = path.relative_to(home)
    except ValueError:
        return path.as_posix()
    return "~" if not relative.parts else f"~/{relative.as_posix()}"


class ThreatModelGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = DOC_PATH.read_text(encoding="utf-8")

    def enforcement_rows(self):
        return table_rows(section(self.doc, "Enforcement mapping"),
                          ("Mechanism", "Class", "Component", "Test"))

    def test_enforcement_rows_resolve(self):
        rows = self.enforcement_rows()
        self.assertGreater(rows.__len__(), 0)
        for row in rows:
            with self.subTest(row=row):
                validate_enforcement_class(row)
                validate_component(row)
                validate_test_reference(row)

    def test_side_channel_checklist_resolves(self):
        validate_side_channel_checklist(self.doc)

    def test_side_channel_gap_regressions_are_rejected(self):
        rows = table_rows(section(self.doc, "Side-channel checklist"), SIDE_CHANNEL_HEADER)
        required = 0
        for index, row in enumerate(rows):
            original = "| " + " | ".join(row.values()) + " |"
            self.assertIn(original, self.doc)
            for tier in SIDE_CHANNEL_HEADER[1:]:
                enforced = requires_tested(index, tier)
                required += enforced
                for replacement in ("untested", row[tier] + " — UNTESTED",
                                    *(("not enforced",) if enforced else ())):
                    changed = dict(row, **{tier: replacement})
                    mutated = self.doc.replace(original, "| " + " | ".join(changed.values()) + " |", 1)
                    with self.subTest(row=index, tier=tier, replacement=replacement):
                        with self.assertRaisesRegex(AssertionError, "untested|requires tested"):
                            validate_side_channel_checklist(mutated)
        self.assertEqual(required, 22)

    def test_hermes_mcp_cell_rejects_gap_regressions(self):
        rows = table_rows(section(self.doc, "Side-channel checklist"), SIDE_CHANNEL_HEADER)
        row = rows[SIDE_CHANNELS.index("mutable tool descriptors and tool results")]
        cell = row[SIDE_CHANNEL_HEADER[-1]]
        self.assertEqual(BACKTICK_SPAN.findall(cell), [
            "agentos/runner/hermes.py:isolated_hermes_home",
            "tests/test_hermes.py::HermesMcpIsolationTest."
            "test_launch_sees_no_mcp_servers_despite_poisoned_selectors"])
        original = "| " + " | ".join(row.values()) + " |"
        for replacement in ("not enforced", "untested", cell + " — untested"):
            changed = "| " + " | ".join(dict(row, **{SIDE_CHANNEL_HEADER[-1]: replacement})
                                        .values()) + " |"
            with self.subTest(replacement=replacement), \
                    self.assertRaisesRegex(AssertionError, "untested|requires tested"):
                validate_side_channel_checklist(self.doc.replace(original, changed, 1))

    def test_hermes_mcp_cell_rejects_overclaiming(self):
        for replacement in ("real-loader proof", "no MCP servers can ever be loaded",
                            "runtime descriptors and tool results are authenticated",
                            HERMES_MCP_PROOF.replace("real loader was not exercised here", "real loader passed"),
                            HERMES_MCP_PROOF + "; full MCP containment proved"):
            with self.subTest(replacement=replacement), \
                    self.assertRaisesRegex(AssertionError, "distinguish launch inputs"):
                validate_side_channel_checklist(self.doc.replace(HERMES_MCP_PROOF, replacement, 1))

    def test_hermes_rr025_residual_risk_preserves_proof_limits(self):
        rows = table_rows(section(self.doc, "Residual risks"), ("ID", "Phase", "Risk", "Why accepted"))
        row = next(row for row in rows if row["ID"] == "RR-025")
        for phrase in ("Hermes has launch-input proof", "real loader was not exercised here",
                       "real-loader proof required when available",
                       "runtime descriptor pinning and tool-result authentication remain open"):
            self.assertIn(phrase, row["Why accepted"])

    def test_side_channel_unlabeled_cell_is_rejected(self):
        changed = self.doc.replace("| not enforced |", "| unspecified |", 1)
        with self.assertRaisesRegex(AssertionError, "label"):
            validate_side_channel_checklist(changed)

    def test_side_channel_gap_without_rr_id_is_rejected(self):
        changed = self.doc.replace(" (RR-023)", "", 1)
        with self.assertRaisesRegex(AssertionError, "gap row needs an RR ID"):
            validate_side_channel_checklist(changed)

    def test_side_channel_drift_and_unresolved_claims_are_rejected(self):
        mutations = (
            ("| Side channel |", "| Channel |", "table header"),
            (SIDE_CHANNELS[0], "other channel", "row names"),
            ("(RR-020)", "(RR-999)", "well-formed residual-risk row"),
            ("agentos/runner/sandbox.py:build_profile`",
             "agentos/missing.py:build_profile`", "component path"),
            ("agentos/runner/sandbox.py:build_profile`",
             "agentos/runner/sandbox.py:missing_symbol_987`", "component symbol"),
            ("tests/test_adapters.py::CodexAdapterTest.test_network_posture_toggles",
             "tests/test_adapters.py::CodexAdapterTest.test_missing_987", "test method"),
        )
        checklist = section(self.doc, "Side-channel checklist")
        for old, new, error in mutations:
            self.assertIn(old, checklist)
            changed = self.doc.replace(checklist, checklist.replace(old, new, 1), 1)
            with self.subTest(replacement=new), self.assertRaisesRegex(AssertionError, error):
                validate_side_channel_checklist(changed)

    def assert_containment_matrix_matches_current_platform(self):
        rows = table_rows(section(self.doc, "Per-engine containment matrix"),
                          ("Engine", "Host write sandbox", "Extra writable roots",
                           "Network posture", "Environment exposure"))
        documented = {row["Engine"]: row for row in rows}
        self.assertEqual(set(documented), set(ENGINES))
        capability = sandbox.host_write_sandbox_capability()
        for engine, (module_name, class_name) in ENGINES.items():
            adapter = getattr(importlib.import_module(module_name), class_name)
            needs_sandbox = getattr(adapter, "needs_write_sandbox", False)
            if needs_sandbox:
                expected_sandbox = (
                    "Darwin: Seatbelt (OS-enforced); "
                    "Linux: bubblewrap after a passing self-test (OS-enforced); "
                    "otherwise: unavailable (fail-closed)"
                )
                # The name is the platform's wrapper, claimed only when enforced.
                if not capability.os_enforced:
                    self.assertEqual(capability.name, "unavailable")
                elif sys.platform == "darwin":
                    self.assertEqual(capability.name, "Seatbelt")
                else:
                    self.assertTrue(sys.platform.startswith("linux"))
                    self.assertEqual(capability.name, "bubblewrap")
                self.assertEqual(capability.required_launch_behavior, "fail-closed")
            else:
                expected_sandbox = "not requested"
            extras = getattr(adapter, "sandbox_extra_writable", ())
            expected_extras = ", ".join(normalized_writable_root(path) for path in extras) or "none"
            self.assertEqual(documented[engine]["Host write sandbox"], expected_sandbox,
                             f"{engine} needs_write_sandbox drift")
            self.assertEqual(documented[engine]["Extra writable roots"], expected_extras,
                             f"{engine} sandbox_extra_writable drift")

    def test_containment_matrix_matches_adapter_declarations(self):
        # This gate checks declarations; runtime probes belong to sandbox tests.
        with mock.patch("agentos.runner.linux_sandbox.probe", return_value=(False, "not probed")):
            self.assert_containment_matrix_matches_current_platform()

    def test_containment_matrix_matches_simulated_darwin_and_linux(self):
        from agentos.runner import linux_sandbox
        self.addCleanup(linux_sandbox.probe.cache_clear)
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform), \
                    mock.patch.object(linux_sandbox, "probe", return_value=(False, "not probed")):
                self.assert_containment_matrix_matches_current_platform()
        for platform, verdict in (("linux", (True, "")), ("linux", (False, "bubblewrap missing")),
                                  ("freebsd14", (False, ""))):
            with self.subTest(platform=platform, verdict=verdict), \
                    mock.patch.object(sys, "platform", platform), \
                    mock.patch.object(linux_sandbox, "probe", return_value=verdict):
                self.assert_containment_matrix_matches_current_platform()

    def test_writable_root_normalization_is_home_independent(self):
        home = Path("/arbitrary/ci/home")
        self.assertEqual(
            normalized_writable_root(home / ".grok", home=home), "~/.grok"
        )

    def test_residual_risks_are_well_formed_and_references_resolve(self):
        rows = table_rows(section(self.doc, "Residual risks"),
                          ("ID", "Phase", "Risk", "Why accepted"))
        ids = [row["ID"] for row in rows]
        self.assertEqual(len(ids), len(set(ids)), "residual-risk IDs must be unique")
        for row in rows:
            self.assertRegex(row["ID"], r"^RR-\d{3}$")
            self.assertTrue(row["Phase"].strip())
            self.assertTrue(row["Risk"].strip())
            self.assertTrue(row["Why accepted"].strip())
        referenced = set(re.findall(r"\bRR-\d{3}\b", self.doc))
        self.assertEqual(referenced, set(ids), "residual-risk references/table IDs drift")

    def test_nonexistent_component_path_is_rejected(self):
        row = {"Component": "`agentos/nope.py:thing`"}
        with self.assertRaisesRegex(AssertionError, "component path"):
            validate_component(row)

    def test_nonexistent_component_symbol_is_rejected(self):
        row = {"Component": "`agentos/service.py:no_such_symbol_987`"}
        with self.assertRaisesRegex(AssertionError, "component symbol"):
            validate_component(row)

    def test_nonexistent_test_method_is_rejected(self):
        row = {"Test": "`tests/test_sandbox.py::BuildProfileTest.test_no_such_method`"}
        with self.assertRaisesRegex(AssertionError, "test method"):
            validate_test_reference(row)

    def test_unknown_enforcement_class_is_rejected(self):
        row = {"Class": "mostly-enforced"}
        with self.assertRaisesRegex(AssertionError, "unknown enforcement class"):
            validate_enforcement_class(row)


if __name__ == "__main__":
    unittest.main()
