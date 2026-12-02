"""Watch the core's own process output and raise a signal for errors that need a fix.

On 2026-11-06 the kernel killed the Brain driver for lack of memory again and
again, PostgreSQL reported lost open transactions and statement timeouts, and
tracebacks flooded the log. Only a person running ``fly logs`` saw it. This
module gives the core three bounded parts:

* ``LogMonitor`` runs inside the core supervisor. It copies each child's
  merged stdout and stderr to the supervisor's stdout unchanged (the Machine
  log keeps it), keeps the newest lines in a bounded ring, classifies each
  line into one closed class, and polls the kernel OOM-kill counter. It
  writes ``core/log-signals.json`` with redacted samples only.
* ``watchdog_findings`` runs in the infra watchdog tick. Each active class is
  one ``log_signal.<class>`` finding: it shows in ``/api/v1/infra-status``
  and the existing watchdog pager raises one ``operator_attention`` card for
  it through ``system_health.page_condition``. That card kind never holds an
  approval. A monitor that stops writing pages as ``log_signal.monitor_silent``.
* Statement timeouts carry their query: each PostgreSQL "canceling statement
  due to statement timeout" line is paired with the next STATEMENT line of the
  same backend pid, the statement is reduced to a query family, and the top
  families of the last ten minutes go into the state file and the
  ``db_timeout_rate`` message (2026-11-14: that class was red all day and said
  only "rate high"). When ``agentos.incidents`` exists, each family and each
  driver write-path failure is also recorded there.
* ``retain_signals`` runs in serve's system-health sweep and records one
  ``process.log_signal`` graph Event per new signal.

The monitor only pages. It never kills, restarts or changes authorization.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

SCHEMA = "agentos.log-signals.v1"
STATE_FILE = "log-signals.json"
EVENT_KIND = "process.log_signal"
CREATOR = "agentos:log-signals"
CONDITION_PREFIX = "log_signal."
MONITOR_SILENT = CONDITION_PREFIX + "monitor_silent"
RING_LINES = 4000
RING_CHARS = 1_000_000
LINE_CHARS = 2000
READ_BYTES = 32768
SAMPLE_LINES = 12
SAMPLE_CHARS = 400
MESSAGE_CHARS = 1000
TAIL_SCAN = 400
TRACEBACK_MAX_LINES = 400
WINDOW_KEYS = 64
TALLY_KEYS = 8
KMSG_RECORDS = 512
#: A class stays active until it has not fired for this long; the card clears then.
QUIET_SECONDS = 3600.0
#: The watchdog pages an active class again at most this often.
REPAGE_SECONDS = 3600.0
POLL_SECONDS = 10.0
HEARTBEAT_SECONDS = 60.0
#: An older state file means the monitor itself stopped (the missing-result reading).
STALE_SECONDS = 300.0
#: Statement timeouts are counted per query family over this window.
FAMILY_WINDOW = 600.0
FAMILY_KEYS = 32
FAMILY_HITS = 1000
FAMILY_CHARS = 80
TOP_FAMILIES = 5
#: A timeout waits this long for its STATEMENT line; at most this many wait at once.
PENDING_SECONDS = 60.0
PENDING_KEYS = 64
STATEMENT_CHARS = 16384


@dataclass(frozen=True)
class Rule:
    threshold: int
    window: float
    meaning: str


#: The closed signal classes. A class fires when ``threshold`` matching lines
#: fall inside ``window`` seconds; a traceback counts per signature.
RULES = {
    "traceback": Rule(2, 3600.0, "the same Python traceback (exception type and innermost frame) again"),
    "startup_failure": Rule(3, 600.0, "a supervised child failing to start or to stay up"),
    "oom_kill": Rule(1, 3600.0, "the kernel killed a process for lack of memory"),
    "auth_refusal_rate": Rule(20, 300.0, "authorization refusals"),
    "db_timeout_rate": Rule(10, 300.0, "PostgreSQL timeouts, deadlocks and lost open transactions"),
    "memory_growth_rate": Rule(3, 600.0, "allocation failures short of a kill"),
    "write_path_timeout": Rule(1, 600.0, "a driver advance or remedy write cancelled by a database timeout or lock"),
    "projection_verify_failing": Rule(3, 600.0, "the Brain is on history reads; memory will grow"),
}
_WRITE_PATH_EXCEPTIONS = r"(?:QueryCanceled|OperationalError|LockNotAvailable|SerializationFailure)"
_LINE_CLASSES = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in (
    ("write_path_timeout", r'"driver_advance_failed":.*"exception":\s*"' + _WRITE_PATH_EXCEPTIONS + '"'),
    ("projection_verify_failing", r"\breason=verify_failed\b"),
    ("oom_kill", r"(?i:out of memory: killed process)"),
    ("startup_failure", r"supervisor: child \S+ failed \(consecutive failure \d+\)"
                        r"|FATAL:\s+(?:lock file \"[^\"]*\" already exists|could not (?:bind|create) "
                        r"|data directory \"[^\"]*\" has (?:invalid permissions|wrong ownership)"
                        r"|database files are incompatible)"),
    ("db_timeout_rate", r"canceling statement due to (?:statement|lock) timeout"
                        r"|terminating connection due to idle-in-transaction(?: session)? timeout"
                        r"|deadlock detected|unexpected EOF on client connection with an open transaction"
                        r"|couldn't get a connection after"),
    ("auth_refusal_rate", r"\b(?:identity_required|csrf_required|project_forbidden)\b|HTTP Error 40[13]\b"
                          r"|\b40[13] (?:Unauthorized|Forbidden)\b|password authentication failed"
                          r"|no pg_hba\.conf entry|Bad credentials"),
    ("memory_growth_rate", r"\bMemoryError\b|Cannot allocate memory|(?:ERROR|FATAL):\s+out of memory"),
)))
OOM_KILL = re.compile(r"(?i)out of memory: killed process")
TRACEBACK_START = re.compile(r"Traceback \(most recent call last\):\s*$")
_FRAME = re.compile(r'\s*File "([^"]+)", line (\d+), in (\S+)')
_EXCEPTION_LINE = re.compile(r"([A-Za-z_][\w.]*)(?::\s.*|:)?$")
_IGNORED_EXCEPTIONS = frozenset({"KeyboardInterrupt", "SystemExit", "GeneratorExit"})
# Database waits: db_timeout_rate counts them (PostgreSQL logs its own line for a
# server-side wait; a pool wait's ending line is classified), so a traceback ending
# in one is not also a traceback signal (2026-11-14: about 184 of 377 tracebacks).
_DATABASE_WAITS = frozenset({"QueryCanceled", "LockNotAvailable", "PoolTimeout", "SerializationFailure",
                             "DeadlockDetected"})
# Test output from merge gates that run inside serve or worker with their output
# inherited (tools/test_gate.py, agentos/deploy.py): 166 of 377 tracebacks on 2026-11-14.
_TEST_PATHS = ("/candidate/", "/deploy-candidates/", "/tests/")
_TEST_ENDINGS = ("unittest/mock.py", "unittest/case.py")
# A traceback through these modules that ends in QueryCanceled is a failed write-path recovery.
_WRITE_PATH_MODULES = ("corrective_replan", "block_remedy")
_PG_TIMEOUT = re.compile(r"\[(\d+)\]\s+ERROR:\s+canceling statement due to statement timeout")
_PG_STATEMENT = re.compile(r"\[(\d+)\]\s+STATEMENT:\s+(.*)")
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*'|\$\d+|\b\d+(?:\.\d+)?\b")
_ADVANCE_MISSION = re.compile(r'"driver_advance_failed":\s*"([^"]+)"')
_ADVANCE_EXCEPTION = re.compile(r'"exception":\s*"(\w+)"')
_PROJECT = re.compile(r"\bproject=(\S+)")
# Client-side noise, not a defect to fix: a client that hung up mid-response,
# and a malformed request line (2026-11-07: 34 of 58 paged tracebacks).
_CLIENT_NOISE = frozenset({("BrokenPipeError", "socketserver.py"), ("ConnectionResetError", "socketserver.py"),
                           ("BrokenPipeError", "server.py"), ("ConnectionResetError", "server.py"),
                           ("ValueError", "server.py")})
# The release gate's proofs print expected tracebacks; a red gate already
# reports itself through the deploy record.
_QUIET_TRACEBACK_SOURCES = frozenset({"deploy"})
_INSIDE = ("inside", None)
# Log-shaped secrets the shared redaction does not cover: labelled values,
# Fly macaroons, JWTs, DSN passwords and long opaque token-shaped strings.
_LABELED = re.compile(r"(?i)\b([a-z0-9_]*(?:token|password|secret|api[_-]?key|authorization|credential|cookie)"
                      r"[a-z0-9_]*)([\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)")
_SHAPED = re.compile(r"FlyV1\s+\S+|\beyJ[\w-]+\.[\w-]+\.[\w-]*|(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"
                     r"|\b(?=[\w+=-]*\d)(?=[\w+=-]*[A-Za-z])[\w+=-]{32,}")


def classify(text: str) -> str | None:
    """The one class a single line maps to, or None for an ordinary line."""
    match = _LINE_CLASSES.search(text[:LINE_CHARS])
    return match.lastgroup if match else None


# The supervisor must stay independent of storage and graph imports. This
# small lexer handles only evidence redaction; its output is never SQL to run.
_SQL_TOKENS = re.compile(
    r"\s+|--[^\r\n]*|/\*|[eE]?'|\"|\$(?:[^\W\d]\w*)?\$|\$\d+|%\([^)]+\)s|%s|"
    r"\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|"
    r"[a-zA-Z_][a-zA-Z_0-9$]*|::|>=|<=|<>|!=|\|\||[^\s]")


def _quoted_sql(query, offset, quote, escaped):
    while offset < len(query):
        if escaped and query[offset] == '\\':
            offset += 2
        elif query[offset] != quote:
            offset += 1
        elif query[offset:offset + 2] == quote * 2:
            offset += 2
        else:
            return offset + 1
    return None


def _sql_shape(query, canonical):
    offset, pieces = 0, []
    while offset < len(query):
        token = _SQL_TOKENS.match(query, offset)
        part, offset = token[0], token.end()
        if part == '/*':
            depth = 1
            while depth and (marker := re.search(r'/\*|\*/', query[offset:])):
                depth += 1 if marker[0] == '/*' else -1
                offset += marker.end()
            offset = len(query) if depth else offset
            part = ' '
        elif part.startswith('--'):
            part = ' '
        elif part in ("'", "e'", "E'", '"'):
            closing = _quoted_sql(query, offset, part[-1], len(part) == 2)
            if closing is None:
                return None
            part = query[token.start():closing] if part == '"' else '?'
            offset = closing
        elif part.startswith('$') and part.endswith('$'):
            closing = query.find(part, offset)
            if closing < 0:
                return None
            offset, part = closing + len(part), '?'
        elif re.fullmatch(r'\$\d+|%.*s|0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?', part):
            part = '?'
        elif canonical:
            part = part.lower()
            # pg_stat_statements replaces expression constants, including
            # booleans and NULL. Preserve the grammar of IS [NOT] NULL/TRUE.
            follows_is = pieces[-1:] == ['is'] or pieces[-2:] == ['is', 'not']
            if part in ('true', 'false', 'null') and not follows_is:
                part = '?'
        if not canonical or not part.isspace():
            pieces.append(part)
    return (' '.join(pieces) if canonical else ' '.join(''.join(pieces).split())).rstrip(' ;')


def statement_family(statement: str) -> str:
    """Legacy display prefix; full normalized shapes carry slowdown identity."""
    safe = _sql_shape(statement[:STATEMENT_CHARS], False) or '[statement unavailable]'
    return redact_line(safe[:FAMILY_CHARS])


def normalized_statement(query: str) -> str | None:
    """Full bounded SQL shape, without comments, literal values or bind values.

    Refuse oversized input rather than giving a truncated prefix an identity.
    Keep quoted identifiers case-sensitive; unquoted SQL is case-insensitive.
    """
    if not isinstance(query, str) or not query or len(query) > STATEMENT_CHARS:
        return None
    shape = _sql_shape(query, True)
    if not shape:
        return None
    shape = _LABELED.sub(lambda match: match[1] + match[2] + '?', shape)
    shape = _SHAPED.sub('?', shape)
    return shape if len(shape) <= STATEMENT_CHARS else None


def _test_frame(path: str) -> bool:
    """A frame from a test run: a candidate checkout, a tests/ directory or unittest itself."""
    path = path.replace("\\", "/")
    return any(part in path for part in _TEST_PATHS) or path.endswith(_TEST_ENDINGS)


def _quiet_ending(source: str, name: str, path: str) -> bool:
    """A traceback that is not a defect to fix: shutdown, release-gate output or client noise."""
    return (name in _IGNORED_EXCEPTIONS or source in _QUIET_TRACEBACK_SOURCES
            or (name, path.replace("\\", "/").rsplit("/", 1)[-1]) in _CLIENT_NOISE
            and (path.endswith("socketserver.py") or path.endswith("http/server.py")))


def _record_incident(state_root, **fields) -> None:
    """Record into the DB-free incident spool when that module exists; never raises."""
    try:
        from .incidents import record
        record(state_root, **fields)
    except Exception:  # absent (ImportError) or failing: the signal still stands
        pass


def redact_line(text: str) -> str:
    """Strip credential-shaped text before a sample leaves memory."""
    from .flight_recorder import redact
    text = _LABELED.sub(lambda match: match.group(1) + match.group(2) + "<redacted>", redact(str(text)))
    return _SHAPED.sub("<redacted>", text)


def _sample(lines) -> list[str]:
    return [redact_line(line)[:SAMPLE_CHARS] for line in list(lines)[-SAMPLE_LINES:]]


def _short_path(path: str) -> str:
    for marker in ("/agentos/", "/tools/", "/tests/"):
        index = path.rfind(marker)
        if index >= 0:
            return path[index + 1:]
    return "/".join(path.split("/")[-2:])


def _tally(counts: dict, key: str, amount: int = 1) -> None:
    if key in counts or len(counts) < TALLY_KEYS:
        counts[key] = counts.get(key, 0) + amount


def _seconds(value) -> str:
    return f"{int(value)} s" if isinstance(value, (int, float)) else "an unknown window"


def _stamp(at) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) if isinstance(at, (int, float)) else "unknown"


class Ring:
    """The newest lines, bounded by line count and by characters."""

    def __init__(self, max_lines: int = RING_LINES, max_chars: int = RING_CHARS):
        self.max_lines, self.max_chars = max_lines, max_chars
        self.lines: deque = deque()
        self.chars = 0

    def append(self, source: str, text: str) -> None:
        text = text[:LINE_CHARS]
        self.lines.append((source, text))
        self.chars += len(text)
        while len(self.lines) > self.max_lines or self.chars > self.max_chars:
            self.chars -= len(self.lines.popleft()[1])

    def tail(self, source: str, *, start=None, limit: int = SAMPLE_LINES) -> list[str]:
        """Up to ``limit`` newest lines of one source, back to a ``start`` line."""
        found = []
        for index, (owner, text) in enumerate(reversed(self.lines)):
            if index >= TAIL_SCAN:
                break
            if owner == source:
                found.append(text)
                if len(found) >= limit or (start is not None and start.match(text)):
                    break
        return found[::-1]


class KernelSource:
    """Kernel OOM kills: the ``oom_kill`` counter of /proc/vmstat, which any
    user may read, and the "Killed process" lines of /dev/kmsg where this
    user may read them. Each kill is reported once."""

    def __init__(self, vmstat: str = "/proc/vmstat", kmsg: str = "/dev/kmsg"):
        self.vmstat = vmstat
        self.base = self._counter()
        self.reported = 0
        self.fd = None
        try:
            fd = os.open(kmsg, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return
        try:
            os.lseek(fd, 0, os.SEEK_END)  # report only kills from now on
        except OSError:
            pass  # a pipe cannot seek and has no history
        self.fd = fd

    def _counter(self):
        try:
            with open(self.vmstat, encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("oom_kill "):
                        return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        return None

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def status(self) -> dict:
        return {"oom_counter": "unavailable" if self.base is None else "vmstat",
                "kernel_log": "unreadable" if self.fd is None else "readable"}

    def read(self) -> list[str]:
        total = self._counter()  # read before the log, so the log covers every counted kill
        lines = []
        for _ in range(KMSG_RECORDS if self.fd is not None else 0):
            try:
                record = os.read(self.fd, READ_BYTES).decode("utf-8", "replace")
            except BlockingIOError:
                break
            except BrokenPipeError:  # older records were overwritten; read on
                continue
            except OSError:
                self.close()
                break
            if not record:
                break
            # One /dev/kmsg read is one "prefix;message" record; continuation lines start with a space.
            for text in (entry.split(";", 1)[-1] for entry in record.splitlines()):
                if OOM_KILL.search(text):
                    lines.append(text)
                    self.reported += 1
        missing = 0 if total is None or self.base is None else total - self.base - self.reported
        lines += [f"Out of memory: Killed process (name unknown; /proc/vmstat oom_kill is {total} and "
                  "no kernel log line was read for it)"] * max(0, min(missing, KMSG_RECORDS))
        self.reported += max(0, missing)
        return lines


class LogMonitor:
    """The supervisor-side reader, classifier and signal writer.

    Bounded: the ring keeps at most ``RING_LINES`` lines and ``RING_CHARS``
    characters, each rate window keeps at most its threshold of lines, at
    most ``WINDOW_KEYS`` traceback signatures are tracked, and a sample holds
    at most ``SAMPLE_LINES`` redacted lines. A classifier fault never stops
    the copy to stdout, so a child can never block on a full pipe because of
    this monitor.
    """

    def __init__(self, control_dir, *, clock=time.time, out=None, kernel=None, ring=None):
        self.path = Path(control_dir) / STATE_FILE
        self.clock, self.out = clock, out
        self.kernel = kernel if kernel is not None else KernelSource()
        self.ring = ring if ring is not None else Ring()
        self.lock, self.out_lock = threading.Lock(), threading.Lock()
        self.stopping = threading.Event()
        self.signals: dict = {}
        self._windows: dict = {}
        self._tracebacks: dict = {}
        self._pending: dict = {}  # backend pid -> when its statement timeout was seen
        self._families: dict = {}  # query family -> bounded hits and evidence
        self._statements: dict = {}  # full shapes, separate from the legacy display families
        self._contexts: dict = {}
        self._outbox: list = []  # incident records, written after the lock is released
        self.state_root = Path(control_dir).parent
        self.started_at = clock()
        self.lines_seen = self.faults = 0
        self.written_at = None
        self.dirty = True
        self._thread = None

    # -- reading -----------------------------------------------------------
    def attach(self, source: str, process):
        """Drain one child's merged output on a daemon thread."""
        stream = getattr(process, "stdout", None)
        if stream is None:
            return None
        thread = threading.Thread(target=self._drain, args=(source, stream),
                                  name=f"log-monitor-{source}", daemon=True)
        thread.start()
        return thread

    def _drain(self, source, stream):
        try:
            while True:
                try:
                    raw = stream.readline(READ_BYTES)
                except (OSError, ValueError):
                    return
                if not raw:
                    return
                self._forward(raw)
                try:
                    self.feed(source, raw.decode("utf-8", "replace").rstrip("\r\n"))
                except Exception:
                    self.faults += 1
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _forward(self, raw: bytes) -> None:
        out = self.out if self.out is not None else sys.stdout.buffer
        with self.out_lock:
            try:
                out.write(raw)
                out.flush()
            except Exception:
                pass  # a lost log line is better than a blocked child

    def note_failure(self, child: str, failures: int) -> None:
        """The supervisor's restart path: one failure line for the classifier."""
        self.feed("supervisor", f"supervisor: child {child} failed (consecutive failure {failures})")

    # -- classifying -------------------------------------------------------
    def feed(self, source: str, text: str, now: float | None = None) -> str | None:
        now = self.clock() if now is None else now
        # Only complete, bounded STATEMENT lines may become slowdown identities.
        if _PG_STATEMENT.search(text):
            text = text if len(text) <= STATEMENT_CHARS else '[oversized STATEMENT omitted]'
        else:
            text = text[:LINE_CHARS]
        with self.lock:
            name = self._classify(source, text, now)
            outbox, self._outbox = self._outbox, []
        for fields in outbox:
            _record_incident(self.state_root, **fields)
        return name

    def _classify(self, source, text, now):
        self.lines_seen += 1
        # Every advance failure is evidence, even when its exception is outside
        # the closed signal classes or this line interrupts a traceback.
        mission = _ADVANCE_MISSION.search(text)
        if '"driver_advance_failed"' in text:
            exception = _ADVANCE_EXCEPTION.search(text)
            self._outbox.append({"component": "driver_advance",
                "cause": exception.group(1) if exception else "unknown",
                "mission_id": mission.group(1) if mission else None,
                "detail": redact_line(text)[:SAMPLE_CHARS]})
        context = re.search(r"\[(\d+)\]\s+CONTEXT:\s+(.*)", text)
        if context and context[1] in self._pending:
            if len(self._contexts) >= PENDING_KEYS:
                self._contexts.pop(next(iter(self._contexts)))
            frames = self._contexts.setdefault(context[1], [])
            frames.append((normalized_statement(context[2]) or 'context unavailable')[:200])
            del frames[:-12]
        self.ring.append(source, text)
        hit = self._traceback(source, text)
        if hit is _INSIDE:
            return None
        if hit is None:
            if self._statement(text, now):
                return None
            name = classify(text)
            if name is None:
                return None
            hit = (name, name, self._details(name, text, now))
        self._count(hit[0], hit[1], source, text, now, hit[2])
        if hit[0] == "write_path_timeout" and '"driver_advance_failed"' in text:
            episode = self.signals.get(hit[0])
            if episode is not None:
                episode["driver_advance_count"] = episode.get("driver_advance_count", 0) + 1
        return hit[0]

    def _details(self, name, text, now):
        """The signature a matched line carries, and its side records."""
        if name == "db_timeout_rate":
            timeout = _PG_TIMEOUT.search(text)
            if timeout:
                self._pending.pop(timeout.group(1), None)
                self._contexts.pop(timeout.group(1), None)
                if len(self._pending) >= PENDING_KEYS:
                    self._pending.pop(next(iter(self._pending)))
                self._pending[timeout.group(1)] = now
        elif name == "write_path_timeout":
            mission = _ADVANCE_MISSION.search(text)
            exception = _ADVANCE_EXCEPTION.search(text).group(1)
            mission_id = mission.group(1) if mission else None
            return f"{exception} in mission {mission_id}" if mission_id else f"{exception} (no mission id)"
        elif name == "projection_verify_failing":
            project = _PROJECT.search(text)
            return f"project {project.group(1)[:8]}" if project else "project unknown"
        return None

    def _statement(self, text, now) -> bool:
        """Pair a STATEMENT line with its backend's pending statement timeout."""
        match = _PG_STATEMENT.search(text)
        if match is None:
            return False
        started = self._pending.pop(match.group(1), None)
        if started is None or now - started > PENDING_SECONDS:
            return False
        shape = normalized_statement(match.group(2))
        if shape is None:
            return False
        family = statement_family(match.group(2))
        if shape not in self._statements and len(self._statements) >= FAMILY_KEYS:
            self._statements.pop(next(iter(self._statements)))
        evidence = self._statements.setdefault(shape, {'hits': deque(maxlen=FAMILY_HITS), 'stacks': {}})
        evidence['hits'].append(now)
        stack = tuple(self._contexts.pop(match.group(1), []))
        stacks = evidence['stacks']
        if stack:
            if stack not in stacks and len(stacks) >= 8:
                stacks.pop(next(iter(stacks)))
            stacks.setdefault(stack, deque(maxlen=FAMILY_HITS)).append(now)
        entry = self._families.pop(family, None)
        if entry is None:
            if len(self._families) >= FAMILY_KEYS:
                self._families.pop(next(iter(self._families)))  # the least recently hit family
            entry = {"hits": deque(maxlen=FAMILY_HITS), "recorded_at": None}
        self._families[family] = entry
        entry["hits"].append(now)
        if entry["recorded_at"] is None or now - entry["recorded_at"] >= FAMILY_WINDOW:
            entry["recorded_at"] = now
            self._outbox.append({"component": "db_timeout", "cause": f"statement_timeout:{family}",
                                 "detail": shape[:SAMPLE_CHARS]})
        self.dirty = True
        return True

    def top_families(self, now) -> list[dict]:
        """The most frequent statement-timeout query families of the last ``FAMILY_WINDOW`` seconds."""
        rows = []
        for family, entry in list(self._families.items()):
            hits = entry["hits"]
            while hits and now - hits[0] >= FAMILY_WINDOW:
                hits.popleft()
            if hits:
                rows.append({"family": family, "count": len(hits), "last_at": hits[-1]})
            else:  # its last hit, and so its last incident record, is older than the window
                del self._families[family]
        rows.sort(key=lambda row: (-row["count"], -row["last_at"], row["family"]))
        return rows[:TOP_FAMILIES]

    def top_statements(self, now):
        rows = []
        for shape, entry in list(self._statements.items()):
            hits = [at for at in entry['hits'] if 0 <= now - at < FAMILY_WINDOW]
            if hits:
                stacks = {frames: sum(0 <= now - at < FAMILY_WINDOW for at in times)
                          for frames, times in entry['stacks'].items()}
                top = max(stacks, key=stacks.get) if stacks else ()
                rows.append(dict(statement=shape, count=len(hits), last_at=hits[-1],
                                 stack=list(top) if stacks.get(top) else [], stack_count=stacks.get(top, 0)))
            else:
                del self._statements[shape]
        return sorted(rows, key=lambda row: (-row['count'], -row['last_at']))

    def _traceback(self, source, text):
        if TRACEBACK_START.match(text):
            self._tracebacks[source] = [0, None, None, False]  # lines, frame, write-path module, test run
            return _INSIDE
        state = self._tracebacks.get(source)
        if state is None:
            return None
        state[0] += 1
        if state[0] > TRACEBACK_MAX_LINES:
            del self._tracebacks[source]
            return None
        frame = _FRAME.match(text)
        if frame:
            state[1] = frame.groups()
            state[2] = next((module for module in _WRITE_PATH_MODULES if module in text), state[2])
            state[3] = state[3] or _test_frame(frame.group(1))
        if frame or not text.strip() or text[0].isspace():
            return _INSIDE
        ending = _EXCEPTION_LINE.match(text)
        if ending is None or state[1] is None:
            return None  # a line from another thread; the traceback goes on
        del self._tracebacks[source]
        name = ending.group(1).rsplit(".", 1)[-1]
        path, line, function = state[1]
        if state[3] or _quiet_ending(source, name, path):
            return _INSIDE
        if name == "QueryCanceled" and state[2]:
            return ("write_path_timeout", "write_path_timeout",
                    f"QueryCanceled in a {state[2]} traceback at {_short_path(path)}:{line}")
        if name in _DATABASE_WAITS:
            return None if name == "PoolTimeout" else _INSIDE  # see _DATABASE_WAITS
        signature = f"{name} at {_short_path(path)}:{line} in {function}"
        return ("traceback", signature, signature)

    def _count(self, name, key, source, text, now, signature=None):
        rule = RULES[name]
        window = self._windows.pop((name, key), None)
        if window is None:
            if len(self._windows) >= WINDOW_KEYS:
                self._windows.pop(next(iter(self._windows)))
            window = deque(maxlen=rule.threshold)
        self._windows[(name, key)] = window  # newest last, so eviction drops the oldest
        window.append((now, source, text))
        episode = self._active(name, now)
        if episode is not None:
            episode["count"] += 1
            episode["last_at"] = now
            _tally(episode["sources"], source)
            if signature is not None:
                _tally(episode["signatures"], redact_line(signature))
            self.dirty = True
        if len(window) < rule.threshold or now - window[0][0] > rule.window:
            return
        if episode is None:
            episode = self._open(name, key, source, window, now)
            if signature is not None:
                _tally(episode["signatures"], redact_line(signature), len(window))
        episode["last_fired_at"] = now

    def _active(self, name, now):
        episode = self.signals.get(name)
        if episode is not None and now - episode["last_fired_at"] >= QUIET_SECONDS:
            del self.signals[name]
            return None
        return episode

    def _open(self, name, key, source, window, now):
        rule = RULES[name]
        lines = (self.ring.tail(source, start=TRACEBACK_START) if name == "traceback"
                 else [text for _, _, text in window])
        episode = {"id": f"{name}-{int(now)}-{os.getpid()}", "class": name, "count": len(window),
                   "threshold": rule.threshold, "window_seconds": rule.window, "meaning": rule.meaning,
                   "first_at": window[0][0], "last_at": now, "fired_at": now, "last_fired_at": now,
                   "sources": {}, "signatures": {}, "sample": _sample(lines)}
        for _, owner, _ in window:
            _tally(episode["sources"], owner)
        self.signals[name] = episode
        self.dirty = True
        return episode

    # -- writing -----------------------------------------------------------
    def _payload(self, now: float) -> dict:
        return json.loads(json.dumps({
            "schema": SCHEMA, "at": now, "pid": os.getpid(), "started_at": self.started_at,
            "lines_seen": self.lines_seen, "faults": self.faults,
            "ring": {"lines": len(self.ring.lines), "chars": self.ring.chars,
                     "max_lines": self.ring.max_lines, "max_chars": self.ring.max_chars},
            "kernel": self.kernel.status(),
            "rules": {name: [rule.threshold, rule.window] for name, rule in RULES.items()},
            "statement_timeouts": {"window_seconds": FAMILY_WINDOW, "families": self.top_families(now),
                                   "statements": self.top_statements(now)},
            "signals": self.signals}))

    def flush(self, now: float | None = None, *, force: bool = False) -> bool:
        """Write the state file when a signal changed, ended, or a heartbeat is due."""
        now = self.clock() if now is None else now
        with self.lock:
            ended = [name for name, episode in self.signals.items()
                     if now - episode["last_fired_at"] >= QUIET_SECONDS]
            for name in ended:
                del self.signals[name]
            if not (force or ended or self.dirty or self.written_at is None
                    or now - self.written_at >= HEARTBEAT_SECONDS):
                return False
            self.dirty = False
            payload = self._payload(now)
        temporary = self.path.with_name(f".{STATE_FILE}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
        os.replace(temporary, self.path)
        self.written_at = now
        return True

    def tick(self, now: float | None = None) -> None:
        for line in self.kernel.read():
            self.feed("kernel", line, now)
        self.flush(now)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="log-monitor", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                self.faults += 1
            self.stopping.wait(POLL_SECONDS)

    def stop(self) -> None:
        self.stopping.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            self.flush(force=True)
        except OSError:
            pass
        self.kernel.close()


# -- consumers ----------------------------------------------------------------

def read_state(state_root) -> dict | None:
    try:
        descriptor = os.open(Path(state_root) / "core" / STATE_FILE,
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            if not os.path.isfile(stream.fileno()):
                return None
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            return None
        state = json.loads(raw)
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("schema") == SCHEMA else None


def active_signals(state: dict, now: float) -> dict:
    signals = state.get("signals") if isinstance(state.get("signals"), dict) else {}
    return {name: episode for name, episode in signals.items()
            if name in RULES and isinstance(episode, dict)
            and isinstance(episode.get("last_fired_at"), (int, float))
            and now - episode["last_fired_at"] < QUIET_SECONDS}


def _lead(episode: dict, state: dict | None) -> str:
    """What a class means for its reader, put before the counts."""
    name = episode.get("class")
    if name == "db_timeout_rate":
        timeouts = (state or {}).get("statement_timeouts")
        families = timeouts.get("families") if isinstance(timeouts, dict) else None
        top = families[0] if isinstance(families, list) and families and isinstance(families[0], dict) else None
        if top is None:
            return ""
        return (f"top statement timeout family in the last {_seconds(timeouts.get('window_seconds'))}: "
                f"\"{top.get('family')}\" x{top.get('count')}; ")
    if name == "projection_verify_failing":
        return f"{episode.get('count')} projection verify failures; the Brain is on history reads; memory will grow; "
    if name == "write_path_timeout":
        return "a write on the driver or remedy path failed on a database timeout, lock or conflict; "
    return ""


def describe(episode: dict, state: dict | None = None) -> str:
    """Signal, what it means, count, first and last time, the top signatures and one sample line."""
    sample = next((line for line in reversed(episode.get("sample") or []) if str(line).strip()), "")
    sources = ", ".join(sorted(episode.get("sources") or {})) or "unknown"
    top = sorted((episode.get("signatures") or {}).items(), key=lambda item: -item[1])[:3]
    text = (f"{episode.get('class')}: {_lead(episode, state)}{episode.get('count')} lines from "
            f"{_stamp(episode.get('first_at'))} "
            f"to {_stamp(episode.get('last_at'))} (fires at {episode.get('threshold')} in "
            f"{_seconds(episode.get('window_seconds'))}) from {sources}")
    if top:
        text += "; top: " + "; ".join(f"{signature} x{count}" for signature, count in top)
    return f"{text}; sample: {sample}"[:MESSAGE_CHARS]


def _supervised(state_root) -> bool:
    """True only in the core supervisor's own watchdog child (its ready file names this pid)."""
    try:
        ready = json.loads((Path(state_root) / "core" / "watchdog-ready.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(ready, dict) and ready.get("pid") == os.getpid()


def watchdog_findings(state_root, now: float, *, supervised: bool | None = None) -> tuple[dict, dict]:
    """One finding per signal class, plus the monitor's own silence, for the watchdog tick."""
    if not (_supervised(state_root) if supervised is None else supervised):
        return {}, {"applies": False}
    state = read_state(state_root)
    at = state.get("at") if state else None
    age = now - at if isinstance(at, (int, float)) else None
    if age is None or age > STALE_SECONDS:
        silent = ("core/log-signals.json is absent" if age is None
                  else f"core/log-signals.json was last written {int(age)} s ago")
        return ({MONITOR_SILENT: f"{silent}; the core's process errors are not being watched"},
                {"applies": True, "age_seconds": None if age is None else round(age)})
    active = active_signals(state, now)
    findings = {MONITOR_SILENT: None, **{CONDITION_PREFIX + name: None for name in RULES}}
    findings.update({CONDITION_PREFIX + name: describe(episode, state) for name, episode in active.items()})
    write_path = active.get("write_path_timeout", {})
    driver_only = bool(write_path.get("count")) and write_path.get("driver_advance_count") == write_path.get("count")
    return findings, {"applies": True, "age_seconds": round(age), "lines_seen": state.get("lines_seen"),
                      "kernel": state.get("kernel"), "active": sorted(active),
                      "driver_only_write_path": driver_only}


def event_payload(episode: dict) -> dict:
    keys = ("class", "count", "threshold", "window_seconds", "first_at", "last_at", "fired_at", "sources",
            "signatures")
    return {"kind": EVENT_KIND, "signal_id": episode["id"], **{key: episode.get(key) for key in keys},
            "sample": _sample(episode.get("sample") or [])}


def retain_signals(graph, state_root) -> dict:
    """One ``process.log_signal`` Event per new signal in the state file."""
    state = read_state(state_root)
    if state is None:
        return {"status": "absent"}
    recorded = []
    signals = state.get("signals") if isinstance(state.get("signals"), dict) else {}
    for name, episode in sorted(signals.items()):
        if name not in RULES or not isinstance(episode, dict) or not isinstance(episode.get("id"), str):
            continue
        if graph.events_with_kind_prefix(kind_prefix=EVENT_KIND, creator=CREATOR, limit=1,
                                         payload_equals={"kind": EVENT_KIND, "signal_id": episode["id"]}):
            continue
        recorded.append(graph.put_node("Event", event_payload(episode), {"creator": CREATOR}).id)
    return {"status": "recorded" if recorded else "unchanged", "events": recorded}


__all__ = ["LogMonitor", "KernelSource", "Ring", "RULES", "classify", "redact_line", "statement_family",
           "read_state",
           "active_signals", "describe", "watchdog_findings", "retain_signals", "event_payload"]
