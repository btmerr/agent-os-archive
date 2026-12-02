"""Derived phase-dwell analytics over persisted run streams (read-only).

Validated by the 2026-08-28 phase-mining probe over 1,100 historical runs:
engine streams decode into a small shared action vocabulary, behavioral
regimes (explore/edit/test/git/run) separate cleanly, failed runs over-dwell
in the explore/orient regimes, and the dwell-length tail is where wedges
live. This module keeps the deterministic half in-product: a fixed regime
taxonomy, per-stream-format dwell baselines mined from finished runs, and an
advisory trailing-dwell signal for a live run. It complements the existing
wedged-idle check (flat stdout + flat CPU): this one sees the soft wedge
where output still flows but the run circles one regime far beyond baseline.

Nothing here is authority. The baselines file is derived evidence — it can
be deleted and the system stays correct; only the advisory signal degrades
to "no_baselines". Reads never raise: an unreadable or unrecognized stream
yields no signal, not an error.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from pathlib import Path

BASELINES_SCHEMA = "agentos-phase-dwell-baselines.v1"
BASELINES_RELPATH = Path("analytics") / "phase-dwell-baselines.json"

#: Actions parsed from one stream are bounded; a runaway stream cannot make
#: the parser unbounded.
MAX_ACTIONS = 4000
#: Live-signal reads only this much of the stream tail; the trailing dwell
#: never needs the whole file.
TAIL_BYTES = 512 * 1024
#: A (format, regime) cell needs at least this many observed dwells before
#: its quantiles are treated as a baseline.
MIN_BASELINE_SAMPLES = 30
#: Early-outcome cohorts: how many leading actions define "early", and how
#: many labeled runs a cohort needs before its rate is shown.
EARLY_WINDOW = 30
MIN_EARLY_SAMPLES = 20

REGIMES = ("explore", "edit", "test", "git", "run")

_SHELL_WRAP = re.compile(r"^(/bin/z?sh|z?sh|bash)\s+-l?c\s+", re.S)
_TEST_HINT = re.compile(
    r"(pytest|unittest|test_gate|npm test|go test|discover)")

_READ_BASES = frozenset((
    "cat", "head", "tail", "sed", "awk", "less", "wc", "nl",
    "ls", "find", "tree", "stat", "file", "du",
))
_SEARCH_BASES = frozenset(("rg", "grep", "egrep", "ag"))

#: Structured tool names (claude / chat-format function names) -> regime.
_TOOL_REGIME = {
    "read": "explore", "read_file": "explore", "readfile": "explore",
    "grep": "explore", "glob": "explore", "search": "explore",
    "list": "explore", "ls": "explore",
    "edit": "edit", "write": "edit", "notebookedit": "edit",
    "apply_patch": "edit", "str_replace": "edit", "patch": "edit",
}
_SHELL_TOOLS = frozenset((
    "bash", "shell", "run", "run_command", "exec", "execute",
    "terminal", "run_terminal_cmd",
))


def _shell_regime(command: object) -> str:
    """Regime of one shell command by its leading executable."""
    text = _SHELL_WRAP.sub("", str(command or "").strip()).strip("'\" ")
    if _TEST_HINT.search(text):
        return "test"
    first = ""
    for part in re.split(r"[;&|]", text.lstrip("( "), maxsplit=1)[0].split():
        if "=" in part and not part.startswith(("/", ".")):
            continue
        first = part
        break
    base = os.path.basename(first).lower()
    if base in _SEARCH_BASES or base in _READ_BASES:
        return "explore"
    if base == "git":
        return "git"
    if base in ("apply_patch", "applypatch"):
        return "edit"
    return "run"


def _tool_regime(name: object, command: object = "") -> str | None:
    lowered = str(name or "").lower()
    if lowered in _SHELL_TOOLS:
        return _shell_regime(command)
    return _TOOL_REGIME.get(lowered)


# -- stream decoding --------------------------------------------------------

def stream_format(head: str) -> str | None:
    """Classify a stream by its first line; None means unrecognized."""
    line = head.split("\n", 1)[0].strip()
    try:
        first = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(first, dict):
        return None
    kind = str(first.get("type") or "")
    if kind in ("thread.started", "turn.started") or "item" in kind:
        return "codex"
    if kind == "system":
        return "claude"
    if first.get("role"):
        return "chat"
    if kind in ("step_start", "tool_use") or "part" in first:
        return "opencode"
    return None


def _actions_codex(lines) -> list:
    out = []
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if event.get("type") != "item.completed":
            continue
        item = event.get("item") or {}
        kind = item.get("type")
        if kind == "command_execution":
            out.append(_shell_regime(item.get("command")))
        elif kind in ("file_change", "patch_apply", "patch"):
            out.append("edit")
        elif kind == "mcp_tool_call":
            action = _tool_regime(item.get("tool") or item.get("name"))
            if action:
                out.append(action)
        if len(out) >= MAX_ACTIONS:
            break
    return out


def _actions_claude(lines) -> list:
    out = []
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if event.get("type") != "assistant":
            continue
        for block in (event.get("message") or {}).get("content") or ():
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            payload = block.get("input") or {}
            action = _tool_regime(block.get("name"), payload.get("command"))
            if action:
                out.append(action)
            if len(out) >= MAX_ACTIONS:
                return out
    return out


def _actions_chat(lines) -> list:
    out = []
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if event.get("role") != "assistant":
            continue
        for call in event.get("tool_calls") or ():
            fn = call.get("function") or {}
            command = ""
            try:
                parsed = json.loads(fn.get("arguments") or "")
                command = parsed.get("command") or ""
                if isinstance(command, list):
                    command = " ".join(str(part) for part in command)
            except (ValueError, TypeError, AttributeError):
                pass
            action = _tool_regime(fn.get("name"), command)
            if action:
                out.append(action)
            if len(out) >= MAX_ACTIONS:
                return out
    return out


def _actions_opencode(lines) -> list:
    out = []
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        part = event.get("part") or {}
        if event.get("type") == "tool_use" or part.get("type") == "tool":
            state = part.get("state") or {}
            payload = state.get("input") or {}
            action = _tool_regime(
                part.get("tool") or event.get("tool"),
                payload.get("command"))
            if action:
                out.append(action)
        if len(out) >= MAX_ACTIONS:
            break
    return out


_PARSERS = {"codex": _actions_codex, "claude": _actions_claude,
            "chat": _actions_chat, "opencode": _actions_opencode}


def _decode(path: Path, *, tail_only: bool) -> tuple[str, list] | None:
    """(format, regime-per-action) for a stream file; None if unusable.

    ``tail_only`` bounds the read to TAIL_BYTES for the live signal; the
    format is always sniffed from the file head.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            # Sniff from one whole (bounded) first line: a claude system-init
            # line grows with the engine's tool roster and already passes
            # 1900 chars in the live corpus — a fixed short read would
            # truncate it into invalid JSON and silently drop the stream.
            fmt = stream_format(handle.readline(65536))
            if fmt is None:
                return None
            if tail_only:
                size = os.fstat(handle.fileno()).st_size
                if size > TAIL_BYTES:
                    handle.seek(size - TAIL_BYTES)
                    handle.readline()  # drop the partial line
                else:
                    handle.seek(0)
            else:
                handle.seek(0)
            actions = [a for a in _PARSERS[fmt](handle) if a]
    except OSError:
        return None
    return fmt, actions


# -- dwell segmentation -----------------------------------------------------

def dwell_segments(actions) -> list[tuple[str, int]]:
    """Consecutive same-regime segments as (regime, length) pairs."""
    segments: list[tuple[str, int]] = []
    for regime in actions:
        if segments and segments[-1][0] == regime:
            segments[-1] = (regime, segments[-1][1] + 1)
        else:
            segments.append((regime, 1))
    return segments


def _quantile(sorted_values: list, q: float) -> int:
    if not sorted_values:
        return 0
    index = min(len(sorted_values) - 1, int(q * len(sorted_values)))
    return int(sorted_values[index])


# -- baselines --------------------------------------------------------------

def baselines_path(root: Path) -> Path:
    return Path(root) / BASELINES_RELPATH


def _early_band(share: float) -> str:
    if share >= 0.7:
        return "explore_high"
    if share >= 0.4:
        return "explore_mid"
    return "explore_low"


def rebuild_baselines(root: Path, *, runs_dir: Path | None = None,
                      labels: dict | None = None) -> dict:
    """Mine per-(format, regime) dwell quantiles from finished runs and
    persist them under ``<root>/analytics/``. Returns the written report.

    ``labels`` optionally maps run-directory basenames to "good"/"bad"
    (see graph_run_labels); labeled runs additionally feed the early-risk
    cohorts: what fraction of runs with this early explore share went bad.
    """
    runs = Path(runs_dir) if runs_dir is not None else Path(root) / "runs"
    dwells: dict[tuple[str, str], list] = defaultdict(list)
    early: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"n": 0, "bad": 0})
    scanned = labeled = 0
    if runs.is_dir():
        for entry in sorted(runs.iterdir()):
            stdout = entry / "stdout"
            if not (entry / "outcome").is_file() or not stdout.is_file():
                continue
            decoded = _decode(stdout, tail_only=False)
            if decoded is None or len(decoded[1]) < 10:
                continue
            fmt, actions = decoded
            scanned += 1
            for regime, length in dwell_segments(actions):
                dwells[(fmt, regime)].append(length)
            label = (labels or {}).get(entry.name)
            window = actions[:EARLY_WINDOW]
            if label in ("good", "bad") and len(window) >= 10:
                labeled += 1
                share = sum(1 for a in window if a == "explore") / len(window)
                cell = early[(fmt, _early_band(share))]
                cell["n"] += 1
                cell["bad"] += 1 if label == "bad" else 0
    formats: dict = {}
    for (fmt, regime), values in sorted(dwells.items()):
        values.sort()
        formats.setdefault(fmt, {})[regime] = {
            "n": len(values),
            "p50": _quantile(values, 0.50),
            "p95": _quantile(values, 0.95),
            "p99": _quantile(values, 0.99),
        }
    early_cohorts: dict = {}
    for (fmt, band), cell in sorted(early.items()):
        early_cohorts.setdefault(fmt, {})[band] = {
            "n": cell["n"], "bad": cell["bad"],
            "bad_rate": (round(cell["bad"] / cell["n"], 3)
                         if cell["n"] >= MIN_EARLY_SAMPLES else None),
        }
    report = {
        "schema": BASELINES_SCHEMA,
        "generated_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runs_scanned": scanned,
        "min_samples": MIN_BASELINE_SAMPLES,
        "formats": formats,
        "early_risk": {
            "window_actions": EARLY_WINDOW,
            "min_samples": MIN_EARLY_SAMPLES,
            "labeled_runs": labeled,
            "cohorts": early_cohorts,
            "advisory_only": True,
        },
    }
    target = baselines_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=1), encoding="utf-8")
    temp.replace(target)
    return report


def load_baselines(root: Path) -> dict | None:
    try:
        report = json.loads(baselines_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if report.get("schema") != BASELINES_SCHEMA:
        return None
    return report


# -- live advisory signal ---------------------------------------------------

def _early_actions(path: Path, fmt: str) -> list:
    """The first EARLY_WINDOW regimes from a bounded head read."""
    actions: list = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            head = handle.read(TAIL_BYTES)
    except OSError:
        return actions
    for action in _PARSERS[fmt](head.splitlines()):
        if action:
            actions.append(action)
        if len(actions) >= EARLY_WINDOW:
            break
    return actions


def early_risk_signal(stdout_path: Path, baselines: dict) -> dict | None:
    """Advisory early-outcome cohort lookup for one live run's stream."""
    decoded = _decode(Path(stdout_path), tail_only=True)
    if decoded is None:
        return None
    fmt = decoded[0]
    window = _early_actions(Path(stdout_path), fmt)
    if len(window) < 10:
        return None
    share = sum(1 for a in window if a == "explore") / len(window)
    band = _early_band(share)
    cohorts = (baselines.get("early_risk") or {}).get("cohorts") or {}
    cell = (cohorts.get(fmt) or {}).get(band) or {}
    return {
        "band": band,
        "explore_share": round(share, 3),
        "cohort_n": int(cell.get("n") or 0),
        "cohort_bad_rate": cell.get("bad_rate"),
    }


def dwell_signal(stdout_path: Path, baselines: dict) -> dict | None:
    """Advisory trailing-dwell verdict for one live run's stream.

    None when the stream is missing, unrecognized, or has no actions yet.
    ``exceeded_p95``/``exceeded_p99`` stay False when the baseline cell has
    fewer than MIN_BASELINE_SAMPLES observations.
    """
    decoded = _decode(Path(stdout_path), tail_only=True)
    if decoded is None or not decoded[1]:
        return None
    fmt, actions = decoded
    regime, dwell = dwell_segments(actions)[-1]
    cell = ((baselines.get("formats") or {}).get(fmt) or {}).get(regime) or {}
    usable = int(cell.get("n") or 0) >= MIN_BASELINE_SAMPLES
    return {
        "format": fmt,
        "regime": regime,
        "dwell_actions": dwell,
        "baseline": {"n": int(cell.get("n") or 0),
                     "p95": int(cell.get("p95") or 0),
                     "p99": int(cell.get("p99") or 0)},
        "exceeded_p95": bool(usable and dwell > int(cell.get("p95") or 0)),
        "exceeded_p99": bool(usable and dwell > int(cell.get("p99") or 0)),
    }


def phase_dwell_section(root: Path, *, now: float | None = None,
                        max_runs: int = 8) -> dict:
    """Doctor section: trailing-dwell signals for runs that look live.

    A live run has a stdout stream, no outcome file yet, and recent stream
    activity (mtime within one hour). Purely advisory and read-only.
    """
    root = Path(root)
    baselines = load_baselines(root)
    if baselines is None:
        return {"status": "no_baselines",
                "hint": "agentos phase-dwell rebuild"}
    moment = time.time() if now is None else now
    runs_dir = root / "runs"
    rows = []
    if runs_dir.is_dir():
        for entry in sorted(runs_dir.iterdir(), reverse=True):
            if len(rows) >= max_runs:
                break
            stdout = entry / "stdout"
            if (entry / "outcome").is_file() or not stdout.is_file():
                continue
            try:
                mtime = stdout.stat().st_mtime
            except OSError:
                continue
            if moment - mtime > 3600:
                continue
            signal = dwell_signal(stdout, baselines)
            if signal is not None:
                signal["early_risk"] = early_risk_signal(stdout, baselines)
                rows.append({"run": entry.name, **signal})
    return {
        "status": "ok",
        "generated_from": baselines.get("generated_at"),
        "runs_scanned_for_baselines": baselines.get("runs_scanned"),
        "live_runs": rows,
    }


# -- outcome labels from the graph (read-only) ------------------------------

# RECOMPOSE_BLOCKED is deliberately absent: it usually reflects base
# movement, not the run's own behavior, so it must not label a run "bad".
_FAILURE_STATES = frozenset({"FAILED", "RECOVERY_REQUIRED"})
_DELIVERED_STATES = frozenset({
    "DRAFT_READY", "MERGED", "ALREADY_SATISFIED"})


def graph_run_labels(graph_db: Path) -> dict:
    """Run labels from the PostgreSQL graph the live state root selects."""
    from .failure_index import native_event_rows
    from .report_graph import native_report_graph
    with native_report_graph(graph_db) as native:
        run_dir_of = {}
        for node in native.iter_type("Run", newest_first=False):
            run_dir = node.payload.get("run_dir")
            if run_dir:
                run_dir_of[str(node.id)] = os.path.basename(str(run_dir))
        return _label_runs(run_dir_of, native_event_rows(native))


def _label_runs(run_dir_of: dict, event_rows: list[dict]) -> dict:
    """Map run-directory basenames to "good"/"bad" from mission history.

    A launch transition names its run; the run is "bad" when the mission
    enters a failure state before the next launch, "good" when a delivery
    state arrives first. Runs whose window ends any other way (cancelled,
    still open) stay unlabeled.
    """
    by_mission: dict = defaultdict(list)
    for row in event_rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        # event id (ULID) breaks same-millisecond timestamp ties in
        # creation order, matching failure_episodes' ordering.
        by_mission[row["mission_id"]].append(
            (row["created_at"], row["event_id"],
             str(row["state"] or "").upper(),
             str(payload.get("run_id") or "")))
    labels: dict = {}
    for rows in by_mission.values():
        rows.sort()
        current_run = None
        for _, _, state, run_id in rows:
            if state == "RUNNING" and run_id:
                current_run = run_id
                continue
            if current_run is None:
                continue
            verdict = ("bad" if state in _FAILURE_STATES
                       else "good" if state in _DELIVERED_STATES else None)
            if verdict:
                basename = run_dir_of.get(current_run)
                if basename:
                    labels[basename] = verdict
                current_run = None
    return labels
