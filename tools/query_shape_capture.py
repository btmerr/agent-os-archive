"""Record the distinct SQL statement shapes that native tests and proofs run.

Off unless AGENTOS_QUERY_SHAPES_DIR names a directory. When it is set,
tests/native_case.py and tools/postgres_rehearsal.py call
``install_from_environment`` at import. Every statement a measured cursor
(agentos.storage.metrics_cursor) runs is then reduced to one shape with the
Agent OS line that ran it. At process exit the shapes go to one JSON file
in that directory. tools/query_cost_guard.py reads those files.

Bounds: at most SHAPE_LIMIT shapes and SITE_LIMIT call sites per shape in
one process; SQL longer than TEXT_LIMIT characters is kept as a prefix and
marked truncated. Values bound to a statement are never kept, only their
Python type names. Production code never imports this module.

Recording imports psycopg when the fixture module loads, so
tests/test_native_factories.py's check that importing the factories does
not load psycopg fails while recording is on. Nothing else changes.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import uuid

ENVIRONMENT = "AGENTOS_QUERY_SHAPES_DIR"
SHAPE_LIMIT = 20_000
SITE_LIMIT = 4
TEXT_LIMIT = 65_536
ROOT = Path(__file__).resolve().parents[1]
# Frames in these files only pass a statement along; the site is their caller.
_PASS_THROUGH = ("agentos/storage/metrics_cursor.py", "agentos/storage/sql_capture.py",
                 "tools/query_shape_capture.py")
_PLACEHOLDER = re.compile(r"%(?:\(([^)]*)\))?([sbt%])")
_NUMBER = re.compile(r"(?<![$\w.])\d+(?:\.\d+)?(?![\w.])")
_PARAMETER = re.compile(r"\$\d+")
_PARAMETER_LIST = re.compile(r"\$(?:\s*,\s*\$)+")
_ROW_LIST = re.compile(r"\(\$\*?\)(?:\s*,\s*\(\$\*?\))+")
_SPACE = re.compile(r"\s+")


def numbered(sql: str) -> str:
    """psycopg placeholders as PostgreSQL $n parameters, as psycopg sends them.

    ``%s``, ``%b`` and ``%t`` take the next number. Each distinct
    ``%(name)s`` takes one number at its first use. ``%%`` is a literal %.
    """
    names: dict[str, int] = {}
    count = 0

    def swap(match):
        nonlocal count
        name, kind = match.groups()
        if kind == "%" and name is None:
            return "%"
        if name is None:
            count += 1
            return f"${count}"
        if name not in names:
            count += 1
            names[name] = count
        return f"${names[name]}"

    return _PLACEHOLDER.sub(swap, sql)


def shape(sql: str) -> str:
    """The text two statements share when only values or list lengths differ.

    Whitespace collapses, number literals become N, every $n becomes $, and
    lists of parameters or parameter rows become one item. String literals
    stay: a type or kind name in the text can change the plan.
    """
    text = _SPACE.sub(" ", sql).strip()
    text = _NUMBER.sub("N", text)
    text = _PARAMETER.sub("$", text)
    text = _PARAMETER_LIST.sub("$*", text)
    return _ROW_LIST.sub("($*)", text)


def digest(sql: str) -> str:
    return hashlib.sha256(shape(sql).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _relative(filename: str) -> str | None:
    try:
        path = Path(filename).resolve().relative_to(ROOT)
    except (ValueError, OSError):
        return None
    text = path.as_posix()
    return None if text.startswith(".") or "site-packages" in text else text


def _holds(code, sql: str) -> bool:
    """True when the code object holds the statement or a long piece of it."""
    for value in code.co_consts:
        if type(value) is str and (value == sql or (len(value) >= 24 and value in sql)):
            return True
    return False


def call_site(sql: str, frame) -> tuple[dict | None, str | None]:
    """The Agent OS frame that ran ``sql``, and the first test or tool frame.

    The site is the innermost agentos/ frame whose code holds the statement
    text (as metrics labeling does), else the innermost agentos/ frame. Its
    ``via`` is the next agentos/ frame in another file, which names the
    caller when the site is a shared query builder.
    """
    agentos, holder, caller = [], None, None
    while frame is not None:
        path = _relative(frame.f_code.co_filename)
        if path is not None and path not in _PASS_THROUGH:
            if path.startswith("agentos/"):
                agentos.append({"path": path, "line": frame.f_lineno, "function": frame.f_code.co_name})
                if holder is None and _holds(frame.f_code, sql):
                    holder = len(agentos) - 1
            elif caller is None and path.startswith(("tests/", "tools/")):
                caller = f"{path}:{frame.f_lineno}"
        frame = frame.f_back
    if not agentos:
        return None, caller
    index = holder or 0
    site = agentos[index]
    via = next((item for item in agentos[index + 1:] if item["path"] != site["path"]), None)
    if via is not None:
        site = {**site, "via": f"{via['path']}:{via['line']}"}
    return site, caller


class Recorder:
    """Shapes seen in this process, bounded by SHAPE_LIMIT and SITE_LIMIT."""

    def __init__(self):
        self.lock = threading.Lock()
        self.shapes: dict[str, dict] = {}
        self.dropped = 0
        self.faults = 0
        self.pid = os.getpid()

    def record(self, cursor, query, params, has_params, frame):
        if isinstance(query, bytes):
            text = query.decode("utf-8", "replace")
        elif isinstance(query, str):
            text = query
        elif callable(getattr(query, "as_string", None)):
            text = query.as_string(cursor)
        else:
            return
        sql = numbered(text) if has_params else text
        key = digest(sql)
        site, caller = call_site(text, frame)
        with self.lock:
            entry = self.shapes.get(key)
            if entry is None:
                if len(self.shapes) >= SHAPE_LIMIT:
                    self.dropped += 1
                    return
                entry = self.shapes[key] = {
                    "digest": key, "sql": sql[:TEXT_LIMIT], "truncated": len(sql) > TEXT_LIMIT,
                    "parameter_types": _types(params), "count": 0, "sites": [], "callers": []}
            entry["count"] += 1
            if site is not None and site not in entry["sites"] and len(entry["sites"]) < SITE_LIMIT:
                entry["sites"].append(site)
            if caller is not None and caller not in entry["callers"] and len(entry["callers"]) < SITE_LIMIT:
                entry["callers"].append(caller)

    def document(self):
        with self.lock:
            return {"schema": "agentos-query-shapes", "version": 1, "dropped": self.dropped,
                    "faults": self.faults, "shapes": sorted(self.shapes.values(), key=lambda item: item["digest"])}


def _types(params):
    """Python type names of one binding set; values are never kept."""
    if params is None:
        return None
    if isinstance(params, dict):
        return {name: type(value).__name__ for name, value in params.items()}
    if isinstance(params, (list, tuple)):
        return [type(value).__name__ for value in params]
    return None


_recorder: Recorder | None = None


def uninstall() -> None:
    """Restore the measured cursor; the recorder keeps what it saw."""
    global _recorder
    from agentos.storage import metrics_cursor

    original = getattr(metrics_cursor.MeasuredCursor._execute_measured, "_shape_original", None)
    if original is not None:
        metrics_cursor.MeasuredCursor._execute_measured = original
    _recorder = None


def install(directory: Path | None) -> Recorder:
    """Wrap measured cursors so this process records shapes.

    With a directory, the shapes are written there at process exit. Without
    one, the caller reads ``Recorder.document()`` and calls ``uninstall``.
    """
    global _recorder
    from agentos.storage import metrics_cursor

    if _recorder is not None and _recorder.pid == os.getpid():
        return _recorder
    recorder = _recorder = Recorder()
    original = getattr(metrics_cursor.MeasuredCursor._execute_measured, "_shape_original",
                       metrics_cursor.MeasuredCursor._execute_measured)

    def measured(self, method, query, *args, **kwargs):
        try:
            if method.__name__ == "executemany":
                params = next(iter(args[0]), None) if args and isinstance(args[0], (list, tuple)) else None
                has_params = True
            else:
                params = args[0] if args else kwargs.get("params")
                has_params = params is not None
            recorder.record(self, query, params, has_params, sys._getframe(1))
        except Exception:
            recorder.faults += 1
        return original(self, method, query, *args, **kwargs)

    measured._shape_original = original
    metrics_cursor.MeasuredCursor._execute_measured = measured
    if directory is None:
        return recorder
    directory = Path(directory)

    def write():
        # A forked child inherits this handler; only the recording process writes.
        if os.getpid() != recorder.pid or not recorder.shapes:
            return
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"shapes-{recorder.pid}-{uuid.uuid4().hex[:8]}.json"
        target.write_text(json.dumps(recorder.document(), sort_keys=True), encoding="utf-8")

    atexit.register(write)
    return recorder


def install_from_environment() -> Recorder | None:
    directory = os.environ.get(ENVIRONMENT)
    return install(Path(directory)) if directory else None


def merge(documents) -> dict:
    """One shapes document from many process files, keyed by digest."""
    shapes: dict[str, dict] = {}
    dropped = faults = 0
    for document in documents:
        if document.get("schema") != "agentos-query-shapes" or document.get("version") != 1:
            raise ValueError("not an agentos-query-shapes version 1 document")
        dropped += document.get("dropped", 0)
        faults += document.get("faults", 0)
        for item in document["shapes"]:
            entry = shapes.get(item["digest"])
            if entry is None:
                shapes[item["digest"]] = {**item, "sites": list(item["sites"]), "callers": list(item["callers"])}
                continue
            entry["count"] += item["count"]
            for field in ("sites", "callers"):
                for value in item[field]:
                    if value not in entry[field] and len(entry[field]) < SITE_LIMIT:
                        entry[field].append(value)
    return {"schema": "agentos-query-shapes", "version": 1, "dropped": dropped, "faults": faults,
            "shapes": sorted(shapes.values(), key=lambda item: item["digest"])}
