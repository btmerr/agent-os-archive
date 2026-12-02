#!/usr/bin/env python3
"""Apply deterministic slop-autofix rewrite rules, then re-measure verbosity.

stdlib-only runner for a subset of the ast-grep rule pack under
tools/slop-rules/. Invoked inside deslop missions only — never by CI, the
canonical gate, or deploy gating.

Usage:
  python3 tools/slopfix.py <path> [path ...]

Requires explicit paths (files or directories). Applies only the
semantics-safe autofix rules named in AUTOFIX_RULE_IDS (currently
boolean-return-ladder, identity-comprehension, assign-then-return) via
``ast-grep scan --update-all`` restricted to those paths, re-runs
tools/slopcheck.py for a before/after verbosity comparison, and exits
nonzero without leaving changes when:

  * no paths were given
  * verbosity did not improve after a real rewrite
  * git status shows modifications outside the given paths

The remaining rule YAMLs under tools/slop-rules/ (compare-to-bool-literal,
len-zero-check) stay slopcheck-advisory only: slopcheck still flags them for
manual cleanup, but this tool never rewrites them automatically.

Before editing, every relevant path (the given scope plus whatever git
already shows as dirty or untracked repo-wide) is captured into an in-memory
transaction: exact existence, bytes or symlink target, and mode. Any
rollback — on apply failure, out-of-scope modification, or no verbosity
improvement — restores from that transaction, never from HEAD, so a file
with uncommitted user edits comes back with those edits intact rather than
reverted to the last commit.

A second run on already-fixed input is a no-op (exit 0, tree unchanged).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


TOOL_ROOT = Path(__file__).resolve().parents[1]
RULES_DIR = TOOL_ROOT / "tools" / "slop-rules"
SLOPCHECK = TOOL_ROOT / "tools" / "slopcheck.py"

# Rule IDs safe to rewrite automatically. Every id here must have exactly
# one <id>.yml file under RULES_DIR. compare-to-bool-literal and
# len-zero-check are intentionally excluded: slopcheck still reports them
# as advisory findings, but their rewrites are not semantics-preserving in
# every context, so they stay manual-cleanup only.
AUTOFIX_RULE_IDS = frozenset({
    "boolean-return-ladder",
    "identity-comprehension",
    "assign-then-return",
})


def _die(msg: str, code: int = 2) -> int:
    print(f"slopfix: {msg}", file=sys.stderr)
    return code


def _find_ast_grep() -> str | None:
    for name in ("ast-grep", "sg"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _rule_files() -> list[Path]:
    return sorted(
        p for p in RULES_DIR.glob("*.yml")
        if p.is_file() and p.stem in AUTOFIX_RULE_IDS
    )


def _resolve_paths(raw: list[str]) -> list[Path]:
    resolved: list[Path] = []
    for item in raw:
        path = Path(item)
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        else:
            path = path.resolve()
        if not path.exists():
            raise FileNotFoundError(item)
        resolved.append(path)
    return resolved


def _git(
    args: list[str],
    *,
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _git_toplevel(start: Path) -> Path | None:
    anchor = start if start.is_dir() else start.parent
    proc = _git(["rev-parse", "--show-toplevel"], cwd=anchor)
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip()).resolve()


def _rel_to(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _path_in_scope(changed_rel: str, git_root: Path, scopes: list[Path]) -> bool:
    abs_changed = (git_root / changed_rel).resolve()
    for scope in scopes:
        scope_r = scope.resolve()
        if abs_changed == scope_r:
            return True
        try:
            abs_changed.relative_to(scope_r)
            return True
        except ValueError:
            continue
    return False


# --- NUL-delimited git status -------------------------------------------
#
# ``git status --porcelain=v1 -z`` terminates every field with NUL instead
# of quoting/escaping names, so paths with spaces, quotes, newlines, or
# other control characters come through byte-exact with no ambiguity. Rename
# and copy records emit two fields — new path, then old path — with no
# " -> " separator to split on.

def _parse_status_z(raw: bytes) -> list[tuple[str, str, str | None]]:
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    records: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(fields):
        field = fields[i]
        code = field[:2].decode("utf-8", "surrogateescape")
        path = field[3:].decode("utf-8", "surrogateescape")
        i += 1
        orig = None
        if code[0] in ("R", "C"):
            orig = fields[i].decode("utf-8", "surrogateescape")
            i += 1
        records.append((code, path, orig))
    return records


def _git_status_records(git_root: Path) -> list[tuple[str, str, str | None]]:
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "-uall"],
        cwd=str(git_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git status failed: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return _parse_status_z(proc.stdout)


def _status_rels(records: list[tuple[str, str, str | None]]) -> set[str]:
    rels: set[str] = set()
    for _code, path, orig in records:
        rels.add(path)
        if orig:
            rels.add(orig)
    return rels


# --- Path transaction: exact pre-run state, never HEAD -------------------

@dataclass(frozen=True)
class _PathState:
    exists: bool
    is_symlink: bool
    mode: int | None
    content: bytes | None


def _capture_state(path: Path) -> _PathState:
    try:
        st = path.lstat()
    except OSError:
        return _PathState(exists=False, is_symlink=False, mode=None, content=None)
    if stat.S_ISLNK(st.st_mode):
        return _PathState(
            exists=True, is_symlink=True, mode=st.st_mode,
            content=os.fsencode(os.readlink(path)),
        )
    if stat.S_ISREG(st.st_mode):
        return _PathState(
            exists=True, is_symlink=False, mode=st.st_mode,
            content=path.read_bytes(),
        )
    # Directories or other non-regular entries: existence/mode only.
    return _PathState(exists=True, is_symlink=False, mode=st.st_mode, content=None)


def _remove(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _restore_state(path: Path, state: _PathState) -> None:
    if not state.exists:
        if path.is_symlink() or path.exists():
            _remove(path)
        return
    if state.is_symlink:
        _remove(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(os.fsdecode(state.content), path)
        return
    if state.content is None:
        path.mkdir(parents=True, exist_ok=True)
        return
    _remove(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(state.content)
    os.chmod(path, stat.S_IMODE(state.mode))


def _walk_files(root: Path):
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink() or entry.is_file():
            yield entry


def _build_transaction(git_root: Path, scope_paths: list[Path]) -> dict[str, _PathState]:
    """Snapshot every relevant path before editing is permitted.

    Relevant = the explicit fix scope (recursively) plus every path git
    already shows as modified or untracked repo-wide, including both sides
    of any pending rename. This is the sole source rollback ever reads from.
    """
    rels: set[str] = set()
    for scope in scope_paths:
        if scope.is_dir():
            for child in _walk_files(scope):
                rels.add(_rel_to(git_root, child))
        else:
            rels.add(_rel_to(git_root, scope))
    rels |= _status_rels(_git_status_records(git_root))
    return {rel: _capture_state(git_root / rel) for rel in rels}


def _reconcile_unknown(git_root: Path, rel: str) -> None:
    """Handle a path git status surfaces post-run that isn't in the transaction.

    Absence from the transaction means it was neither in scope nor dirty/
    untracked pre-run. Two possibilities: it is tracked in the index, which
    (since it was clean immediately before this run) makes the index content
    exactly the pre-run content — restore it; or it never existed pre-run —
    remove it.
    """
    check = _git(["ls-files", "--error-unmatch", "--", rel], cwd=git_root)
    if check.returncode == 0:
        proc = _git(["checkout", "--", rel], cwd=git_root)
        if proc.returncode != 0:
            print(
                f"slopfix: restore failed for {rel}: {proc.stderr.strip()}",
                file=sys.stderr,
            )
    else:
        _remove(git_root / rel)


def _rollback(git_root: Path, transaction: dict[str, _PathState]) -> None:
    for rel, state in transaction.items():
        if _capture_state(git_root / rel) != state:
            _restore_state(git_root / rel, state)
    known = set(transaction)
    new_rels = _status_rels(_git_status_records(git_root)) - known
    for rel in sorted(new_rels):
        _reconcile_unknown(git_root, rel)


def _post_run_diff(
    git_root: Path,
    transaction: dict[str, _PathState],
    scope_paths: list[Path],
) -> dict[str, list[str]]:
    changed_in_scope: list[str] = []
    changed_out_of_scope: list[str] = []
    for rel, state in transaction.items():
        if _capture_state(git_root / rel) == state:
            continue
        if _path_in_scope(rel, git_root, scope_paths):
            changed_in_scope.append(rel)
        else:
            changed_out_of_scope.append(rel)

    new_in_scope: list[str] = []
    new_out_of_scope: list[str] = []
    for rel in sorted(_status_rels(_git_status_records(git_root)) - set(transaction)):
        if _path_in_scope(rel, git_root, scope_paths):
            new_in_scope.append(rel)
        else:
            new_out_of_scope.append(rel)

    return {
        "changed_in_scope": sorted(changed_in_scope),
        "changed_out_of_scope": sorted(changed_out_of_scope),
        "new_in_scope": new_in_scope,
        "new_out_of_scope": new_out_of_scope,
    }


def _measure_verbosity(paths: list[Path], measure_root: Path) -> float:
    rels = [_rel_to(measure_root, p) for p in paths]
    # -P keeps tools/ off sys.path, so tools/operator.py cannot shadow
    # the standard operator module while the interpreter starts.
    proc = subprocess.run(
        [
            sys.executable, "-B", "-P", str(SLOPCHECK),
            "--json", "--root", str(measure_root), *rels,
        ],
        cwd=str(measure_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"slopcheck failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    payload = json.loads(proc.stdout)
    if "python" in payload:
        return float(payload["python"]["verbosity"])
    if "current" in payload and "python" in payload["current"]:
        return float(payload["current"]["python"]["verbosity"])
    raise RuntimeError(f"unexpected slopcheck payload keys: {sorted(payload)}")


def _apply_rules(ast_grep: str, paths: list[Path]) -> None:
    path_args = [str(p) for p in paths]
    for rule in _rule_files():
        proc = subprocess.run(
            [ast_grep, "scan", "-r", str(rule), "--update-all", *path_args],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"ast-grep scan failed for {rule.name} "
                f"(exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "paths",
        nargs="*",
        help="explicit files or directories to rewrite (required)",
    )
    args = parser.parse_args(argv)

    if not args.paths:
        return _die("refusing to run with no paths; pass explicit file/dir paths")

    try:
        paths = _resolve_paths(args.paths)
    except FileNotFoundError as exc:
        return _die(f"path not found: {exc}")

    ast_grep = _find_ast_grep()
    if not ast_grep:
        return _die("ast-grep binary not found on PATH (install Homebrew ast-grep)")

    if not _rule_files():
        return _die(f"no autofix rule YAML files under {RULES_DIR}")

    git_root = _git_toplevel(paths[0])
    if git_root is None:
        return _die("not inside a git repository; cannot bound or restore changes")

    measure_root = git_root

    try:
        before = _measure_verbosity(paths, measure_root)
    except Exception as exc:  # noqa: BLE001 — surface measurement failures cleanly
        return _die(f"before measurement failed: {exc}")

    try:
        transaction = _build_transaction(git_root, paths)
    except Exception as exc:  # noqa: BLE001
        return _die(f"pre-run snapshot failed: {exc}")

    try:
        _apply_rules(ast_grep, paths)
    except Exception as exc:  # noqa: BLE001
        _rollback(git_root, transaction)
        return _die(f"apply failed: {exc}")

    try:
        diff = _post_run_diff(git_root, transaction, paths)
    except Exception as exc:  # noqa: BLE001
        _rollback(git_root, transaction)
        return _die(f"git status failed: {exc}")

    out_of_scope = sorted(set(diff["changed_out_of_scope"]) | set(diff["new_out_of_scope"]))
    if out_of_scope:
        _rollback(git_root, transaction)
        return _die(
            "out-of-scope modification detected: " + ", ".join(out_of_scope),
            code=1,
        )

    scoped_changed = bool(diff["changed_in_scope"] or diff["new_in_scope"])
    if not scoped_changed:
        print(f"slopfix: no-op (verbosity {before:.4f})")
        return 0

    try:
        after = _measure_verbosity(paths, measure_root)
    except Exception as exc:  # noqa: BLE001
        _rollback(git_root, transaction)
        return _die(f"after measurement failed: {exc}")

    if after >= before:
        _rollback(git_root, transaction)
        return _die(
            f"verbosity did not improve ({before:.4f} → {after:.4f}); tree restored",
            code=1,
        )

    print(f"slopfix: verbosity {before:.4f} → {after:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
