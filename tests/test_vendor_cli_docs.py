"""Hermetic tests for environment-independent CLI help vendoring.

Proves that regenerate and --check resolve binaries in priority order
(recorded front matter → AGENTOS_<NAME>_BIN → PATH) using fixture
executables only — never real engine CLIs and never the runner process module.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

# Fixture CLI name — not a real engine binary.
TOOL = "fixturecli"


def _load_vendor_module():
    path = ROOT / "tools" / "vendor_cli_docs.py"
    spec = importlib.util.spec_from_file_location("test_vendor_cli_docs_mod", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_fixture_cli(path: Path, *, identity: str) -> Path:
    """Create an executable that prints identity-tagged --help / --version."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f'  echo "{identity}-version 1.0"\n'
        "  exit 0\n"
        "fi\n"
        f'echo "{identity}-help output"\n',
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path.resolve()


def _scrubbed_env(path_dirs: list[Path] | None = None, **extra: str) -> dict[str, str]:
    """Minimal env: optional PATH entries, no agent/engine ambient state."""
    path = os.pathsep.join(str(p) for p in (path_dirs or []))
    env = {
        "PATH": path,
        "HOME": extra.pop("HOME", "/tmp"),
        "NO_COLOR": "1",
        "TERM": "dumb",
    }
    env.update(extra)
    return env


class VendorCliDocsResolutionTests(unittest.TestCase):
    """Regenerate / --check binary resolution with fixture executables."""

    @classmethod
    def setUpClass(cls):
        cls.vendor = _load_vendor_module()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "clis"
        self.out.mkdir()
        self.bin_x = _write_fixture_cli(self.root / "pin" / TOOL, identity="X")
        self.bin_y = _write_fixture_cli(self.root / "path" / TOOL, identity="Y")
        self.bin_z = _write_fixture_cli(self.root / "env" / TOOL, identity="Z")
        self.tools = {TOOL: [[TOOL, "--help"]]}

    def tearDown(self):
        self.tmp.cleanup()

    def _run_main(self, argv: list[str], *, env: dict[str, str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(self.vendor, "OUT", self.out),
            mock.patch.object(self.vendor, "TOOLS", self.tools),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            # shutil.which reads PATH from the environment; clear=True already
            # installed the scrubbed env on os.environ.
            code = self.vendor.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _seed_capture(self, binary: Path, *, source: str = "recorded") -> str:
        """Write a pinned capture as regenerate would, via the real runner."""
        env = _scrubbed_env()
        with (
            mock.patch.object(self.vendor, "OUT", self.out),
            mock.patch.object(self.vendor, "TOOLS", self.tools),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            text = self.vendor.render(
                TOOL,
                [[str(binary), "--help"]],
                binary_source=source,
            )
        target = self.out / f"{TOOL}.md"
        target.write_text(text, encoding="utf-8")
        return text

    def test_regenerate_prefers_recorded_binary_over_path(self):
        """Recorded binary X is re-captured even when PATH resolves Y."""
        self._seed_capture(self.bin_x, source="recorded")
        env = _scrubbed_env(path_dirs=[self.bin_y.parent])
        code, _out, _err = self._run_main([], env=env)
        self.assertEqual(code, 0)
        body = (self.out / f"{TOOL}.md").read_text(encoding="utf-8")
        self.assertIn(f"binary: {self.bin_x}", body)
        self.assertIn("binary_source: recorded", body)
        self.assertIn("X-help output", body)
        self.assertNotIn("Y-help output", body)
        self.assertIn("X-version 1.0", body)

    def test_regenerate_prefers_recorded_over_env_bin(self):
        """AGENTOS_*_BIN is lower priority than a recorded front-matter pin."""
        self._seed_capture(self.bin_x, source="recorded")
        env = _scrubbed_env(
            path_dirs=[self.bin_y.parent],
            **{f"AGENTOS_{TOOL.upper()}_BIN": str(self.bin_z)},
        )
        code, _out, _err = self._run_main([], env=env)
        self.assertEqual(code, 0)
        body = (self.out / f"{TOOL}.md").read_text(encoding="utf-8")
        self.assertIn(f"binary: {self.bin_x}", body)
        self.assertIn("binary_source: recorded", body)
        self.assertIn("X-help output", body)
        self.assertNotIn("Z-help output", body)

    def test_regenerate_without_record_falls_back_to_path(self):
        """No prior capture → PATH resolution, provenance recorded as path."""
        env = _scrubbed_env(path_dirs=[self.bin_y.parent])
        code, _out, _err = self._run_main([], env=env)
        self.assertEqual(code, 0)
        body = (self.out / f"{TOOL}.md").read_text(encoding="utf-8")
        self.assertIn(f"binary: {self.bin_y}", body)
        self.assertIn("binary_source: path", body)
        self.assertIn("Y-help output", body)

    def test_regenerate_without_record_uses_env_bin_before_path(self):
        """No pin: AGENTOS_*_BIN wins over a different PATH binary."""
        env = _scrubbed_env(
            path_dirs=[self.bin_y.parent],
            **{f"AGENTOS_{TOOL.upper()}_BIN": str(self.bin_z)},
        )
        code, _out, _err = self._run_main([], env=env)
        self.assertEqual(code, 0)
        body = (self.out / f"{TOOL}.md").read_text(encoding="utf-8")
        self.assertIn(f"binary: {self.bin_z}", body)
        self.assertIn("binary_source: env", body)
        self.assertIn("Z-help output", body)
        self.assertNotIn("Y-help output", body)

    def test_check_unchanged_pinned_capture_exits_zero_in_scrubbed_env(self):
        """--check over an unchanged pinned fixture is deterministic at exit 0."""
        self._seed_capture(self.bin_x, source="recorded")
        # Bare PATH — only the absolute recorded pin can run.
        env = _scrubbed_env(path_dirs=[])
        code, out, _err = self._run_main(["--check"], env=env)
        self.assertEqual(code, 0, msg=out)
        self.assertEqual(out, "cli docs current\n")

    def test_check_detects_genuine_drift(self):
        """--check exits nonzero when the pinned binary's help content changes."""
        self._seed_capture(self.bin_x, source="recorded")
        # Overwrite the recorded binary so --help output changes.
        _write_fixture_cli(self.bin_x, identity="DRIFTED")
        env = _scrubbed_env(path_dirs=[])
        code, out, _err = self._run_main(["--check"], env=env)
        self.assertEqual(code, 3)
        self.assertIn(f"CLI docs drifted: {TOOL}", out)

    def test_render_preserves_help_beyond_old_six_thousand_character_cap(self):
        """The authoritative capture never drops flags from a long help page."""
        help_text = "usage\n" + ("x" * 7000) + "\nFINAL_FLAG --after-cap"

        def runner(argv):
            if argv[-1] == "--version":
                return "fixture-version 1.0"
            return help_text

        document = self.vendor.render(
            TOOL, [[TOOL, "--help"]], runner=runner)

        self.assertIn(help_text, document)
        self.assertIn("FINAL_FLAG --after-cap", document)

    def test_module_is_stdlib_only_and_process_free(self):
        """vendor_cli_docs.py stays stdlib-only; this lane imports no runner."""
        source = (ROOT / "tools" / "vendor_cli_docs.py").read_text(encoding="utf-8")
        # No third-party / agentos imports.
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("import ") or stripped.startswith("from "):
                self.assertFalse(
                    stripped.startswith("import agentos")
                    or stripped.startswith("from agentos"),
                    msg=stripped,
                )
        # This test module must also stay free of the runner package.
        test_src = Path(__file__).read_text(encoding="utf-8")
        for line in test_src.splitlines():
            stripped = line.strip()
            if stripped.startswith("import ") or stripped.startswith("from "):
                self.assertNotIn("agentos.runner", stripped, msg=stripped)


class VendorCliDocsImageTests(unittest.TestCase):
    """Image captures use fake Docker responses, never Docker or engine CLIs."""

    def setUp(self):
        self.vendor = _load_vendor_module()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name) / "clis"
        self.out.mkdir()
        self.image = "worker:test-pins"
        self.calls = []
        self.absent = set()
        self.help_suffix = ""

    def runner(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        self.assertEqual(argv[:6], ["docker", "run", "--rm", "--network", "none", "--entrypoint"])
        engine = argv[6]
        self.assertEqual(argv[7], self.image)
        self.assertEqual(engine, Path(engine).name)
        if argv[8:] == ["--version"]:
            if engine in self.absent:
                raise subprocess.CalledProcessError(127, argv)
            return f"{engine} in-image 2.0"
        return f"{engine} help: {' '.join(argv[8:])}{self.help_suffix}"

    def run_main(self, argv):
        stdout = io.StringIO()
        with (
            mock.patch.object(self.vendor, "OUT", self.out),
            mock.patch.object(self.vendor, "resolve_binary", side_effect=AssertionError("host resolution")),
            contextlib.redirect_stdout(stdout),
        ):
            code = self.vendor.main(argv, runner=self.runner)
        return code, stdout.getvalue()

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.out.iterdir()}

    def test_image_captures_versions_provenance_and_every_help_surface(self):
        code, output = self.run_main(["--image", self.image])
        self.assertEqual(code, 0, output)
        for engine in ("claude", "codex", "opencode", "kimi"):
            body = (self.out / f"{engine}.md").read_text(encoding="utf-8")
            self.assertIn(f"binary_source: image {self.image}\n", body)
            self.assertIn(f"version: {engine} in-image 2.0\n", body)
            self.assertIn(f"binary: {engine}\n", body)
        expected = []
        for surfaces in self.vendor.TOOLS.values():
            engine = Path(surfaces[0][0]).name
            prefix = ["docker", "run", "--rm", "--network", "none", "--entrypoint", engine, self.image]
            expected.append(prefix + ["--version"])
            expected.extend(prefix + surface[1:] for surface in surfaces)
        self.assertEqual(self.calls, expected)

    def test_absent_engine_preserves_existing_capture(self):
        target = self.out / "claude.md"
        original = b"existing claude capture\r\nuntouched\n"
        target.write_bytes(original)
        self.absent.add("claude")
        code, output = self.run_main(["--image", self.image])
        self.assertEqual(code, 0, output)
        self.assertEqual(target.read_bytes(), original)
        self.assertIn("skipping claude", output)
        self.assertFalse(any(argv[6] == "claude" and argv[8:] != ["--version"] for argv in self.calls))

    def test_image_check_current_drift_and_missing_capture_never_write(self):
        self.assertEqual(self.run_main(["--image", self.image])[0], 0)
        for drift in (False, True):
            with self.subTest(drift=drift):
                before = self.snapshot()
                self.help_suffix = " changed" if drift else ""
                code, output = self.run_main(["--check", "--image", self.image])
                self.assertEqual(code, 3 if drift else 0, output)
                self.assertIn("CLI docs drifted: codex" if drift else "cli docs current", output)
                self.assertEqual(self.snapshot(), before)
        (self.out / "claude.md").unlink()
        self.help_suffix = ""
        before = self.snapshot()
        code, output = self.run_main(["--check", "--image", self.image])
        self.assertEqual(code, 3, output)
        self.assertIn("CLI docs drifted: claude", output)
        self.assertEqual(self.snapshot(), before)

    def test_local_refresh_and_check_skip_image_pins(self):
        self.assertEqual(self.run_main(["--image", self.image])[0], 0)
        before = self.snapshot()
        self.calls.clear()
        for argv in ([], ["--check"]):
            with (
                self.subTest(argv=argv),
                mock.patch.object(self.vendor, "tool_commands", return_value=self.vendor.TOOLS),
            ):
                code, output = self.run_main(argv)
                self.assertEqual(code, 0, output)
                self.assertNotIn("CLI docs drifted", output)
                for name in self.vendor.TOOLS:
                    self.assertIn(f"skipping {name}: image-pinned", output)
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.calls, [])

    def test_default_image_runner_strips_color_and_checks_exit_status(self):
        tools = {"claude": [["claude", "--help"]]}
        response = subprocess.CompletedProcess([], 0, "\x1b[31mimage output\x1b[0m  \n", "")
        with (
            mock.patch.object(self.vendor, "OUT", self.out),
            mock.patch.object(self.vendor, "TOOLS", tools),
            mock.patch.object(self.vendor.subprocess, "run", return_value=response) as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.vendor.main(["--image", self.image]), 0)
            self.assertTrue(all(call.kwargs["check"] for call in run.call_args_list))
            body = (self.out / "claude.md").read_text(encoding="utf-8")
            self.assertIn("version: image output\n", body)
            self.assertNotIn("\x1b", body)
            run.side_effect = subprocess.CalledProcessError(127, ["docker"])
            before = self.snapshot()
            self.assertEqual(self.vendor.main(["--image", self.image]), 0)
            self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
