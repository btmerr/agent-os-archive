"""Hermetic (and env-gated real-binary) tests for tools/slopfix.py."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SLOPFIX = ROOT / "tools" / "slopfix.py"
RULES_DIR = ROOT / "tools" / "slop-rules"
FIXTURES = RULES_DIR / "fixtures"

TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import slopfix as slopfix_module  # noqa: E402

# All rule ids slopcheck reports as advisory findings (unchanged by this
# split — slopcheck's own AST detection does not read these YAMLs at all).
EXPECTED_RULE_IDS = frozenset({
    "identity-comprehension",
    "boolean-return-ladder",
    "assign-then-return",
    "compare-to-bool-literal",
    "len-zero-check",
})

# Subset slopfix actually rewrites automatically — semantics-safe only.
AUTOFIX_RULE_IDS = slopfix_module.AUTOFIX_RULE_IDS

# Reported by slopcheck but never auto-applied by slopfix; manual cleanup.
ADVISORY_ONLY_RULE_IDS = EXPECTED_RULE_IDS - AUTOFIX_RULE_IDS


def _run(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd or ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], cwd=repo)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "slopfix-test@example.com")
    _git(repo, "config", "user.name", "slopfix-test")
    # Quiet "master/main" ambiguity across git versions.
    _git(repo, "checkout", "-b", "main")


def _commit_all(repo: Path, message: str = "init") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message, "--allow-empty")


def _parse_rule_ids(path: Path) -> list[str]:
    """Pull top-level `id:` values from a (possibly multi-doc) rule YAML.

    Minimal parser: no pyyaml dependency. Documents are separated by `---`.
    """
    ids: list[str] = []
    for doc in path.read_text(encoding="utf-8").split("\n---"):
        for line in doc.splitlines():
            stripped = line.strip()
            if stripped.startswith("id:"):
                value = stripped[len("id:"):].strip().strip("\"'")
                if value:
                    ids.append(value)
                break
    return ids


class RuleYamlTests(unittest.TestCase):
    def test_rule_files_exist_and_name_only_five_ids(self) -> None:
        yamls = sorted(RULES_DIR.glob("*.yml"))
        self.assertTrue(yamls, "expected rule YAML files under tools/slop-rules/")
        seen: set[str] = set()
        for path in yamls:
            ids = _parse_rule_ids(path)
            self.assertTrue(ids, f"{path.name} has no id fields")
            for rule_id in ids:
                self.assertIn(
                    rule_id,
                    EXPECTED_RULE_IDS,
                    f"{path.name} declares unexpected id {rule_id!r}",
                )
                seen.add(rule_id)
        self.assertEqual(seen, EXPECTED_RULE_IDS)

    def test_each_rule_has_fixture_pair(self) -> None:
        for rule_id in sorted(EXPECTED_RULE_IDS):
            src = FIXTURES / f"{rule_id}.in.py"
            expected = FIXTURES / f"{rule_id}.out.py"
            self.assertTrue(src.is_file(), f"missing {src}")
            self.assertTrue(expected.is_file(), f"missing {expected}")

    def test_autofix_selection_is_exactly_the_approved_three(self) -> None:
        picked = {p.stem for p in slopfix_module._rule_files()}
        self.assertEqual(picked, AUTOFIX_RULE_IDS)
        self.assertEqual(AUTOFIX_RULE_IDS, {
            "boolean-return-ladder",
            "identity-comprehension",
            "assign-then-return",
        })
        self.assertEqual(ADVISORY_ONLY_RULE_IDS, {
            "compare-to-bool-literal",
            "len-zero-check",
        })
        # Advisory-only rule YAMLs still exist (slopcheck's findings and
        # manual-cleanup fix templates stay visible) — they're just excluded
        # from the autofix selection above.
        for rule_id in ADVISORY_ONLY_RULE_IDS:
            self.assertTrue(
                (RULES_DIR / f"{rule_id}.yml").is_file(),
                f"advisory-only rule YAML missing: {rule_id}",
            )


# Mirrors tools/slop-rules/boolean-return-ladder.yml's two fixes literally:
# the positive branch's `if $COND: return True else: return False` becomes
# `return bool($COND)`; the negative branch's inverse becomes
# `return not ($COND)`. $COND is bound here to a zero-arg callable so every
# case can also assert it runs exactly once.

def _ladder_positive_original(cond):
    if cond():
        return True
    else:
        return False


def _ladder_positive_transformed(cond):
    return bool(cond())


def _ladder_negative_original(cond):
    if cond():
        return False
    else:
        return True


def _ladder_negative_transformed(cond):
    return not (cond())


class _CallCounter:
    """Zero-arg callable standing in for $COND: counts calls, can raise."""

    def __init__(self, value=None, raises=None):
        self.calls = 0
        self._value = value
        self._raises = raises

    def __call__(self):
        self.calls += 1
        if self._raises is not None:
            raise self._raises
        return self._value


class _CustomTruthy:
    def __bool__(self) -> bool:
        return True

    def __eq__(self, other):  # pragma: no cover - should never run
        raise AssertionError("boolean-ladder rewrite must not use equality")


class _CustomFalsy:
    def __bool__(self) -> bool:
        return False

    def __eq__(self, other):  # pragma: no cover - should never run
        raise AssertionError("boolean-ladder rewrite must not use equality")


class _EqProxy:
    """Mimics libraries where `==` returns a non-bool proxy object (its own
    __bool__ decides truthiness), the way $COND can be `a == b` for custom
    types."""

    def __init__(self, truth: bool):
        self._truth = truth

    def __bool__(self) -> bool:
        return self._truth


BOOLEAN_LADDER_VALUE_CASES = (
    ("bool_true", True),
    ("bool_false", False),
    ("int_nonzero", 7),
    ("int_zero", 0),
    ("container_nonempty", [1, 2, 3]),
    ("container_empty", []),
    ("custom_truthy", _CustomTruthy()),
    ("custom_falsy", _CustomFalsy()),
    ("custom_eq_result_true", _EqProxy(True)),
    ("custom_eq_result_false", _EqProxy(False)),
)


class BooleanLadderSemanticsTests(unittest.TestCase):
    """Always-run (no ast-grep required) proof that the retained
    boolean-return-ladder autofix is semantics-safe: same value as the
    original ladder, always a real bool, $COND evaluated exactly once,
    and exceptions from $COND propagate unchanged — across booleans,
    integers, containers, and custom equality/truthiness objects."""

    def test_positive_ladder_preserves_value_type_and_call_count(self) -> None:
        for name, value in BOOLEAN_LADDER_VALUE_CASES:
            with self.subTest(case=name):
                original = _ladder_positive_original(_CallCounter(value))
                counter = _CallCounter(value)
                transformed = _ladder_positive_transformed(counter)
                self.assertEqual(transformed, original)
                self.assertIs(type(transformed), bool)
                self.assertEqual(counter.calls, 1)

    def test_negative_ladder_preserves_value_type_and_call_count(self) -> None:
        for name, value in BOOLEAN_LADDER_VALUE_CASES:
            with self.subTest(case=name):
                original = _ladder_negative_original(_CallCounter(value))
                counter = _CallCounter(value)
                transformed = _ladder_negative_transformed(counter)
                self.assertEqual(transformed, original)
                self.assertIs(type(transformed), bool)
                self.assertEqual(counter.calls, 1)

    def test_positive_ladder_propagates_exception_after_single_call(self) -> None:
        counter = _CallCounter(raises=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            _ladder_positive_transformed(counter)
        self.assertEqual(counter.calls, 1)

    def test_negative_ladder_propagates_exception_after_single_call(self) -> None:
        counter = _CallCounter(raises=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            _ladder_negative_transformed(counter)
        self.assertEqual(counter.calls, 1)


class SlopfixRefusalTests(unittest.TestCase):
    def test_refuses_with_no_paths(self) -> None:
        proc = _run([sys.executable, "-B", "-P", str(SLOPFIX)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no paths", (proc.stderr + proc.stdout).lower())

    def test_out_of_scope_modification_restores_tree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slopfix-oos-") as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            target = repo / "target.py"
            outside = repo / "outside.py"
            target.write_text("x = [v for v in values]\n", encoding="utf-8")
            outside.write_text("KEEP = 1\n", encoding="utf-8")
            _commit_all(repo)

            stub_dir = repo / "bin"
            stub_dir.mkdir()
            stub = stub_dir / "ast-grep"
            # Touch a file outside the given path, then exit 0.
            stub.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env python3
                    import pathlib, sys
                    pathlib.Path({str(outside)!r}).write_text(
                        "TOUCHED_OUT_OF_SCOPE = 1\\n", encoding="utf-8"
                    )
                    sys.exit(0)
                    """
                ),
                encoding="utf-8",
            )
            stub.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"

            before_outside = outside.read_text(encoding="utf-8")
            before_target = target.read_text(encoding="utf-8")

            proc = _run(
                [sys.executable, "-B", "-P", str(SLOPFIX), str(target)],
                cwd=repo,
                env=env,
            )
            combined = proc.stderr + proc.stdout
            self.assertNotEqual(proc.returncode, 0, combined)
            self.assertIn("out-of-scope", combined.lower())
            self.assertEqual(
                outside.read_text(encoding="utf-8"),
                before_outside,
                "out-of-scope file must be restored",
            )
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                before_target,
                "in-scope file must be restored on failure",
            )

    def test_no_improvement_restores_tree(self) -> None:
        """Stub rewrites the file without removing slop flags → restore + fail."""
        with tempfile.TemporaryDirectory(prefix="slopfix-noimp-") as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            target = repo / "target.py"
            # identity-comprehension flag; stub will only append a comment.
            original = "vals = [v for v in values]\n"
            target.write_text(original, encoding="utf-8")
            _commit_all(repo)

            stub_dir = repo / "bin"
            stub_dir.mkdir()
            stub = stub_dir / "ast-grep"
            stub.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env python3
                    import pathlib, sys
                    p = pathlib.Path({str(target)!r})
                    text = p.read_text(encoding="utf-8")
                    if "stub-touched" not in text:
                        p.write_text(text + "# stub-touched\\n", encoding="utf-8")
                    sys.exit(0)
                    """
                ),
                encoding="utf-8",
            )
            stub.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"

            proc = _run(
                [sys.executable, "-B", "-P", str(SLOPFIX), str(target)],
                cwd=repo,
                env=env,
            )
            combined = proc.stderr + proc.stdout
            self.assertNotEqual(proc.returncode, 0, combined)
            self.assertIn("did not improve", combined.lower())
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                original,
                "tree must be restored when verbosity does not improve",
            )


@unittest.skipUnless(
    os.environ.get("AGENTOS_SLOPFIX_PROOF") == "1",
    "set AGENTOS_SLOPFIX_PROOF=1 for real ast-grep fixture proof",
)
class SlopfixRealBinaryProofTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which("ast-grep") and not shutil.which("sg"):
            raise unittest.SkipTest("ast-grep binary not on PATH")

    def test_fixtures_transform_exactly_and_idempotently(self) -> None:
        for rule_id in sorted(AUTOFIX_RULE_IDS):
            with self.subTest(rule=rule_id):
                self._assert_fixture(rule_id)

    def test_advisory_only_fixtures_untouched_by_slopfix(self) -> None:
        """compare-to-bool-literal and len-zero-check stay slopcheck-only:
        their .in.py fixtures still trip slopcheck findings, but slopfix
        must never rewrite them."""
        for rule_id in sorted(ADVISORY_ONLY_RULE_IDS):
            with self.subTest(rule=rule_id):
                source = (FIXTURES / f"{rule_id}.in.py").read_text(encoding="utf-8")
                self._assert_untouched(rule_id, source)

    def test_advisory_only_rules_untouched_in_call_argument_context(self) -> None:
        """Same guarantee in a return-and-call-argument context the checked-in
        fixtures don't happen to exercise."""
        sources = {
            "compare-to-bool-literal": (
                "def f(flag):\n"
                "    return flag == True\n"
                "\n"
                "\n"
                "def g(flag):\n"
                "    return log(flag == False)\n"
            ),
            "len-zero-check": (
                "def f(xs):\n"
                "    return len(xs) == 0\n"
                "\n"
                "\n"
                "def g(xs):\n"
                "    return log(len(xs) > 0)\n"
            ),
        }
        for rule_id, source in sources.items():
            with self.subTest(rule=rule_id):
                self._assert_untouched(f"{rule_id}-callarg", source)

    def _assert_untouched(self, label: str, source: str) -> None:
        with tempfile.TemporaryDirectory(prefix=f"slopfix-advisory-{label}-") as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            target = repo / f"{label}.py"
            target.write_text(source, encoding="utf-8")
            _commit_all(repo)

            proc = _run([sys.executable, "-B", "-P", str(SLOPFIX), str(target)], cwd=repo)
            self.assertEqual(
                proc.returncode, 0,
                f"slopfix should no-op for advisory-only {label}: "
                f"{proc.stderr + proc.stdout}",
            )
            self.assertEqual(
                target.read_text(encoding="utf-8"), source,
                f"slopfix must leave advisory-only {label} byte-for-byte unchanged",
            )

    def _assert_fixture(self, rule_id: str) -> None:
        src = (FIXTURES / f"{rule_id}.in.py").read_text(encoding="utf-8")
        expected = (FIXTURES / f"{rule_id}.out.py").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix=f"slopfix-proof-{rule_id}-") as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            target = repo / f"{rule_id}.py"
            target.write_text(src, encoding="utf-8")
            _commit_all(repo)

            # First run: should rewrite toward the expected form.
            proc = _run(
                [sys.executable, "-B", "-P", str(SLOPFIX), str(target)],
                cwd=repo,
            )
            self.assertEqual(
                proc.returncode, 0,
                f"first run failed for {rule_id}: {proc.stderr + proc.stdout}",
            )
            got = target.read_text(encoding="utf-8")
            self.assertEqual(
                got, expected,
                f"fixture transform mismatch for {rule_id}",
            )

            # Second run: no-op (exit 0, content unchanged).
            proc2 = _run(
                [sys.executable, "-B", "-P", str(SLOPFIX), str(target)],
                cwd=repo,
            )
            self.assertEqual(
                proc2.returncode, 0,
                f"second run failed for {rule_id}: {proc2.stderr + proc2.stdout}",
            )
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                expected,
                f"second run mutated already-fixed input for {rule_id}",
            )


def _stub_ast_grep(stub_dir: Path, body: str) -> None:
    """Write a fake ast-grep binary at stub_dir/ast-grep. Invoked once per
    autofix rule YAML (3 times per run) — bodies must tolerate repeat
    invocation."""
    stub = stub_dir / "ast-grep"
    stub.write_text(f"#!/usr/bin/env python3\n{textwrap.dedent(body)}", encoding="utf-8")
    stub.chmod(0o755)


def _env_with_stub(stub_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    return env


def _touch_marker_stub(*targets: tuple[Path, str]) -> str:
    """Fake-ast-grep source that appends `marker` to each path's tail, once.

    Idempotent across the 5 real rule-file invocations per slopfix run.
    """
    pairs = ", ".join(f"({str(path)!r}, {marker!r})" for path, marker in targets)
    return textwrap.dedent(f"""\
        import pathlib, sys
        for path, marker in [{pairs}]:
            p = pathlib.Path(path)
            text = p.read_text(encoding="utf-8") if p.exists() else ""
            if marker not in text:
                p.write_text(text + marker + "\\n", encoding="utf-8")
        sys.exit(0)
        """)


class SlopfixTransactionTests(unittest.TestCase):
    """Rollback must restore the captured pre-run transaction, never HEAD."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="slopfix-txn-")
        self.repo = Path(self._tmp.name)
        _init_repo(self.repo)
        self.stub_dir = self.repo / "bin"
        self.stub_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_slopfix(self, *targets: Path) -> subprocess.CompletedProcess[str]:
        return _run(
            [sys.executable, "-B", "-P", str(SLOPFIX), *(str(t) for t in targets)],
            cwd=self.repo,
            env=_env_with_stub(self.stub_dir),
        )

    def _assert_rejected(self, proc: subprocess.CompletedProcess[str], *, out_of_scope: bool = False) -> None:
        combined = proc.stderr + proc.stdout
        self.assertNotEqual(proc.returncode, 0, combined)
        if out_of_scope:
            self.assertIn("out-of-scope", combined.lower())

    def test_dirty_tracked_target_restored_to_pre_run_edit_not_head(self) -> None:
        target = self.repo / "target.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        _commit_all(self.repo)
        # Uncommitted user edit before slopfix even runs.
        dirty = "vals = [v for v in values]\n# user note\n"
        target.write_text(dirty, encoding="utf-8")
        _stub_ast_grep(self.stub_dir, _touch_marker_stub((target, "# stub-touched")))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc)
        self.assertEqual(
            target.read_text(encoding="utf-8"), dirty,
            "must restore the uncommitted pre-run edit, not the HEAD content",
        )

    def test_untracked_target_survives_rollback_with_original_content(self) -> None:
        _commit_all(self.repo)  # non-empty repo, but target itself is untracked
        target = self.repo / "target.py"
        original = "vals = [v for v in values]\n"
        target.write_text(original, encoding="utf-8")
        _stub_ast_grep(self.stub_dir, _touch_marker_stub((target, "# stub-touched")))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc)
        self.assertTrue(target.is_file(), "untracked target must not be deleted on rollback")
        self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_already_dirty_outside_file_further_mutation_restored(self) -> None:
        target = self.repo / "target.py"
        outside = self.repo / "outside.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        outside.write_text("KEEP = 1\n", encoding="utf-8")
        _commit_all(self.repo)
        # outside.py is dirty (uncommitted user edit) before slopfix runs.
        outside_dirty = "KEEP = 1\nUSER_EDIT = True\n"
        outside.write_text(outside_dirty, encoding="utf-8")
        _stub_ast_grep(self.stub_dir, _touch_marker_stub((outside, "TOOL_TOUCHED = True")))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc, out_of_scope=True)
        self.assertEqual(
            outside.read_text(encoding="utf-8"), outside_dirty,
            "already-dirty outside file must restore to its pre-run (dirty) content",
        )

    def test_newly_created_outside_file_removed_without_disturbing_others(self) -> None:
        target = self.repo / "target.py"
        sibling = self.repo / "sibling.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        sibling.write_text("SIBLING = 1\n", encoding="utf-8")
        _commit_all(self.repo)
        new_path = self.repo / "created_by_tool.py"
        _stub_ast_grep(self.stub_dir, _touch_marker_stub((new_path, "NEW = 1")))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc, out_of_scope=True)
        self.assertFalse(new_path.exists(), "newly created outside file must be removed")
        self.assertEqual(sibling.read_text(encoding="utf-8"), "SIBLING = 1\n")

    def test_rename_pre_existing_dirty_outside_file_tracked_correctly(self) -> None:
        target = self.repo / "target.py"
        old_name = self.repo / "old_name.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        old_name.write_text("ORIGINAL = 1\n", encoding="utf-8")
        _commit_all(self.repo)

        new_name = self.repo / "new_name.py"
        _git(self.repo, "mv", "old_name.py", "new_name.py")
        pre_run_content = "ORIGINAL = 1\nRENAMED_EDIT = True\n"
        new_name.write_text(pre_run_content, encoding="utf-8")
        _stub_ast_grep(self.stub_dir, _touch_marker_stub((new_name, "TOOL_TOUCHED = True")))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc, out_of_scope=True)
        self.assertFalse(old_name.exists(), "renamed-away source must stay absent")
        self.assertEqual(
            new_name.read_text(encoding="utf-8"), pre_run_content,
            "renamed destination must restore to its pre-run dirty content, "
            "not the committed original or the tool's further edit",
        )

    def test_symlink_outside_scope_restored_exactly(self) -> None:
        target = self.repo / "target.py"
        real = self.repo / "real_target.py"
        link = self.repo / "outside_link.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        real.write_text("REAL = 1\n", encoding="utf-8")
        link.symlink_to("real_target.py")
        _commit_all(self.repo)
        self.assertTrue(link.is_symlink())

        _stub_ast_grep(
            self.stub_dir,
            f"""\
            import pathlib, sys
            link = pathlib.Path({str(link)!r})
            if link.is_symlink():
                link.unlink()
                link.write_text("REPLACED = 1\\n", encoding="utf-8")
            sys.exit(0)
            """,
        )

        proc = self._run_slopfix(target)
        self._assert_rejected(proc, out_of_scope=True)
        self.assertTrue(link.is_symlink(), "outside symlink must be restored as a symlink")
        self.assertEqual(os.readlink(link), "real_target.py")

    def test_executable_mode_restored_on_failure(self) -> None:
        target = self.repo / "target.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        _commit_all(self.repo)
        dirty = "vals = [v for v in values]\n# wip\n"
        target.write_text(dirty, encoding="utf-8")
        target.chmod(0o755)
        _stub_ast_grep(
            self.stub_dir,
            f"""\
            import os, pathlib, sys
            p = pathlib.Path({str(target)!r})
            text = p.read_text(encoding="utf-8")
            if "stub-touched" not in text:
                p.write_text(text + "# stub-touched\\n", encoding="utf-8")
            os.chmod(p, 0o644)
            sys.exit(0)
            """,
        )

        proc = self._run_slopfix(target)
        self._assert_rejected(proc)
        self.assertEqual(target.read_text(encoding="utf-8"), dirty)
        self.assertEqual(
            stat.S_IMODE(target.stat().st_mode), 0o755,
            "executable bit from the pre-run state must be restored",
        )

    def test_deleted_outside_file_restored_after_recreation(self) -> None:
        target = self.repo / "target.py"
        outside = self.repo / "outside.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        outside.write_text("KEEP = 1\n", encoding="utf-8")
        _commit_all(self.repo)
        outside.unlink()  # uncommitted deletion, dirty pre-run state
        self.assertFalse(outside.exists())
        _stub_ast_grep(self.stub_dir, _touch_marker_stub((outside, "RECREATED = 1")))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc, out_of_scope=True)
        self.assertFalse(
            outside.exists(),
            "the pre-run deletion must be restored, undoing the tool's recreation",
        )

    def test_quoted_and_control_character_names_survive_rollback(self) -> None:
        target = self.repo / 'weird "target".py'
        outside = self.repo / "bad\nname.py"
        target.write_text("vals = [v for v in values]\n", encoding="utf-8")
        outside.write_text("KEEP = 1\n", encoding="utf-8")
        _commit_all(self.repo)
        dirty_target = "vals = [v for v in values]\n# quoted wip\n"
        target.write_text(dirty_target, encoding="utf-8")
        dirty_outside = "KEEP = 1\nUSER_EDIT = True\n"
        outside.write_text(dirty_outside, encoding="utf-8")
        _stub_ast_grep(self.stub_dir, _touch_marker_stub(
            (target, "# stub-touched"), (outside, "TOOL_TOUCHED = True"),
        ))

        proc = self._run_slopfix(target)
        self._assert_rejected(proc)
        self.assertEqual(target.read_text(encoding="utf-8"), dirty_target)
        self.assertEqual(outside.read_text(encoding="utf-8"), dirty_outside)

    def test_directory_scope_restores_all_files_and_detects_outside_violation(self) -> None:
        subdir = self.repo / "pkg"
        subdir.mkdir()
        first = subdir / "first.py"
        second = subdir / "second.py"
        outside = self.repo / "outside.py"
        first.write_text("a = [v for v in values]\n", encoding="utf-8")
        second.write_text("b = [v for v in values]\n", encoding="utf-8")
        outside.write_text("KEEP = 1\n", encoding="utf-8")
        _commit_all(self.repo)
        first_dirty = "a = [v for v in values]\n# wip1\n"
        second_dirty = "b = [v for v in values]\n# wip2\n"
        first.write_text(first_dirty, encoding="utf-8")
        second.write_text(second_dirty, encoding="utf-8")
        _stub_ast_grep(self.stub_dir, _touch_marker_stub(
            (first, "M1"), (second, "M2"), (outside, "TOUCHED = True"),
        ))

        proc = self._run_slopfix(subdir)
        self._assert_rejected(proc, out_of_scope=True)
        self.assertEqual(first.read_text(encoding="utf-8"), first_dirty)
        self.assertEqual(second.read_text(encoding="utf-8"), second_dirty)
        self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP = 1\n")


if __name__ == "__main__":
    unittest.main()
