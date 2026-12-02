"""Mechanical proof that a declared code relocation moved nothing but itself.

Division of labor: this module is the *checker*, not the suite. It answers one
narrow, syntactic question — does the candidate tree contain exactly the
declared move and nothing else? — by comparing ASTs with locations stripped,
diffing file sets, walking the import graph for cycles, and capping novel
lines. It says nothing about whether the moved code still behaves correctly;
that is the existing test suite's job, run separately against the candidate
tree. A reviewer reads the verdict this module produces instead of the diff;
they still run the tests to know the code works.

A move is declared as a *move map*::

    {
        "moves": [
            {"old_module": "pkg.old", "new_module": "pkg.new", "symbols": ["Foo"]},
        ],
        "allowed_path_rewrites": [["pkg.old", "pkg.new"]],
        "max_novel_lines": 40,  # optional, defaults to DEFAULT_MAX_NOVEL_LINES
    }

``verify_move`` checks, against a base tree and a candidate tree:

1. Every declared symbol is AST-identical in its new home, after applying the
   declared dotted-path rewrites to string literals and import statements
   (the only rewrites a move is allowed to make — mock.patch targets and
   import paths).
2. The old module is otherwise untouched: base minus exactly the declared
   symbols, nothing else — except that each move may add exactly one import
   statement pulling its declared symbols back in from the declared
   new_module (``from new_module import Symbol`` or its relative-form
   equivalent), since a real move usually leaves a replacement import behind.
3. Each new module contains only the declared symbols, imports, an optional
   module docstring, and an ``__all__`` assignment — anything else is
   smuggled content.
4. Every other file is byte-identical between base and candidate; an
   undeclared file changing, appearing, or disappearing is a violation.
5. The candidate's import graph, restricted to the packages the move touches
   and built from module-level import statements only (function-local
   imports are lazy and never create load-time cycles), gains no cycle that
   wasn't already present, unchanged, in the base tree's import graph.
6. The novel lines a new module is allowed to add — import and ``__all__``
   statements only — stay under a hard, parameterized cap.

Stdlib only. No filesystem writes, no subprocesses, no network.
"""

from __future__ import annotations

import ast
from collections import defaultdict
import copy
import difflib
from pathlib import Path

DEFAULT_MAX_NOVEL_LINES = 40


def verify_move(move_map: dict, base_root, candidate_root) -> dict:
    """Verify a declared move map against a base tree and a candidate tree.

    Returns ``{"ok": bool, "violations": [{"kind", "module", "symbol",
    "detail"}, ...]}``. Deterministic: the same move map and trees always
    produce the same verdict, in the same order.
    """
    base_root = Path(base_root)
    candidate_root = Path(candidate_root)
    moves = _validated_moves(move_map)
    rewrites = _validated_rewrites(move_map)
    max_novel_lines = int(move_map.get("max_novel_lines", DEFAULT_MAX_NOVEL_LINES))

    violations: list[dict] = []

    old_module_cache: dict[str, ast.Module | None] = {}
    new_module_cache: dict[str, ast.Module | None] = {}

    def base_module(dotted: str) -> ast.Module | None:
        if dotted not in old_module_cache:
            old_module_cache[dotted] = _load_module(base_root, dotted)
        return old_module_cache[dotted]

    def candidate_module(dotted: str) -> ast.Module | None:
        if dotted not in new_module_cache:
            new_module_cache[dotted] = _load_module(candidate_root, dotted)
        return new_module_cache[dotted]

    declared_symbols_by_new_module: dict[str, set] = defaultdict(set)
    removed_symbols_by_old_module: dict[str, set] = defaultdict(set)
    for move in moves:
        declared_symbols_by_new_module[move["new_module"]].update(move["symbols"])
        removed_symbols_by_old_module[move["old_module"]].update(move["symbols"])

    # (1) Declared symbols are AST-identical in their new home, modulo the
    # declared dotted-path rewrites.
    for move in moves:
        old_module, new_module, symbols = (
            move["old_module"], move["new_module"], move["symbols"])
        base_ast = base_module(old_module)
        if base_ast is None:
            violations.append(_violation(
                "old_module_missing_in_base", module=old_module,
                detail="declared old_module not found in the base tree"))
            continue
        cand_ast = candidate_module(new_module)
        if cand_ast is None:
            violations.append(_violation(
                "new_module_missing_in_candidate", module=new_module,
                detail="declared new_module not found in the candidate tree"))
            continue
        for symbol in symbols:
            base_symbol = _find_symbol(base_ast, symbol)
            if base_symbol is None:
                violations.append(_violation(
                    "symbol_missing_in_base", module=old_module, symbol=symbol,
                    detail="declared symbol not found in the base old_module"))
                continue
            cand_symbol = _find_symbol(cand_ast, symbol)
            if cand_symbol is None:
                violations.append(_violation(
                    "symbol_missing_in_new_module", module=new_module,
                    symbol=symbol,
                    detail="declared symbol not found in the candidate new_module"))
                continue
            rewritten = _apply_rewrites(base_symbol, rewrites)
            if _dump(rewritten) != _dump(cand_symbol):
                violations.append(_violation(
                    "symbol_changed_during_move", module=new_module,
                    symbol=symbol,
                    detail=(
                        "symbol body differs from base beyond the declared "
                        "path rewrites")))

    # (2) The old module loses exactly the declared symbols, and may gain
    # exactly one replacement import per move.
    moves_by_old_module: dict[str, list[dict]] = defaultdict(list)
    for move in moves:
        moves_by_old_module[move["old_module"]].append(move)

    for old_module, removed in removed_symbols_by_old_module.items():
        base_ast = base_module(old_module)
        if base_ast is None:
            continue  # already reported above
        cand_ast = _load_module(candidate_root, old_module)
        if cand_ast is None:
            violations.append(_violation(
                "old_module_missing_in_candidate", module=old_module,
                detail="old_module must remain, minus the declared symbols"))
            continue
        expected_body = [
            stmt for stmt in base_ast.body
            if not (_is_def(stmt) and stmt.name in removed)
        ]
        actual_body = cand_ast.body
        matches = _old_module_matches(
            expected_body, actual_body, old_module,
            _module_is_package(base_root, old_module),
            moves_by_old_module[old_module])
        if not matches:
            violations.append(_violation(
                "old_module_changed_beyond_move", module=old_module,
                detail=(
                    "old_module differs from base by more than the "
                    "declared symbols and their replacement imports")))

    # (3) + (6) New module composition and the novel-line budget.
    for new_module, declared in declared_symbols_by_new_module.items():
        cand_ast = candidate_module(new_module)
        if cand_ast is None:
            continue  # already reported above
        novel_lines = 0
        for index, stmt in enumerate(cand_ast.body):
            if index == 0 and _is_docstring(stmt):
                continue
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                novel_lines += _line_span(stmt)
                continue
            if _is_dunder_all(stmt):
                novel_lines += _line_span(stmt)
                continue
            if _is_def(stmt) and stmt.name in declared:
                continue
            if _is_def(stmt):
                violations.append(_violation(
                    "smuggled_content", module=new_module, symbol=stmt.name,
                    detail=(
                        "definition present in new module but not a "
                        "declared moved symbol")))
                continue
            violations.append(_violation(
                "smuggled_content", module=new_module,
                detail=(
                    f"undeclared statement ({type(stmt).__name__}) at line "
                    f"{getattr(stmt, 'lineno', '?')}")))
        if novel_lines > max_novel_lines:
            violations.append(_violation(
                "novel_line_budget_exceeded", module=new_module,
                detail=(
                    f"{novel_lines} novel import/__all__ lines exceeds "
                    f"budget of {max_novel_lines}")))

    # (4) Every other file is untouched.
    violations.extend(_undeclared_file_changes(base_root, candidate_root, moves))

    # (5) The candidate's import graph gains no cycle absent from base.
    cycle_violation = _import_cycle_violation(base_root, candidate_root, moves)
    if cycle_violation is not None:
        violations.append(cycle_violation)

    return {"ok": not violations, "violations": violations}


# --------------------------------------------------------------------------
# Move map validation
# --------------------------------------------------------------------------

def _validated_moves(move_map: dict) -> list[dict]:
    if not isinstance(move_map, dict):
        raise ValueError("move_proof.move_map_invalid")
    moves = move_map.get("moves")
    if not isinstance(moves, list) or not moves:
        raise ValueError("move_proof.moves_required")
    validated = []
    for move in moves:
        if not isinstance(move, dict):
            raise ValueError("move_proof.move_invalid")
        old_module = move.get("old_module")
        new_module = move.get("new_module")
        symbols = move.get("symbols")
        if not isinstance(old_module, str) or not old_module:
            raise ValueError("move_proof.old_module_required")
        if not isinstance(new_module, str) or not new_module:
            raise ValueError("move_proof.new_module_required")
        if (not isinstance(symbols, list) or not symbols
                or not all(isinstance(s, str) and s for s in symbols)):
            raise ValueError("move_proof.symbols_required")
        validated.append({
            "old_module": old_module,
            "new_module": new_module,
            "symbols": list(symbols),
        })
    return validated


def _validated_rewrites(move_map: dict) -> list[tuple[str, str]]:
    raw = move_map.get("allowed_path_rewrites", [])
    if not isinstance(raw, list):
        raise ValueError("move_proof.allowed_path_rewrites_invalid")
    rewrites = []
    for pair in raw:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or not all(isinstance(part, str) and part for part in pair)):
            raise ValueError("move_proof.allowed_path_rewrites_invalid")
        rewrites.append((pair[0], pair[1]))
    return rewrites


def _violation(kind: str, *, module: str | None = None,
                symbol: str | None = None, detail: str = "") -> dict:
    return {"kind": kind, "module": module, "symbol": symbol, "detail": detail}


# --------------------------------------------------------------------------
# Module / symbol loading
# --------------------------------------------------------------------------

def _module_path(root: Path, dotted: str) -> Path | None:
    rel = Path(*dotted.split("."))
    module_file = root / rel.with_suffix(".py")
    if module_file.is_file():
        return module_file
    package_init = root / rel / "__init__.py"
    if package_init.is_file():
        return package_init
    return None


def _module_is_package(root: Path, dotted: str) -> bool:
    path = _module_path(root, dotted)
    return path is not None and path.name == "__init__.py"


def _load_module(root: Path, dotted: str) -> ast.Module | None:
    path = _module_path(root, dotted)
    if path is None:
        return None
    try:
        source = path.read_text(encoding="utf-8")
        return ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return None


def _find_symbol(module_ast: ast.Module, name: str):
    for stmt in module_ast.body:
        if _is_def(stmt) and stmt.name == name:
            return stmt
    return None


def _is_def(stmt) -> bool:
    return isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))


def _is_docstring(stmt) -> bool:
    return (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str))


def _is_dunder_all(stmt) -> bool:
    if isinstance(stmt, ast.Assign):
        return (len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == "__all__")
    if isinstance(stmt, ast.AnnAssign):
        return isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__"
    return False


def _line_span(stmt) -> int:
    end = getattr(stmt, "end_lineno", None) or stmt.lineno
    return max(1, end - stmt.lineno + 1)


# --------------------------------------------------------------------------
# Declared dotted-path rewrites (mock.patch targets and import paths)
# --------------------------------------------------------------------------

class _RewriteTransformer(ast.NodeTransformer):
    """Rewrites string literals and import statements per the declared map.

    The longest ``old`` wins when rewrites overlap, so a more specific
    declared pair (e.g. ``pkg.old.sub``) is preferred over a shorter one
    (``pkg.old``) that would otherwise also match its prefix.
    """

    def __init__(self, rewrites: list[tuple[str, str]]) -> None:
        self._rewrites = sorted(rewrites, key=lambda pair: -len(pair[0]))

    def _rewrite_dotted(self, value: str) -> str:
        for old, new in self._rewrites:
            if value == old:
                return new
            if value.startswith(old + "."):
                return new + value[len(old):]
        return value

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str):
            rewritten = self._rewrite_dotted(node.value)
            if rewritten != node.value:
                return ast.Constant(value=rewritten)
        return node

    def visit_Import(self, node: ast.Import):
        self.generic_visit(node)
        for alias in node.names:
            alias.name = self._rewrite_dotted(alias.name)
        return node

    def visit_ImportFrom(self, node: ast.ImportFrom):
        self.generic_visit(node)
        if node.module:
            node.module = self._rewrite_dotted(node.module)
        return node


def _apply_rewrites(node, rewrites: list[tuple[str, str]]):
    clone = copy.deepcopy(node)
    if not rewrites:
        return clone
    return _RewriteTransformer(rewrites).visit(clone)


def _dump(node) -> str:
    """AST shape with location fields stripped (ast.dump's default)."""
    return ast.dump(node, annotate_fields=True, include_attributes=False)


# --------------------------------------------------------------------------
# (2) Old-module replacement-import tolerance
# --------------------------------------------------------------------------

def _match_replacement_import(stmt, old_module: str, is_package: bool,
                               candidate_moves: list[dict]):
    """Return the move a replacement import satisfies, or None.

    A replacement import is a ``from new_module import Symbol`` (or its
    relative-form equivalent) whose imported names are a subset of that
    move's declared symbols. Not a rewrite target: this is new code the move
    is allowed to leave behind, not existing code being path-rewritten.
    """
    if not isinstance(stmt, ast.ImportFrom):
        return None
    if stmt.level:
        resolved = _resolve_relative_import(
            old_module, is_package, stmt.level, stmt.module)
    else:
        resolved = stmt.module or ""
    imported_names = {alias.name for alias in stmt.names}
    for move in candidate_moves:
        if resolved == move["new_module"] and imported_names <= set(move["symbols"]):
            return move
    return None


def _old_module_matches(expected_body: list, actual_body: list,
                         old_module: str, is_package: bool,
                         allowed_moves: list[dict]) -> bool:
    """Does actual_body equal expected_body, plus up to one replacement
    import per move inserted anywhere?"""
    expected_dumps = [_dump(stmt) for stmt in expected_body]
    actual_dumps = [_dump(stmt) for stmt in actual_body]
    matcher = difflib.SequenceMatcher(
        None, expected_dumps, actual_dumps, autojunk=False)
    remaining_moves = list(allowed_moves)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag != "insert":
            return False  # real content diverged: replace or delete
        for stmt in actual_body[j1:j2]:
            move = _match_replacement_import(
                stmt, old_module, is_package, remaining_moves)
            if move is None:
                return False
            remaining_moves.remove(move)
    return True


# --------------------------------------------------------------------------
# (4) Undeclared file changes
# --------------------------------------------------------------------------

def _collect_py_files(root: Path) -> dict[str, Path]:
    if not root.is_dir():
        return {}
    return {
        path.relative_to(root).as_posix(): path
        for path in sorted(root.rglob("*.py"))
    }


def _dotted_relpath(root: Path, dotted: str) -> str | None:
    path = _module_path(root, dotted)
    if path is None:
        return None
    return path.relative_to(root).as_posix()


def _undeclared_file_changes(base_root: Path, candidate_root: Path,
                              moves: list[dict]) -> list[dict]:
    base_files = _collect_py_files(base_root)
    candidate_files = _collect_py_files(candidate_root)

    protected: set[str] = set()
    for move in moves:
        old_rel = _dotted_relpath(base_root, move["old_module"])
        if old_rel:
            protected.add(old_rel)
        new_rel = _dotted_relpath(candidate_root, move["new_module"])
        if new_rel:
            protected.add(new_rel)

    violations = []
    for rel in sorted(set(base_files) | set(candidate_files)):
        if rel in protected:
            continue
        in_base = rel in base_files
        in_candidate = rel in candidate_files
        if in_base and in_candidate:
            base_source = base_files[rel].read_text(encoding="utf-8")
            candidate_source = candidate_files[rel].read_text(encoding="utf-8")
            if base_source != candidate_source:
                violations.append(_violation(
                    "undeclared_file_change", module=rel,
                    detail="file content differs from base outside the declared move"))
        elif in_base:
            violations.append(_violation(
                "undeclared_file_removed", module=rel,
                detail="file removed from candidate without being a declared old_module"))
        else:
            violations.append(_violation(
                "undeclared_new_file", module=rel,
                detail="file added in candidate without being a declared new_module"))
    return violations


# --------------------------------------------------------------------------
# (5) Import-graph cycle check over the candidate's touched packages
# --------------------------------------------------------------------------

def _dotted_name_for_file(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root).parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-len(".py")]
    return ".".join(parts)


def _collect_package_modules(root: Path, package: str) -> dict[str, tuple]:
    package_dir = root / Path(*package.split("."))
    if not package_dir.is_dir():
        return {}
    modules = {}
    for path in sorted(package_dir.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, ValueError):
            continue
        dotted = _dotted_name_for_file(root, path)
        modules[dotted] = (tree, path.name == "__init__.py")
    return modules


def _resolve_relative_import(dotted: str, is_package: bool, level: int,
                              module: str | None) -> str:
    parts = dotted.split(".")
    base = parts if is_package else parts[:-1]
    if level > 1:
        cut = level - 1
        base = base[:-cut] if cut <= len(base) else []
    if module:
        return ".".join([*base, *module.split(".")])
    return ".".join(base)


class _ModuleLevelImportCollector(ast.NodeVisitor):
    """Import/ImportFrom nodes that execute at load time.

    Descends into everything a module body executes eagerly (``if``, ``try``,
    class bodies, ...) but not into function bodies: an import inside a
    function is lazy and only runs when that function is called, so it can
    never contribute to a load-time import cycle.
    """

    def __init__(self) -> None:
        self.imports: list = []

    def visit_FunctionDef(self, node):
        return  # function-local imports are lazy, not load-time

    def visit_AsyncFunctionDef(self, node):
        return

    def visit_Lambda(self, node):
        return

    def visit_Import(self, node):
        self.imports.append(node)

    def visit_ImportFrom(self, node):
        self.imports.append(node)


def _module_import_edges(dotted: str, tree: ast.Module, is_package: bool,
                          known: set) -> set:
    edges: set = set()
    collector = _ModuleLevelImportCollector()
    collector.visit(tree)
    for node in collector.imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name
                for candidate in known:
                    if target == candidate or target.startswith(candidate + "."):
                        edges.add(candidate)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                target = _resolve_relative_import(
                    dotted, is_package, node.level, node.module)
            else:
                target = node.module or ""
            if target in known:
                edges.add(target)
    edges.discard(dotted)
    return edges


def _find_cycle(graph: dict) -> list[str] | None:
    """First cycle found, as a module path list closing back on itself."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {node: WHITE for node in graph}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = GRAY
        stack.append(node)
        for neighbor in sorted(graph.get(node, ())):
            state = color.get(neighbor, WHITE)
            if state == WHITE:
                found = visit(neighbor)
                if found is not None:
                    return found
            elif state == GRAY:
                start = stack.index(neighbor)
                return stack[start:] + [neighbor]
        stack.pop()
        color[node] = BLACK
        return None

    for node in sorted(graph):
        if color[node] == WHITE:
            found = visit(node)
            if found is not None:
                return found
    return None


def _build_import_graph(root: Path, packages: set) -> dict:
    modules_map: dict[str, tuple] = {}
    for package in sorted(packages):
        modules_map.update(_collect_package_modules(root, package))
    known = set(modules_map)
    return {
        dotted: _module_import_edges(dotted, tree, is_package, known)
        for dotted, (tree, is_package) in modules_map.items()
    }


def _cycle_in_graph(cycle: list[str], graph: dict) -> bool:
    """Does every edge of this cycle also exist in graph (same modules,
    same edges — i.e. this exact cycle predates the candidate)?"""
    return all(b in graph.get(a, ()) for a, b in zip(cycle, cycle[1:]))


def _import_cycle_violation(base_root: Path, candidate_root: Path,
                             moves: list[dict]) -> dict | None:
    packages: set[str] = set()
    for move in moves:
        packages.add(move["old_module"].split(".")[0])
        packages.add(move["new_module"].split(".")[0])

    base_graph = _build_import_graph(base_root, packages)
    candidate_graph = _build_import_graph(candidate_root, packages)

    working = {node: set(edges) for node, edges in candidate_graph.items()}
    while True:
        cycle = _find_cycle(working)
        if cycle is None:
            return None
        if _cycle_in_graph(cycle, base_graph):
            # Pre-existing cycle, unchanged from base: not a violation this
            # move introduced. Drop one of its edges and keep looking for a
            # genuinely new cycle.
            working[cycle[0]].discard(cycle[1])
            continue
        path = " -> ".join(cycle)
        return _violation(
            "import_cycle", module=path, detail=f"import cycle detected: {path}")
