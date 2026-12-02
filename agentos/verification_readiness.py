"""Inspect declared check dependencies without importing repository code."""

import ast
import os
from pathlib import Path
import re
import shlex
import sys

from .runner import executor, verify


def _source(root, name):
    parts = name.split('.')
    if not all(parts):
        # '.' or '..' is a path argument such as `--repo .`, never a module;
        # Path('') would raise from with_suffix and end the planning turn.
        return None
    bases = (root, root / 'tests') if (root / 'agentos/__init__.py').is_file() else (root,)
    while parts:
        relative = Path(*parts)
        for base in bases:
            for path in (base / relative.with_suffix('.py'), base / relative / '__init__.py'):
                if path.is_file() and path.resolve().is_relative_to(root.resolve()):
                    return path
        parts.pop()
    return None


def _namespace_package(base, name):
    """A directory of Python files without __init__.py imports as a namespace
    package from a sys.path entry: ``from tests import helper`` resolves."""
    directory = base / name.split('.')[0]
    return directory.is_dir() and any(directory.glob('*.py'))


def _imports(path):
    try:
        body = ast.parse(path.read_text()).body
    except (OSError, UnicodeError, SyntaxError):
        return []
    # Conditional and function-local imports do not prove a startup dependency.
    return [name for node in body for name in (
        [item.name for item in node.names] if isinstance(node, ast.Import)
        else [node.module] if isinstance(node, ast.ImportFrom) and not node.level and node.module
        else [])]


def _path_expression(node, aliases):
    """Resolve only literal pathlib expressions; never import or evaluate code."""
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return Path(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left, right = _path_expression(node.left, aliases), _path_expression(node.right, aliases)
        return left / right if left is not None and right is not None else None
    if isinstance(node, ast.Call) and not node.keywords:
        if isinstance(node.func, ast.Name) and node.func.id in {'str', 'Path'} and len(node.args) == 1:
            return _path_expression(node.args[0], aliases)
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'resolve' and not node.args:
            return _path_expression(node.func.value, aliases)
    if isinstance(node, ast.Attribute) and node.attr == 'parent':
        parent = _path_expression(node.value, aliases)
        return parent.parent if parent is not None else None
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
            and node.value.attr == 'parents' and isinstance(node.slice, ast.Constant)
            and type(node.slice.value) is int):
        parent = _path_expression(node.value.value, aliases)
        if parent is not None and 0 <= node.slice.value < len(parent.parents):
            return parent.parents[node.slice.value]
    return None


def _path_statements(body):
    for node in body:
        if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.NotIn)
                and ast.unparse(node.test.comparators[0]) == 'sys.path'):
            yield from _path_statements(node.body)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If)):
            yield node


def _path_additions(path, root):
    """Recognize repository path additions, including local pathlib aliases."""
    try:
        tree = ast.parse(path.read_text())
    except (OSError, UnicodeError, SyntaxError):
        return set()
    directories, aliases = set(), {'__file__': path.resolve()}
    for node in _path_statements(tree.body):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = _path_expression(node.value, aliases)
        call = node.value if isinstance(node, ast.Expr) else None
        if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in ('insert', 'append') and call.args
                and ast.unparse(call.func.value) == 'sys.path'):
            value = _path_expression(call.args[-1], aliases)
            if value is not None:
                directory = (root / value).resolve()
                if directory.is_dir() and directory.is_relative_to(root.resolve()):
                    directories.add(directory)
    return directories


def _package_paths(executable):
    _, roots = verify._python_user_dependency(executable)
    paths = []
    for root in roots:
        paths.extend([root, *root.glob('lib/python*/site-packages'),
                      *root.glob('lib/python*/dist-packages')])
    return tuple(paths)


def _installed(name, paths):
    return any((root / name).is_dir() or (root / (name + '.py')).is_file()
               or any(root.glob(name + '.*.so')) or any(root.glob(name + '.*.pyd'))
               for root in paths)


def command_findings(commands, repo_root, *, skip=(), required_packages=()):
    """Check the selected Python runtime, not the approval process's imports.

    Proposed test files may not exist yet. Inspect existing command sources
    and their unconditional imports; leave future behavior to verification.
    The trusted interpreter probe skips site startup and never imports tests.
    """
    root = Path(repo_root)
    findings, runtimes = [], {}
    for index, argv in enumerate(commands):
        if not argv:
            continue
        script = argv[argv.index('-c') + 1] if (Path(argv[0]).name in ('sh', 'bash', 'zsh')
            and '-c' in argv[:-1]) else ''
        if argv[0] == 'mktemp' or re.search(r'(?<![\w.-])mktemp(?![\w.-])', script):
            findings.append({'code': 'mktemp_ignores_tmpdir', 'severity': 'blocking',
                'command_index': index, 'command': ' '.join(argv),
                'message': 'mktemp ignores TMPDIR on macOS and writes outside the verification sandbox; create temporary paths with python3 -c "import tempfile; print(tempfile.mkdtemp())" instead.'})
        if index in skip:
            continue
        problem = None
        if any(Path(word).name == 'slopcheck.py' for word in argv) and '--write' in argv:
            problem = 'This check writes repository files, but verification keeps the candidate read-only. Generate the baseline during execution and verify it without --write.'
        elif Path(argv[0]).name.startswith(('python', 'pypy')):
            try:
                executable = verify._resolve_executable(argv[0], root)
                if executable not in runtimes:
                    runtimes[executable] = _package_paths(executable)
            except (OSError, ValueError) as exc:
                problem = f'The selected verification interpreter is unavailable: {exc}.'
            else:
                required, sources, source_roots = set(required_packages), set(), {root}
                if '-m' in argv and argv.index('-m') + 1 < len(argv):
                    required.add(argv[argv.index('-m') + 1])
                for word in argv[1:]:
                    path = root / word.split('::', 1)[0]
                    source = path if path.suffix == '.py' and path.is_file() else _source(root, word)
                    if source and source.resolve().is_relative_to(root.resolve()):
                        sources.add(source)
                        if '-m' not in argv and '-c' not in argv:
                            source_roots.add(source.parent)
                            break
                for source in sources:
                    required.update(_imports(source))
                    source_roots.update(_path_additions(source, root))
                missing = sorted({name.split('.')[0] for name in required
                    if name.split('.')[0] not in sys.stdlib_module_names
                    and not any(_source(base, name) or _namespace_package(base, name) for base in source_roots)
                    and not _installed(name.split('.')[0], runtimes[executable])})
                if missing:
                    problem = (f'The verification interpreter {argv[0]} cannot resolve required package(s): '
                               + ', '.join(missing) + '. Use a qualified runtime or declare contained dependency setup; do not rely on the server environment.')
        elif required_packages:
            problem = 'The failed check uses an indirect Python environment. Its missing dependency has not been rechecked; identify that interpreter or revise the check before retrying.'
        if problem:
            findings.append({'code': 'verification.runtime_unavailable', 'severity': 'blocking',
                'command_index': index, 'command': ' '.join(argv), 'message': problem})
    return findings


_SEPARATORS = {'&&', '||', ';', '|', '&', '(', ')', ';;', '\n'}
_CACHE_FLAGS = ('--store-dir', '--cache', '--cache-dir', '--cache-folder', '--global-folder')
_DIRECTORY_FLAGS = ('--dir', '--prefix', '--cwd', '--directory', '--project', '-C')
_CACHE_VARIABLES = {'UV_CACHE_DIR', 'PIP_CACHE_DIR', 'YARN_CACHE_FOLDER', 'XDG_CACHE_HOME',
                    'npm_config_cache', 'npm_config_store_dir', 'pnpm_config_store_dir'}


def _install_step(words):
    """Return the package manager when a command segment installs dependencies."""
    names = [Path(word).name for word in words]
    if names[:1] in (['pnpm'], ['npm'], ['yarn']):
        verbs = [word for position, word in enumerate(words[1:], 1) if not word.startswith('-')
                 and words[position - 1] not in _DIRECTORY_FLAGS]
        return names[0] if verbs[:1] in (['install'], ['i'], ['ci']) else None
    if names[:2] == ['uv', 'sync'] or names[:3] == ['uv', 'pip', 'install']:
        return 'uv'
    if names[:1] in (['pip'], ['pip3']) and 'install' in words[1:2]:
        return 'pip'
    if names[:1] and names[0].startswith('python') and words[1:4] == ['-m', 'pip', 'install']:
        return 'pip'
    return None


def install_findings(commands, repo_root, *, network=None):
    """Flag install steps that repeat Agent OS's locked dependency preparation.

    Verification already receives the locked dependencies that preparation
    installed offline. A second install is redundant; with its own store or
    cache it must fetch, and the offline check fails (another repository, 2026-09-26).

    When `network` is False and at least one verification command resolves
    to a prepared (locked) project, preparation itself needs network access
    to download the locked dependencies into a fresh store: add exactly one
    blocking finding naming the first such command. `network=None` means
    unknown (no finding); `network=True` warns when no command needs it.
    """
    findings = []
    first_prepared_index = None
    for index, argv in enumerate(commands):
        try:
            prepared = {os.path.normpath(Path(item['lock']).parent) for item in
                        executor.plan(repo_root, executor.requested_projects([argv]))}
        except (OSError, ValueError):
            continue
        if not prepared:
            continue
        if first_prepared_index is None:
            first_prepared_index = index
        script = argv[argv.index('-c') + 1] if (Path(argv[0]).name in ('sh', 'bash', 'zsh')
            and '-c' in argv[:-1]) else shlex.join(argv)
        try:
            lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        directory, exported, segment = '.', set(), []
        for token in [*tokens, ';']:
            if token not in _SEPARATORS:
                segment.append(token)
                continue
            words, assigned = list(segment), set()
            segment = []
            while words and ('=' in words[0] and words[0].split('=')[0].isidentifier()
                             or words[0] == 'export'):
                assigned.add(words.pop(0).split('=')[0])
            if not words:
                exported |= assigned
                continue
            if words[0] == 'cd' and len(words) > 1:
                directory = os.path.normpath(Path(directory) / words[1])
                continue
            manager = _install_step(words)
            if not manager:
                continue
            root = directory
            for flag in _DIRECTORY_FLAGS:
                if flag in words[:-1]:
                    root = os.path.normpath(Path(directory) / words[words.index(flag) + 1])
            if root not in prepared:
                continue
            step = ' '.join(words)
            override = (any(word.split('=')[0] in _CACHE_FLAGS for word in words)
                        or bool((assigned | exported) & _CACHE_VARIABLES))
            findings.append({'code': 'redundant_dependency_install',
                'severity': 'blocking' if override else 'warning',
                'command_index': index, 'command': ' '.join(argv), 'segment': step,
                'message': (f'verification command #{index + 1} runs `{step}`. '
                    'Remove the install step: Agent OS prepares locked dependencies before '
                    'verification.' + (' This step also sets its own store or cache, so it '
                    'must fetch packages and fails offline.' if override else ''))})
    if network is False and first_prepared_index is not None:
        findings.append({'code': 'dependency_preparation_needs_network',
            'severity': 'blocking', 'command_index': first_prepared_index,
            'command': ' '.join(commands[first_prepared_index]),
            'message': ('Agent OS downloads the locked dependencies into a fresh store '
                'before verification, so the spec must set network: true.')})
    if network is True and first_prepared_index is None:
        findings.append({'code': 'network_not_needed', 'severity': 'warning',
            'message': ('The spec declares network access no verification command '
                'needs: none resolves to a locked package-manager project.')})
    return findings
