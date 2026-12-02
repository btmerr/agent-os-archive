"""What the core runs inside its pinned Fly worker images.

Some programs the core sends a Fly worker run under that worker image's own
``agentos``: ``python3 -I`` imports the package installed in the image. The
image is built by hand and pinned in ``hosts.json``; a release rebuilds only
the core. On 2026-10-30 a core change made the launch probe call
``linux_sandbox.placement_drill``, which the pinned image lacked, so every
probe crashed and every Fly host parked.

``worker_findings`` catches that before a release ships: each ``agentos``
name a worker program imports must exist in the source of the commit the
pinned image was built from, which its ``worker-<commit>`` tag names. It
checks names only; a changed signature still fails at run time, where the
launch probe now reports the worker's own error. It also refuses when a file
the image is built from changed after that commit.

``drift`` and ``check_image_findings`` compare the code a worker executes,
derived rather than listed: ``closures`` traces imports, from source, out of
the remote supervisor, the check cell's verifier and the programs the core
embeds, at both revisions, so a changed, added or removed dependency is
drift. Every agentos import counts, top-level or inside a function, since a
worker may call the function that makes it. Drift is not incompatibility:
the old image still serves the core, so it rebuilds and repins idle workers
(agentos/worker_release.py) but never holds a release. Measured on
2026-11-16 by ``closures`` over the working tree of this change (649 .py
files under agentos/): the remote closure reaches 586 files, the check cell
586, the embedded programs 586 and their union is 586. They coincide because
each reaches ``runner.remote``, and the function-local imports of the code
it reaches, such as the engine adapters and ``policy``, reach ``service``,
``brain``, ``core_release`` and ``server``, so a change to any of them is
drift. The
63 files no entry point reaches, such as ``__main__`` and the ``storage``
importers, are the only edits that never drift.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path
import re

#: Modules whose string constants hold the programs a Fly worker runs with its
#: own agentos: the launch probe, the Oracle turn handler and session save.
WORKER_PROGRAM_MODULES = (
    "agentos/runner/linux_sandbox.py",
    "agentos/oracle/remote_turn.py",
    "agentos/runner/fly_exec.py",
)
#: Modules a Fly worker runs from its own installed agentos as a program
#: (``python3 -m agentos.runner.remote``), not as an embedded string: the
#: root of the supervisor's closure. Before closures were derived a change to
#: the remote supervisor never rebuilt the workers (2026-11-15: the gate
#: re-issue start fix 99dec7b7 was live on the core but not on any worker).
WORKER_RUNTIME_MODULES = (
    "agentos/runner/remote.py",
)
#: The verifier a check cell runs from the worker image (runner/fly_verify.py):
#: the roots of the check cell's closure. When it differs from the pinned
#: commit, the cell judges a command differently from the core that planned
#: it: on 2026-11-04 the core accepted ``cd "$d"`` and the cell refused it as
#: dependency.project_invalid.
CHECK_CELL_MODULES = (
    "agentos/runner/fly_verify.py",
    "agentos/runner/verify.py",
    "agentos/runner/executor.py",
)
#: What the worker image is built from. When one of these files differs from
#: the pinned commit, the image no longer matches its source.
WORKER_BUILD_INPUTS = ("fly.exec.toml", "containers/worker")
WORKER_DOCKERFILE = "containers/worker/Dockerfile"
#: The worker Dockerfile line that declares the PostgreSQL 18 server it
#: installs. A check cell from an image whose source carries it can start the
#: disposable clusters of tests/native_case.py, so approval lets a Build name
#: PostgreSQL-backed test modules (verification_preflight.check_cell_postgres).
CELL_POSTGRES_LABEL = 'LABEL io.agentos.check-cell-postgresql="18"'
_WORKER_TAG = re.compile(r":worker-([0-9a-f]{7,40})@sha256:[0-9a-f]{64}$")


def _parse(text):
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def _agentos(name) -> bool:
    return (name or "").split(".")[0] == "agentos"


def _imports_agentos(tree) -> bool:
    return any(isinstance(node, ast.ImportFrom) and _agentos(node.module)
               or isinstance(node, ast.Import) and any(_agentos(alias.name) for alias in node.names)
               for node in ast.walk(tree))


def worker_programs(source: str) -> list[str]:
    """The string constants in ``source`` that are programs importing agentos,
    including programs nested inside other programs."""
    found, seen, pending = [], set(), [source]
    while pending:
        tree = _parse(pending.pop())
        for node in ast.walk(tree) if tree is not None else ():
            # A program that imports agentos, or carries one, says both words.
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and "agentos" in node.value and "import" in node.value
                    and node.value not in seen):
                continue
            seen.add(node.value)
            inner = _parse(node.value)
            if inner is None:
                continue
            # A wrapper such as the Oracle turn waiter imports nothing itself
            # but carries the handler program that does.
            pending.append(node.value)
            if _imports_agentos(inner):
                found.append(node.value)
    return found


def _reader(read):
    """``read(relative)`` memoized, with an unreadable path read as absent.
    LookupError, an unknown commit, still propagates."""
    memo = {}

    def cached(relative):
        if relative not in memo:
            try:
                memo[relative] = read(relative)
            except OSError:
                memo[relative] = None
        return memo[relative]
    return cached


def _resolve(read, dotted: str) -> str | None:
    base = dotted.replace(".", "/")
    return next((relative for relative in (base + ".py", base + "/__init__.py")
                 if read(relative) is not None), None)


def imports(source: str, relative: str | None = None) -> list[tuple[str, tuple[str, ...]]]:
    """``(module, names)`` for each agentos import in ``source``, top-level or
    inside a function, with relative imports resolved against the file at
    ``relative``. ``names`` are the ``from`` names, any of which may be a
    submodule of a package."""
    package = relative[:-3].split("/")[:-1] if relative else []
    tree = _parse(source)
    found = []
    for node in ast.walk(tree) if tree is not None else ():
        if isinstance(node, ast.Import):
            found.extend((alias.name, ()) for alias in node.names if _agentos(alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                if node.level - 1 >= len(package):
                    continue
                module = ".".join(package[:len(package) - node.level + 1] + ([module] if module else []))
            if _agentos(module):
                found.append((module, tuple(alias.name for alias in node.names if alias.name != "*")))
    return found


@functools.lru_cache(maxsize=1024)
def _edges(text: str, relative: str | None):
    """A file's imports and embedded programs, parsed once per text."""
    return tuple(imports(text, relative)), tuple(worker_programs(text))


def closure(read, roots=(), programs=()) -> frozenset[str]:
    """The repository paths a worker executes when it runs the files
    ``roots`` and the program texts ``programs``, read with ``read``.

    Source only: an ``agentos`` import, absolute or relative, adds the
    module, each package initializer on its way and, for a package, each
    ``from`` name that is a submodule; cycles end at a path already found.
    Programs embedded in a reached file run under the same agentos, so their
    imports count too. Roots are kept even when absent, so an added or removed
    entry point is a change. Every import counts, including one inside a
    function: the worker may call that function.
    """
    read = _reader(read)
    found, pending = set(roots), [(relative, None) for relative in roots]
    pending += [(None, program) for program in programs]
    # Running a root as ``python3 -m`` first runs its packages' initializers.
    pending += [(None, f"import {relative[:-3].replace('/', '.')}") for relative in roots]
    while pending:
        relative, text = pending.pop()
        if relative is not None:
            text = read(relative)
        needed, embedded = _edges(text or "", relative)
        if relative is not None:
            pending += [(None, program) for program in embedded]
        for module, names in needed:
            parts = module.split(".")
            dotted = [".".join(parts[:end]) for end in range(1, len(parts) + 1)]
            if (_resolve(read, module) or "").endswith("/__init__.py"):
                dotted += [f"{module}.{name}" for name in names]
            for path in filter(None, (_resolve(read, item) for item in dotted)):
                if path not in found:
                    found.add(path)
                    pending.append((path, None))
    return frozenset(found)


def closures(read) -> dict[str, frozenset[str]]:
    """The separately derived closures of the worker supervisor, the check
    cell's verifier and the worker programs the core embeds."""
    read = _reader(read)
    programs = [program for relative in WORKER_PROGRAM_MODULES
                for program in worker_programs(read(relative) or "")]
    return {"remote": closure(read, WORKER_RUNTIME_MODULES),
            "check_cell": closure(read, CHECK_CELL_MODULES),
            "programs": closure(read, programs=programs)}


def _changed(paths, before, after) -> list[str]:
    """The ``paths`` whose text differs between two readers; a file present
    in one revision only is a change."""
    return [relative for relative in sorted(paths) if before(relative) != after(relative)]


def module_path(root: Path, dotted: str) -> str | None:
    """The repository path of an agentos module or package in ``root``."""
    base = dotted.replace(".", "/")
    for relative in (base + ".py", base + "/__init__.py"):
        if (Path(root) / relative).is_file():
            return relative
    return None


def requirements(program: str, is_module) -> set[tuple[str, str | None]]:
    """``(module, name)`` pairs ``program`` needs from the worker's agentos;
    ``name`` is None when only the module must exist. ``getattr`` with a
    default is a tolerant probe, not a requirement."""
    tree = _parse(program)
    needs, aliases = set(), {}
    for node in ast.walk(tree) if tree is not None else ():
        if isinstance(node, ast.ImportFrom) and _agentos(node.module):
            for alias in node.names:
                dotted = f"{node.module}.{alias.name}"
                if is_module(dotted):
                    aliases[alias.asname or alias.name] = dotted
                    needs.add((dotted, None))
                else:
                    needs.add((node.module, alias.name))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _agentos(alias.name):
                    needs.add((alias.name, None))
                    if alias.asname:
                        aliases[alias.asname] = alias.name
    for node in ast.walk(tree) if tree is not None else ():
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in aliases):
            needs.add((aliases[node.value.id], node.attr))
    return needs


def defined_names(source: str) -> set[str]:
    """Top-level names a module defines, assigns or imports."""
    tree = _parse(source)
    names = set()
    for node in tree.body if tree is not None else ():
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name):
                        names.add(item.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    return names


def build_inputs(root) -> list[str]:
    """The repository paths of the worker image's build files in ``root``."""
    root = Path(root)
    found = []
    for relative in WORKER_BUILD_INPUTS:
        path = root / relative
        if path.is_file():
            found.append(relative)
        elif path.is_dir():
            found.extend(sorted(item.relative_to(root).as_posix()
                                for item in path.rglob("*") if item.is_file()))
    return found


def program_needs(read, is_module) -> set[tuple[str, str | None]]:
    """What the worker programs in ``read(path)`` (None when absent) need."""
    needs = set()
    for relative in WORKER_PROGRAM_MODULES:
        text = read(relative)
        for program in worker_programs(text) if text is not None else ():
            needs |= requirements(program, is_module)
    return needs


def _local(root: Path, relative: str) -> str | None:
    path = root / relative
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _root_needs(root: Path) -> set[tuple[str, str | None]]:
    return program_needs(lambda relative: _local(root, relative),
                         lambda dotted: module_path(root, dotted) is not None)


def pinned_images(hosts) -> list[str]:
    return sorted({host.fly.image for host in hosts if host.kind == "fly" and host.fly is not None})


def image_commit(image: str) -> str | None:
    """The commit a ``worker-<commit>`` tag names, or None."""
    match = _WORKER_TAG.search(image)
    return match.group(1) if match else None


def provides_postgres(dockerfile: str | None) -> bool:
    """Whether a worker Dockerfile's text declares the PostgreSQL 18 server."""
    return dockerfile is not None and CELL_POSTGRES_LABEL in dockerfile.splitlines()


def check_image_findings(candidate: str, image: str, show) -> list[str]:
    """Check-cell verifier differences from the exact candidate's source.

    ``show(commit, path)`` reads repository files as in ``worker_findings``.
    No pin means no check cell, so nothing to compare. An untagged pin names
    no source commit, so its verifier cannot be shown to match: that is a
    finding. On 2026-11-27 the untagged bootstrap pin from fly.core.toml ran a
    verifier older than the core's credential probe (3ca0ae2e), and every
    Build's verification failed check_cell.credential_probe_missing while no
    release had flagged it.
    """
    if not image:
        return []
    commit = image_commit(image)
    if commit is None:
        return [f"check image {image.rsplit('@', 1)[0]} has no worker-<commit> tag, so its verifier "
                f"source cannot be compared with the candidate"]
    try:
        before, after = (_reader(lambda relative, at=at: show(at, relative)) for at in (commit, candidate))
        changed = _changed(closure(before, CHECK_CELL_MODULES) | closure(after, CHECK_CELL_MODULES),
                           before, after)
    except LookupError as exc:
        return [f"check image worker-{commit}: source commit {exc} is not in this repository"]
    return ([f"check image worker-{commit} predates changes to {', '.join(changed)}"]
            if changed else [])


def worker_findings(root, hosts, show) -> list[str]:
    """Why the pinned Fly worker images cannot run ``root``'s worker programs.

    ``show(commit, path)`` returns that file's text at ``commit`` or None when
    the file is absent, and raises LookupError for a commit the repository
    lacks. An empty list means every image provides every name.
    """
    root = Path(root)
    needs = _root_needs(root)
    inputs = build_inputs(root)
    images = pinned_images(hosts)
    findings = []
    for image in images:
        commit, missing = image_commit(image), []
        if commit is None:
            findings.append(f"{image} has no worker-<commit> tag, so its source cannot be checked")
            continue
        try:
            for module, name in sorted(needs, key=lambda need: (need[0], need[1] or "")):
                relative = module_path(root, module)
                if relative is None:
                    continue
                text = show(commit, relative)
                if text is None:
                    missing.append(module)
                elif name is not None and name not in defined_names(text):
                    missing.append(f"{module}.{name}")
            changed = [relative for relative in inputs
                       if show(commit, relative) != (root / relative).read_text(encoding="utf-8")]
        except LookupError:
            findings.append(f"{image}: commit {commit} is not in this repository")
            continue
        if missing:
            findings.append(f"worker-{commit} lacks {', '.join(dict.fromkeys(missing))}")
        if changed:
            findings.append(f"worker-{commit} was built before changes to {', '.join(changed)}")
    return findings


def _executed(read) -> frozenset[str]:
    return frozenset().union(*closures(read).values())


def drift(root, hosts, show) -> list[str]:
    """Code a worker executes, including the check cell's verifier, whose
    source in ``root`` differs from a pinned image's commit: the image still
    runs the old code under the same names. Both revisions' closures count,
    so a dependency either side drops is a change too."""
    root = Path(root)
    local = _reader(lambda relative: _local(root, relative))
    paths = _executed(local)
    found = []
    for commit in sorted({image_commit(image) for image in pinned_images(hosts)} - {None}):
        try:
            pinned = _reader(lambda relative, commit=commit: show(commit, relative))
            changed = _changed(paths | _executed(pinned), pinned, local)
        except LookupError:
            continue  # worker_findings already refuses an unknown commit
        if changed:
            found.append(f"worker-{commit} predates changes to {', '.join(changed)}")
    return found


def reverse_findings(root, deployed: str, show) -> list[str]:
    """What the deployed core's worker programs need that ``root`` lacks.

    Workers built from ``root`` must still serve the core that is deployed
    now, so a release that rolls the core back keeps working.
    """
    root = Path(root)
    try:
        needs = program_needs(lambda relative: show(deployed, relative),
                              lambda dotted: module_path(root, dotted) is not None)
    except LookupError:
        return [f"the deployed core {deployed[:12]} is not in this repository"]
    missing = []
    for module, name in sorted(needs, key=lambda need: (need[0], need[1] or "")):
        relative = module_path(root, module)
        if relative is None:
            missing.append(module)
        elif name is not None and name not in defined_names(_local(root, relative) or ""):
            missing.append(f"{module}.{name}")
    if not missing:
        return []
    return [f"the deployed core {deployed[:12]} needs {', '.join(dict.fromkeys(missing))}"]
