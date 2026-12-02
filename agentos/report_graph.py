"""Shared read-only graph input policy for graph-backed report CLIs.

Every report reads live state from the PostgreSQL project graph that the
state root selects, through a temporary analytical snapshot opened with
``Graph.open_readonly`` — never through a writable ``Graph(path)`` handle,
and with no writable fallback on failure. A state root without a
PostgreSQL configuration is refused: its SQLite graph is retired. An
explicitly supplied graph path (e.g. a CLI ``--graph`` argument) is an
already-stable export or archive copy and is opened read-only directly.
"""

from __future__ import annotations

from contextlib import contextmanager, ExitStack
from pathlib import Path
import sqlite3
from typing import Iterator

from .graph import Graph, GraphError


class ReportGraphError(RuntimeError):
    """Raised when a report CLI's graph input cannot be opened read-only."""


def report_source(root: Path) -> Path:
    """Encode a state root for report helpers that accept a graph-shaped path.

    Only the parent selects the PostgreSQL store; this creates no graph file.
    """
    return Path(root) / "graph.sqlite3"


def _require_native(root):
    """Refuse a live state root that selects no PostgreSQL graph."""
    from .storage.runtime import selected_config
    if selected_config(root) is None:
        raise ReportGraphError(f"report_graph.native_graph_required:{root}")


@contextmanager
def open_report_connection(path: Path, *, explicit: bool = False):
    """SQL report input: a native snapshot, or an explicit read-only file.

    An explicit archive path never selects native authority, even when a
    native configuration is in the environment.
    """
    path = Path(path)
    with ExitStack() as resources:
        if not explicit:
            _require_native(path.parent)
            path = resources.enter_context(_snapshot_file('agentos-report-', path))
        connection = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=10)
        resources.callback(connection.close)
        connection.row_factory = sqlite3.Row
        yield connection


@contextmanager
def native_report_graph(path: Path, *, explicit: bool = False):
    """The selected PostgreSQL project graph for a live state root.

    An explicit path is an archived SQLite copy and never selects native
    authority: it yields None. The caller reads the native graph directly,
    with no SQLite snapshot in between.
    """
    from .storage.runtime import open_graph
    root = Path(path).parent
    if explicit:
        yield None
        return
    _require_native(root)
    graph = open_graph(root)
    try:
        yield graph
    finally:
        graph.close()


@contextmanager
def current_graph_snapshot(root):
    """Keep a native observation file alive for the caller's read-only checks."""
    _require_native(root)
    source = Path(root) / 'graph.sqlite3'
    from .storage.report_snapshot import report_temp_root
    with _snapshot_file('agentos-observation-', source, report_temp_root()) as target:
        yield target


@contextmanager
def _snapshot_file(prefix, source, root=None):
    """A disposable graph snapshot in a swept, owner-recorded report directory."""
    from .storage.report_snapshot import report_directory
    with report_directory(prefix, root) as directory:
        target = Path(directory) / "graph.sqlite3"
        snapshot_graph(source, target)
        yield target


def snapshot_graph(source: Path, target: Path) -> None:
    """Export the PostgreSQL graph the source's state root selects.

    The target is a SQLite analytical snapshot by design. A state root
    without a PostgreSQL configuration is refused.
    """
    root = Path(source).parent
    _require_native(root)
    from .storage.report_snapshot import export_snapshot
    export_snapshot(root, target)


@contextmanager
def open_report_graph(path: Path, *, explicit: bool = False) -> Iterator[Graph]:
    """Open a report CLI's graph input, snapshot-backed and read-only.

    ``explicit=False`` (the default): ``path`` names a live state root,
    which must select a PostgreSQL graph. That graph is exported into a
    temporary directory, which is removed on exit, and the snapshot is
    opened with ``Graph.open_readonly`` — concurrent writers are never
    blocked and the source is never mutated.

    ``explicit=True``: ``path`` is an already-stable copy (e.g. a CLI
    ``--graph`` argument) and is opened directly with
    ``Graph.open_readonly``. Neither branch ever falls back to a
    writable ``Graph(path)``. Missing, corrupt, or failed-snapshot
    inputs raise ``ReportGraphError``.
    """
    path = Path(path)
    if explicit and not path.is_file():
        raise ReportGraphError(f"no graph at {path}")
    if explicit:
        try:
            graph = Graph.open_readonly(path)
        except GraphError as exc:
            raise ReportGraphError(
                f"failed to open graph {path}: {exc}") from exc
        try:
            yield graph
        finally:
            graph.close()
        return
    _require_native(path.parent)
    with _snapshot_file("agentos-report-graph-", path) as snapshot_path:
        try:
            graph = Graph.open_readonly(snapshot_path)
        except GraphError as exc:
            raise ReportGraphError(
                f"failed to open snapshot of {path}: {exc}") from exc
        try:
            yield graph
        finally:
            graph.close()
