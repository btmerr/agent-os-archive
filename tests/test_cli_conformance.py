"""Static conformance: adapter long flags ⊆ vendored CLI help.

Turns the 2026-07-30 resume-argv failure class into a gate failure. Every
long flag (`--…`) emitted by the codex / grok / kimi argv builders must
appear verbatim in the corresponding corpus/clis/*.md body (the verbatim
`--help` text vendored by tools/vendor_cli_docs.py).

Tests call CLI entry points in process and use a disposable native state root
for configured report fixtures. They never invoke a provider CLI or ssh.

Known mismatches (none at landing): if a flag is discovered absent from
vendored help, xfail-document the exact flag here and do NOT rewrite the
adapter in this mission's scope.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.factories import NativeGraphCase

ROOT = Path(__file__).resolve().parents[1]
CLIS = ROOT / "corpus" / "clis"

# Long-flag tokens the adapters emit. Extracted by calling pure build_argv /
# codex_isolation_argv with fixed fake executables — no PATH, no subprocess.
_LONG_FLAG = re.compile(r"^--[A-Za-z0-9][A-Za-z0-9_-]*$")


def _load_vendor_module():
    """Load tools/vendor_cli_docs.py without installing the package path."""
    path = ROOT / "tools" / "vendor_cli_docs.py"
    spec = importlib.util.spec_from_file_location("vendor_cli_docs", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # Ensure a stable module identity if reloaded across tests.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _long_flags(argv: list[str]) -> set[str]:
    """Return long option tokens from an argv list (ignore values / shorts)."""
    flags: set[str] = set()
    for item in argv:
        if not isinstance(item, str):
            continue
        # Support both `--flag` and `--flag=value` forms.
        if item.startswith("--"):
            token = item.split("=", 1)[0]
            if _LONG_FLAG.match(token):
                flags.add(token)
    return flags


def _vendored_help(name: str) -> str:
    path = CLIS / f"{name}.md"
    if not path.is_file():
        raise FileNotFoundError(f"missing vendored CLI help: {path}")
    return path.read_text(encoding="utf-8")


def _assert_flags_in_help(
    test: unittest.TestCase,
    *,
    engine: str,
    flags: set[str],
    help_text: str,
) -> None:
    missing = sorted(flag for flag in flags if flag not in help_text)
    test.assertEqual(
        missing,
        [],
        f"{engine} adapter emits long flags absent from corpus/clis/{engine}.md: "
        f"{missing}. Refresh with `python3 tools/vendor_cli_docs.py` or "
        f"xfail-document a known CLI mismatch in this test's docstring.",
    )


class AdapterFlagConformanceTest(unittest.TestCase):
    """Every adapter long flag appears in the matching vendored help body."""

    def test_codex_argv_flags_are_documented(self):
        from agentos.runner.codex import CodexAdapter, codex_isolation_argv

        adapter = CodexAdapter(executable=Path("/tmp/fake/codex"))
        worktree = Path("/tmp/wt/conformance")
        flags: set[str] = set()
        flags |= _long_flags(list(codex_isolation_argv(
            sandbox="workspace-write", network=False, ephemeral=True,
        )))
        flags |= _long_flags(list(codex_isolation_argv(
            sandbox="workspace-write", network=True, ephemeral=False,
        )))
        flags |= _long_flags(adapter.build_argv(
            worktree=worktree, model="gpt-5.6", network=False,
            effort="medium", execution_mode="fresh",
        ))
        flags |= _long_flags(adapter.build_argv(
            worktree=worktree, model="gpt-5.6", network=True,
            effort="high", execution_mode="resumed",
            session_id="abcdEFGH01234567",
        ))
        # Sanity: the isolation contract and resume lane must contribute.
        self.assertIn("--sandbox", flags)
        self.assertIn("--ignore-user-config", flags)
        self.assertIn("--json", flags)
        self.assertIn("--model", flags)
        _assert_flags_in_help(
            self, engine="codex", flags=flags, help_text=_vendored_help("codex"),
        )

    def test_grok_headless_argv_flags_are_documented(self):
        from agentos.runner.grok import GrokAdapter
        from tests.test_executor_scratch_state import _make_executable

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        adapter = GrokAdapter(executable=_make_executable(root / "grok"))
        worktree = Path("/tmp/wt/conformance")
        flags: set[str] = set()
        flags |= _long_flags(adapter.build_argv(
            worktree=worktree, model="grok-4.5", network=False,
            prompt_path=Path("/tmp/prompt.md"),
        ))
        flags |= _long_flags(adapter.build_argv(
            worktree=worktree, model="grok-4.5", network=True,
            prompt_path=None,
        ))
        self.assertIn("--output-format", flags)
        self.assertIn("--permission-mode", flags)
        self.assertIn("--disable-web-search", flags)
        self.assertIn("--prompt-file", flags)
        _assert_flags_in_help(
            self, engine="grok", flags=flags, help_text=_vendored_help("grok"),
        )

    def test_kimi_run_argv_flags_are_documented(self):
        from agentos.runner.kimi import KimiAdapter

        adapter = KimiAdapter(executable=Path("/tmp/fake/kimi"))
        worktree = Path("/tmp/wt/conformance")
        flags = _long_flags(adapter.build_argv(
            worktree=worktree, model="kimi-code/k3", network=False,
            prompt_path=None,
        ))
        self.assertIn("--output-format", flags)
        self.assertIn("--add-dir", flags)
        _assert_flags_in_help(
            self, engine="kimi", flags=flags, help_text=_vendored_help("kimi"),
        )

    def test_muse_argv_flags_are_documented(self):
        from agentos.runner.muse import MuseAdapter

        adapter = MuseAdapter(executable=Path("/tmp/fake/muse"))
        worktree = Path("/tmp/wt/conformance")
        flags = _long_flags(adapter.build_argv(
            worktree=worktree, model="muse-spark-1.2",
            prompt_path=Path("/tmp/prompt.md"),
        ))
        self.assertIn("--json", flags)
        self.assertIn("--model", flags)
        self.assertIn("--prompt-file", flags)
        _assert_flags_in_help(
            self, engine="muse", flags=flags, help_text=_vendored_help("muse"),
        )

    def test_opencode_argv_flags_are_documented(self):
        from agentos.runner.opencode import OPENCODE_DEFAULT_MODEL, OpenCodeAdapter

        adapter = OpenCodeAdapter(executable=Path("/usr/bin/true"))
        worktree = Path("/tmp/wt/conformance")
        flags = _long_flags(adapter.build_argv(
            worktree=worktree, model=OPENCODE_DEFAULT_MODEL,
            network=False,
        ))
        flags |= _long_flags(adapter.build_argv(
            worktree=worktree, model=OPENCODE_DEFAULT_MODEL,
            network=True,
        ))
        self.assertIn("--pure", flags)
        self.assertIn("--format", flags)
        self.assertIn("--thinking", flags)
        self.assertIn("--auto", flags)
        self.assertIn("--agent", flags)
        self.assertIn("--dir", flags)
        self.assertIn("--model", flags)
        _assert_flags_in_help(
            self, engine="opencode", flags=flags,
            help_text=_vendored_help("opencode"),
        )

    def test_module_is_subprocess_free(self):
        """Contained verification cannot spawn; this file must not import it."""
        source = Path(__file__).read_text(encoding="utf-8")
        self.assertNotRegex(
            source,
            r"(?m)^\s*(import subprocess|from subprocess import)\b",
            "test_cli_conformance must not import subprocess",
        )


class VendorHostsSkewTest(unittest.TestCase):
    """--hosts skew report uses an injectable runner (never real ssh in tests)."""

    def setUp(self):
        self.vendor = _load_vendor_module()

    def test_version_skew_table_with_stubbed_runner(self):
        calls: list[tuple[str, ...]] = []

        def runner(argv):
            calls.append(tuple(argv))
            # Local codex is older than jamburgr — the motivating skew case.
            if argv[0] == "ssh":
                host = argv[1]
                binary = argv[3] if len(argv) > 3 else "tool"
                if binary == "codex":
                    return (
                        "codex-cli 0.145.0"
                        if host == "jamburgr"
                        else f"codex-cli 0.144.5 ({host})"
                    )
                return f"{binary} remote-on-{host}"
            binary = Path(argv[0]).name
            if binary == "codex":
                return "codex-cli 0.144.5"
            return f"{binary} local-1.0"

        table = self.vendor.version_skew_table(
            ["jammy", "jamburgr"],
            binaries={"codex": "codex", "grok": "/Users/x/.grok/bin/grok"},
            runner=runner,
        )
        self.assertIn("CLI version skew", table)
        self.assertIn("local", table)
        self.assertIn("jammy", table)
        self.assertIn("jamburgr", table)
        self.assertIn("codex-cli 0.144.5", table)
        self.assertIn("codex-cli 0.145.0", table)
        self.assertIn("skew detected", table)
        # Remote probes go through ssh + basename (not absolute local paths).
        self.assertTrue(any(
            c[0] == "ssh" and c[1] == "jamburgr" and "codex" in c
            for c in calls
        ))
        self.assertTrue(any(
            c[0] == "ssh" and "grok" in c and "/Users/" not in " ".join(c)
            for c in calls
        ))

    def test_probe_version_reports_runner_errors(self):
        def runner(argv):
            raise RuntimeError("ssh refused")

        text = self.vendor.probe_version(
            "codex", host="offline", runner=runner,
        )
        self.assertIn("probe failed", text)
        self.assertIn("ssh refused", text)

    def test_main_hosts_appends_table_without_writing_under_check(self):
        """--check --hosts still prints the skew table; runner is stubbed."""
        import io
        from contextlib import redirect_stdout

        def runner(argv):
            return "tool 1.0"

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.vendor.main(
                ["--check", "--hosts", "jammy"],
                runner=runner,
            )
        # --check may return 0 (current) or 3 (drift) depending on host
        # environment; either is fine — we only assert the table lands.
        self.assertIn(code, (0, 3))
        out = buf.getvalue()
        self.assertIn("CLI version skew", out)
        self.assertIn("jammy", out)

    def test_empty_hosts_message(self):
        self.assertIn(
            "no hosts",
            self.vendor.version_skew_table([], runner=lambda argv: ""),
        )


class OpenCodeCLIResolutionTest(unittest.TestCase):
    """AGENTOS_OPENCODE_BIN overrides candidate discovery; non-Homebrew paths work."""

    @classmethod
    def setUpClass(cls):
        cls.vendor = _load_vendor_module()

    def test_env_bin_overrides_opencode_resolution(self):
        candidate = "/custom/path/opencode"
        with mock.patch.dict(os.environ, {"AGENTOS_OPENCODE_BIN": candidate}):
            binary, source = self.vendor.resolve_binary(
                "opencode", "opencode", existing_text=None,
            )
        self.assertEqual(binary, candidate)
        self.assertEqual(source, "env")

    def test_non_homebrew_opencode_candidate_is_shared_by_capture_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = str(Path(tmp) / "opencode-custom")
            with mock.patch.object(
                self.vendor, "opencode_candidate_paths",
                return_value=(Path(candidate),),
            ):
                Path(candidate).touch()
                commands = self.vendor.tool_commands()
                binaries = self.vendor.version_binaries()
            resolved = Path(candidate).resolve().as_posix()
            self.assertEqual(commands["opencode"][0][0], resolved)
            self.assertEqual(binaries["opencode"], resolved)

    def test_opencode_uses_same_resolver_contract_as_other_engines(self):
        self.assertTrue(hasattr(self.vendor, "resolve_binary"))
        self.assertTrue(hasattr(self.vendor, "env_bin_key"))
        key = self.vendor.env_bin_key("opencode")
        self.assertEqual(key, "AGENTOS_OPENCODE_BIN")

    def test_recorded_opencode_binary_precedes_adapter_candidate(self):
        recorded = "/recorded/opencode"
        existing = f"---\nbinary: {recorded}\n---\n"
        with mock.patch.object(
            self.vendor, "opencode_candidate_paths",
            return_value=(Path("/candidate/opencode"),),
        ):
            binary, source = self.vendor.resolve_binary(
                "opencode", "opencode", existing_text=existing,
            )
        self.assertEqual(binary, recorded)
        self.assertEqual(source, "recorded")

    def test_tool_commands_env_bin_replaces_opencode_argv(self):
        candidate = "/my/opencode"
        with mock.patch.dict(os.environ, {"AGENTOS_OPENCODE_BIN": candidate}):
            commands = self.vendor.tool_commands()
        surfaces = commands.get("opencode")
        self.assertIsNotNone(surfaces)
        for argv in surfaces:
            self.assertTrue(argv[0].startswith(candidate))

    def test_version_binaries_opencode_honors_env_override(self):
        candidate = "/custom/version/opencode"
        with mock.patch.dict(os.environ, {"AGENTOS_OPENCODE_BIN": candidate}):
            bins = self.vendor.version_binaries()
        self.assertEqual(bins["opencode"], candidate)


class NativeReportRequirementTest(unittest.TestCase):
    """Report entry points refuse retired live state roots without creating files."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.root)}))
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)

    def test_live_entry_points_do_not_name_the_retired_graph(self):
        for relative in ("agentos/cli.py", "agentos/paths.py",
                         "tools/brain_eval.py", "tools/verify_kimi_live.py"):
            source = (ROOT / relative).read_text(encoding="utf-8")
            for retired in ("graph_db_path", "graph.sqlite3"):
                with self.subTest(path=relative, retired=retired):
                    self.assertNotIn(retired, source)

    def test_report_commands_require_native_configuration(self):
        import io
        import json
        from contextlib import redirect_stderr, redirect_stdout
        from agentos import cli

        commands = (
            ["scoreboard"], ["impact", "missing"],
            ["diff", "missing", "--against", "other"],
            ["audit", "trust"],
            ["audit", "package", "missing", "--out", str(self.root / "package")],
            ["audit", "search", "missing.json", "term"],
            ["procedure", "propose", "missing", "--out", str(self.root / "proposal.json")],
            ["procedure", "review", "missing", "proposal.json"],
            ["procedure", "check", "proposal.json", "--repo", str(self.root)],
            ["procedure", "replay", "proposal.json", "--repo", str(self.root),
             "--out", str(self.root / "evaluation.json")],
            ["procedure", "approve", "proposal.json", "--evaluation", "evaluation.json"],
            ["evidence", "missing"], ["replay", "missing"],
        )
        for argv in commands:
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(argv)
                self.assertEqual((code, out.getvalue()), (2, ""))
                self.assertEqual(json.loads(err.getvalue()), {
                    "ok": False, "error": "storage.native_runtime_unavailable"})
                self.assertFalse((self.root / "graph.sqlite3").exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_brain_eval_defaults_to_state_root_and_refuses_missing_configuration(self):
        from agentos.storage.database import StorageError
        from tests.test_brain_eval import load_tool

        tool = load_tool()
        with mock.patch.object(tool, "state_root", return_value=self.root) as selected:
            with self.assertRaisesRegex(StorageError, f"brain_eval.native_graph_required:{self.root}"):
                tool._native_graph(None)
        selected.assert_called_once_with()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_kimi_inspection_defaults_to_state_root_and_refuses_missing_configuration(self):
        from tools import verify_kimi_live as tool

        with mock.patch.object(tool, "state_root", return_value=self.root) as selected:
            report = tool.inspect("missing")
        selected.assert_called_once_with()
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"], [f"report_graph.native_graph_required:{self.root}"])
        self.assertEqual(list(self.root.iterdir()), [])


class UnknownNodeResponseTest(NativeGraphCase):
    """An unknown id answers with the archive pointer, not a traceback."""

    def setUp(self):
        super().setUp()
        self.configure_native_state()

    def _run(self, argv, *, target):
        import io
        from contextlib import nullcontext
        from agentos import cli
        from agentos.graph import GraphError

        stdout = io.StringIO()
        with (
            mock.patch("agentos.report_graph.open_report_graph",
                       return_value=nullcontext(object())),
            mock.patch.object(cli, "canonical_mission_rows", return_value=[]),
            mock.patch(target, side_effect=GraphError(
                "graph.node_not_found", argv[-1])),
            mock.patch("sys.stdout", stdout),
        ):
            code = cli.main(argv)
        return code, stdout.getvalue()

    def _assert_archive_pointer(self, code, output):
        import json

        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertEqual(payload["error"], "graph.node_not_found")
        self.assertIn("<state-root>/archive/", payload["detail"])
        self.assertNotIn("tools/epoch.py", output)

    def test_impact_unknown_node_points_to_archive(self):
        code, output = self._run(
            ["impact", "artifact-archived"],
            target="agentos.impact.artifact_impact")
        self._assert_archive_pointer(code, output)

    def test_evidence_unknown_mission_points_to_archive(self):
        code, output = self._run(
            ["evidence", "mission-archived"],
            target="agentos.evidence.evidence_pack")
        self._assert_archive_pointer(code, output)


class OpenCodeGLM53SuccessorPromiseTest(unittest.TestCase):
    """No opencode/glm-5.3 successor promise remains in the four named files."""

    _GLM53_PATTERNS = (
        "opencode/glm-5.3",
        "glm-5.3",
    )

    _SCOPE_FILES = (
        "agentos/routing_policy.json",
        "agentos/runner/opencode.py",
        "docs/COST_MODEL.md",
        "corpus/notes/opencode-onboarding.md",
    )

    def test_no_glm53_successor_promise_in_named_files(self):
        for relpath in self._SCOPE_FILES:
            path = ROOT / relpath
            self.assertTrue(path.is_file(), f"missing scope file: {path}")
            text = path.read_text(encoding="utf-8")
            for pattern in self._GLM53_PATTERNS:
                self.assertNotIn(
                    pattern, text,
                    f"{relpath} still contains '{pattern}'",
                )


if __name__ == "__main__":
    unittest.main()
