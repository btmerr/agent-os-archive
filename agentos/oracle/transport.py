# vendored-in-spirit: agent-os agent_os/codex_cli_oracle_transport.py — the
# read-only exec/resume argv contract, live web search, and JSONL projection
# are preserved; the provenance-record and signed-checkpoint ceremony is gone.
"""Provider-neutral Oracle transports.

An Oracle turn is one read-only planning invocation: prompt in, final message
out, resumable thread id retained. The Oracle inspects repositories itself
through its own read-only tools — Agent OS hands it a working directory, not
a curated context bundle.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, replace
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from types import MappingProxyType
from typing import Callable, Protocol

import httpx

from .images import (
    OracleImageInput, OracleImageError, validated_images, image_files,
    claude_input, image_diagnostics, communicate_images,
)
from ..paths import state_root
from ..engine_quota import CODEX_AUTH_ERRORS
from ..runner.grok import GROK_DEFAULT_MODEL
from ..runner.muse import MUSE_DEFAULT_MODEL
from ..runner.opencode import OPENCODE_DEFAULT_MODEL

SAFE_TOOL_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
CODEX_ORACLE_MODEL = "gpt-6-astra"
CLAUDE_ORACLE_MODEL = "claude-opus-5-5"
#: High-effort Claude planning turns use Opus 5.5 like every other turn
#: (owner, 2026-10-30: "planning can be either codex astra or opus 5.5 or
#: both"). Fable needs usage credits; when they ran out every high-effort
#: planning turn failed. The 2026-10-07 Fable reservation is superseded.
CLAUDE_ORACLE_HIGH_EFFORT_MODEL = "claude-opus-5-5"
#: ClaudeOracleTransport's constructor default: choose the model per turn
#: from the turn's planning effort. Any explicit model, including
#: CLAUDE_ORACLE_MODEL itself, pins every turn instead.
EFFORT_SELECTED_MODEL = "effort-selected"


def claude_oracle_model(reasoning_effort: str | None) -> str:
    """The default Claude Oracle model for one turn's planning effort."""
    if reasoning_effort == "high":
        return CLAUDE_ORACLE_HIGH_EFFORT_MODEL
    return CLAUDE_ORACLE_MODEL
TURN_WATCHDOG_REPORT_SECONDS = 60.0
#: How long a stalled turn is tolerated before the watchdog ends it. With a
#: live stream, a turn is stalled once it has run past its expected duration
#: and written nothing new for another expected duration. Without a stream
#: nothing is observable, so the ceiling is twice the expected duration.
#: 2026-09-07: a codex turn held its connection open for 28 minutes with
#: zero bytes while the watchdog printed "unchanged" every minute.
TURN_STALL_GRACE_SECONDS = 10.0


class OracleError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


#: A resumable engine session id as it may appear in an engine's argv: never
#: an option (no leading dash), never whitespace or control characters.
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", re.ASCII)


def _check_session_id(thread_id: object) -> None:
    """Refuse a resume id an engine CLI could parse as something else."""
    if thread_id and not (isinstance(thread_id, str)
                          and _SESSION_ID.fullmatch(thread_id)):
        raise OracleError("oracle.session_id_invalid")


def _input_images(values, engine):
    try:
        images = validated_images(values)
    except OracleImageError as exc:
        raise OracleError(exc.code, exc.detail) from None
    if images and engine not in {'codex', 'claude'}:
        raise OracleError('oracle.input_images_unsupported', {'engine': engine})
    return images


def _json_events(stdout: str):
    """Decode provider JSONL with the same noise/malformed-line tolerance."""
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


class StrictResponseSchema(dict):
    """JSON schema carrying the product capability that submits it.

    ``dict`` inheritance keeps the value byte-for-byte JSON serializable while
    giving the Codex transport enough context to name the broken surface before
    a provider turn is launched.
    """

    def __init__(self, capability: str, schema: dict) -> None:
        super().__init__(schema)
        self.capability = capability


_STRICT_RESPONSE_SCHEMAS: dict[str, StrictResponseSchema] = {}


def strict_response_schema(capability: str, schema: dict) -> StrictResponseSchema:
    if not isinstance(capability, str) or not capability.strip():
        raise ValueError("strict response schema capability is required")
    if not isinstance(schema, dict):
        raise TypeError("strict response schema must be an object")
    registered_schema = StrictResponseSchema(capability.strip(), schema)
    _STRICT_RESPONSE_SCHEMAS.setdefault(
        registered_schema.capability, registered_schema)
    return registered_schema


def registered_strict_response_schemas() -> dict[str, StrictResponseSchema]:
    """Snapshot of product schemas registered for the Codex strict gate."""
    return dict(_STRICT_RESPONSE_SCHEMAS)


def validate_openai_strict_schema(
    schema: dict, *, capability: str | None = None,
) -> None:
    """Reject OpenAI-strict object-schema defects before provider inference.

    OpenAI strict structured output requires every object to be closed and
    every declared property to appear in ``required``. Optional values must be
    nullable instead of omitted. The walk covers nested properties, array
    items, definitions, and composition branches and reports the first exact
    schema path so a malformed capability never degrades into a vague CLI
    failure.
    """
    selected_capability = str(
        capability or getattr(schema, "capability", "structured_output")
    )

    def fail(path: str, reason: str, **detail: object) -> None:
        raise OracleError("oracle.request_schema_invalid", {
            "capability": selected_capability,
            "path": path,
            "reason": reason,
            **detail,
        })

    def walk(value: object, path: str) -> None:
        if isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]")
            return
        if not isinstance(value, dict):
            return
        declared_type = value.get("type")
        types = declared_type if isinstance(declared_type, list) else [declared_type]
        if "object" in types:
            if value.get("additionalProperties") is not False:
                fail(
                    f"{path}.additionalProperties",
                    "object schemas must set additionalProperties to false",
                )
            properties = value.get("properties")
            if not isinstance(properties, dict):
                fail(f"{path}.properties", "object schemas need a properties object")
            required = value.get("required")
            if not isinstance(required, list) or not all(
                    isinstance(item, str) for item in required):
                fail(f"{path}.required", "object schemas need a string required array")
            if len(required) != len(set(required)):
                fail(f"{path}.required", "required keys must be unique")
            missing = sorted(set(properties) - set(required))
            extra = sorted(set(required) - set(properties))
            if missing or extra:
                fail(
                    f"{path}.required",
                    "required must contain every property key exactly",
                    missing=missing,
                    extra=extra,
                )
        for key, item in value.items():
            walk(item, f"{path}.{key}")

    if not isinstance(schema, dict):
        fail("$", "schema must be an object")
    walk(schema, "$")


@dataclass(frozen=True)
class OracleTurn:
    engine_id: str
    thread_id: str | None
    message: str
    tokens: int | None
    raw_stdout: str


def _claude_env() -> dict[str, str]:
    """claude needs HOME/USER to reach its keychain credentials; codex
    resolves home via passwd and stays PATH-only."""
    return {"HOME": Path.home().as_posix(), "USER": os.environ.get("USER", "")}


def _claude_oauth_token(state_root_path: Path | None = None) -> str | None:
    """Read the optional owner-managed subscription credential safely.

    Duplicated from agentos/runner/claude.py under the bootstrap constraint:
    that module sits on the guarded lane whose reviewers this very fix
    restores, so the transport carries its own copy until a follow-up
    dedupe mission consolidates the two. Drift is guarded by a test in
    tests/test_adapters.py that imports both and compares filename and
    redaction behavior."""
    path = (state_root_path or state_root()) / "claude-oauth-token"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(
            f"claude OAuth credential is not safely readable: {path} ({exc})"
        ) from None
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError(
                f"claude OAuth credential must be a regular file: {path}")
        if metadata.st_uid != os.getuid():
            raise RuntimeError(
                f"claude OAuth credential must be owned by the current user: {path}")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise RuntimeError(
                f"claude OAuth credential must have mode 0600: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            fd = -1
            value = source.read().strip()
    except UnicodeError:
        raise RuntimeError(
            f"claude OAuth credential must contain valid UTF-8: {path}") from None
    finally:
        if fd >= 0:
            os.close(fd)
    return value or None


def _redact_claude_oauth_token(text: object, token: str | None) -> str:
    """Same rule as ClaudeAdapter.redact_oauth_token (drift-guarded test)."""
    value = str(text or "")
    return value.replace(token, "<redacted>") if token else value


def _run_streaming(
    argv: list[str], *, workdir: Path, prompt: str,
    timeout_seconds: float, stream_path: Path | None,
    extra_env: dict[str, str] | None = None,
    on_launch: Callable[[], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    output_filter: Callable[[str], str] | None = None,
) -> tuple[str, int, str]:
    """Run one turn writing stdout incrementally to stream_path (when given)
    so any client can live-tail the model's work. Returns (stdout, exit, stderr).

    The stream file is append-only across attempts, so the returned stdout is
    exactly THIS run's bytes: the pre-spawn file size is recorded and the
    capture is read back from that offset. Prior attempts' bytes stay on disk
    for live-tail history but never leak into this turn's projection."""
    import subprocess as sp

    env = {"PATH": SAFE_TOOL_PATH, **(extra_env or {})}
    stalled: dict[str, str] = {}

    def stop(process) -> None:
        process.terminate()
        try:
            process.wait(timeout=TURN_STALL_GRACE_SECONDS)
        except sp.TimeoutExpired:
            process.kill()

    def observed(call, *, activity_path: Path | None = None, process=None):
        started = last_change = time.monotonic()
        next_observation = started + TURN_WATCHDOG_REPORT_SECONDS
        last_bytes = 0
        limit = timeout_seconds if activity_path is not None else 2 * timeout_seconds
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(call)
            while True:
                try:
                    return pending.result(timeout=1 if cancelled else TURN_WATCHDOG_REPORT_SECONDS)
                except FutureTimeout:
                    if cancelled:
                        try:
                            stopped = cancelled()
                        except Exception:
                            stopped = True  # Lost authority/lease stops this bounded turn.
                        if stopped:
                            stop(process)
                            raise OracleError('oracle.cancelled')
                        if time.monotonic() < next_observation:
                            continue
                        next_observation = time.monotonic() + TURN_WATCHDOG_REPORT_SECONDS
                    activity = (
                        activity_path.stat().st_size
                        if activity_path is not None and activity_path.exists()
                        else 0
                    )
                    now = time.monotonic()
                    if activity != last_bytes:
                        last_bytes, last_change = activity, now
                    elapsed, idle = now - started, now - last_change
                    if (process is not None and not stalled
                            and elapsed >= limit and idle >= limit):
                        stalled["note"] = (
                            "oracle watchdog: turn stalled: terminated after "
                            f"{elapsed:.0f}s with no new output for {idle:.0f}s "
                            f"(expected {timeout_seconds:g}s)")
                        print(
                            "oracle watchdog: turn_alive=true "
                            f"output_bytes={activity} "
                            f"expected_duration_seconds={timeout_seconds:g} "
                            f"verdict=stalled elapsed_seconds={elapsed:.0f} "
                            f"idle_seconds={idle:.0f} action=terminate",
                            flush=True,
                        )
                        stop(process)
                        continue
                    print(
                        "oracle watchdog: turn_alive=true "
                        f"output_bytes={activity} "
                        f"expected_duration_seconds={timeout_seconds:g} "
                        "verdict=unchanged",
                        flush=True,
                    )

    def with_note(stderr: bytes | None) -> str:
        text = (stderr or b"").decode("utf-8", errors="replace")
        return text + ("\n" + stalled["note"] if stalled else "")

    if output_filter is not None:
        if stream_path is not None:
            stream_path.parent.mkdir(parents=True, exist_ok=True)
        process = sp.Popen(argv, cwd=workdir, env=env, shell=False,
                           stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE)
        if on_launch is not None:
            on_launch()
        stdout, stderr = observed(
            lambda: communicate_images(process, prompt, output_filter, stream_path),
            activity_path=stream_path, process=process)
        return stdout, process.returncode, output_filter(with_note(stderr))
    if stream_path is None:
        process = sp.Popen(
            argv, cwd=workdir, env=env, shell=False,
            stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE,
        )
        if on_launch is not None:
            on_launch()
        stdout, stderr = observed(
            lambda: process.communicate(input=prompt.encode("utf-8")),
            process=process)
        return (
            (stdout or b"").decode("utf-8", errors="replace"),
            process.returncode, with_note(stderr),
        )
    stream_path.parent.mkdir(parents=True, exist_ok=True)
    prior_bytes = stream_path.stat().st_size if stream_path.is_file() else 0
    with stream_path.open("ab", buffering=0) as out:
        process = sp.Popen(
            argv, cwd=workdir, env=env, shell=False,
            stdin=sp.PIPE, stdout=out, stderr=sp.PIPE,
        )
        if on_launch is not None:
            on_launch()
        _, stderr_bytes = observed(
            lambda: process.communicate(input=prompt.encode("utf-8")),
            activity_path=stream_path, process=process,
        )
    stdout = stream_path.read_bytes()[prior_bytes:].decode(
        "utf-8", errors="replace")
    return stdout, process.returncode, with_note(stderr_bytes)


def extract_json(message: str) -> dict:
    """Best-effort extraction of one JSON object from a model reply: raw,
    fenced, or embedded in prose. Raises OracleError when nothing parses.

    The whole reply is read leniently before the scan for complete objects:
    a raw control character or a stray backslash in a string (``\\w`` in a
    grep pattern) breaks only the outer object, and the scan would return a
    nested one (the Mission's ``limits``) that has no ``kind``. Three
    planning turns failed that way on 2026-11-06/07, and the repair turn was
    told the wrong field."""
    text = message.strip()
    whole = list(_whole_candidates(text))
    for parse in (json.loads, _loads_lenient):
        for candidate in whole:
            parsed = _parsed_object(parse, candidate)
            if parsed is not None:
                return parsed
    for candidate in _scanned_objects(text):
        parsed = _parsed_object(json.loads, candidate)
        if parsed is not None:
            return parsed
    raise OracleError("oracle.reply_not_json", text[:200])


def _parsed_object(parse, candidate: str) -> dict | None:
    try:
        parsed = parse(candidate)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


_ESCAPE = re.compile(r"\\(.)", re.DOTALL)


def _loads_lenient(candidate: str):
    """Parse with raw control characters allowed in strings and a backslash
    before a character JSON cannot escape kept as a literal backslash."""
    repaired = _ESCAPE.sub(
        lambda match: match.group(0) if match.group(1) in '"\\/bfnrtu'
        else "\\\\" + match.group(1), candidate)
    return json.loads(repaired, strict=False)


def _whole_candidates(text: str):
    yield text
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        yield fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        yield text[start:end + 1]


def _scanned_objects(text: str):
    # Concatenated objects ("{...}{...}" — grok emits progressive messages):
    # scan them all and prefer the LAST complete one (the final reply).
    decoder = json.JSONDecoder()
    found: list[str] = []
    index = text.find("{")
    while index != -1:
        try:
            _, end = decoder.raw_decode(text[index:])
            found.append(text[index:index + end])
            index = text.find("{", index + end)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
    yield from reversed(found)


class OracleTransport(Protocol):
    engine_id: str

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn: ...


class _CLIProcessBoundary:
    _remote = False

    def _runner(self, *args, **kwargs):
        return _run_streaming(*args, **kwargs)


class CodexOracleTransport(_CLIProcessBoundary):
    """Real `codex exec` planning turns: read-only sandbox, live web search,
    resume via `codex exec resume <thread_id>`, schema-forced final message."""

    engine_id = "codex"

    def __init__(
        self, *, executable: Path, model: str = CODEX_ORACLE_MODEL,
        reasoning_effort: str = "high",
    ) -> None:
        self.executable = executable
        self.model = model
        self.reasoning_effort = reasoning_effort

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn:
        images = _input_images(input_images, self.engine_id)
        _check_session_id(thread_id)
        schema_capability = None
        if schema is not None:
            schema_capability = str(
                getattr(schema, "capability", "structured_output"))
            validate_openai_strict_schema(
                schema, capability=schema_capability)
        disabled = (
            "hooks", "apps", "plugins", "multi_agent", "image_generation",
            "browser_use", "in_app_browser", "computer_use",
        )
        command = ["exec", "resume", thread_id] if thread_id else ["exec"]
        options = [
            "--ignore-user-config", "--ignore-rules", "--strict-config",
            "--skip-git-repo-check",
            "-c", 'sandbox_mode="read-only"',
            "-c", 'approval_policy="never"',
            # Tool execution needs Code Mode; the read-only sandbox still applies.
            "-c", "features.code_mode_host=true",
            "-c", "allow_login_shell=false",
            "-c", "shell_environment_policy.inherit=none",
            "-c", f'shell_environment_policy.set={{PATH="{SAFE_TOOL_PATH}"}}',
            "-c", 'web_search="live"',
            "-c", f'model_reasoning_effort="{reasoning_effort or self.reasoning_effort}"',
        ]
        for feature in disabled:
            options.extend(("--disable", feature))
        options.extend(("--json", "--model", model or self.model))
        with tempfile.TemporaryDirectory() as tmp:
            paths = image_files(images, tmp)
            for path in paths:
                options.extend(['--image', str(path)])
            if schema is not None:
                schema_path = Path(tmp) / "schema.json"
                schema_path.write_text(json.dumps(schema), encoding="utf-8")
                options.extend(("--output-schema", schema_path.as_posix()))
            options.append("-")
            argv = [self.executable.as_posix(), *command, *options]
            with image_diagnostics(images, paths=paths, stream_path=stream_path) as redact:
                stdout, returncode, stderr = self._runner(
                    argv, workdir=workdir, prompt=prompt,
                    timeout_seconds=timeout_seconds, stream_path=stream_path,
                    on_launch=on_launch,
                    **({'output_filter': redact} if images else {}),
                )
                stdout, stderr = redact(stdout), redact(stderr)
        if returncode != 0:
            stream_errors = [
                line for line in stdout.splitlines()
                if '"error"' in line or '"turn.failed"' in line
            ]
            provider_detail = " ".join(
                [" ".join(stderr.split()), " ".join(stream_errors)]
            ).strip()[-800:]
            if schema is not None and re.search(
                    r"invalid[_ ]json[_ ]schema|response[_ ]format.*schema|"
                    r"schema.*additionalProperties|schema.*required",
                    provider_detail, re.IGNORECASE):
                raise OracleError(
                    "oracle.request_schema_rejected",
                    {"capability": schema_capability,
                     "path": "$",
                     "provider_detail": provider_detail},
                )
            raise OracleError(
                "oracle.turn_failed",
                {"exit": returncode,
                 "stderr": " ".join(stderr.split())[:600],
                 "stream": " ".join(stream_errors)[-600:],
                 **({"failure_kind": "authentication"} if any(
                     marker in provider_detail for marker in CODEX_AUTH_ERRORS) else {})},
            )
        turn = self._project(stdout)
        _project_schema_checked_reply(turn.message, schema, thread_id=turn.thread_id)
        return turn

    def _project(self, stdout: str) -> OracleTurn:
        observed_thread: str | None = None
        final_message: str | None = None
        tokens: int | None = None
        failures: list[str] = []
        for event in _json_events(stdout):
            kind = event.get("type")
            if kind == "thread.started" and event.get("thread_id"):
                observed_thread = str(event["thread_id"])
            elif kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "error":
                    failures.append(str(item.get("message") or "tool error")[:300])
                if item.get("type") == "agent_message":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        final_message = text.strip()
            elif kind == "turn.completed":
                usage = event.get("usage") or {}
                total = usage.get("total_tokens")
                if not isinstance(total, int):
                    parts = [usage.get("input_tokens"), usage.get("output_tokens")]
                    total = sum(p for p in parts if isinstance(p, int)) or None
                if isinstance(total, int):
                    tokens = total
            elif kind in ("turn.failed", "error"):
                failures.append(str(event.get("message") or kind)[:300])
        if failures:
            raise OracleError("oracle.turn_reported_failure", failures)
        if final_message is None:
            raise OracleError("oracle.final_message_missing")
        return OracleTurn(
            engine_id=self.engine_id, thread_id=observed_thread,
            message=final_message, tokens=tokens, raw_stdout=stdout,
        )


class GrokOracleTransport(_CLIProcessBoundary):
    """xAI grok CLI planning turns: headless -p via --prompt-file, native
    --json-schema structured output, resume via --resume <sessionId>."""

    engine_id = "grok"

    def __init__(
        self, *, executable: Path, model: str = GROK_DEFAULT_MODEL,
    ) -> None:
        self.executable = executable
        self.model = model

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn:
        _input_images(input_images, self.engine_id)
        _check_session_id(thread_id)
        with tempfile.TemporaryDirectory() as tmp:
            prompt_path = Path(tmp) / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            argv = [
                self.executable.as_posix(),
                "--output-format", "streaming-json",
                "--permission-mode", "plan",
                "--cwd", workdir.as_posix(),
                "--model", model or self.model,
                "--prompt-file", prompt_path.as_posix(),
            ]
            if thread_id:
                argv.extend(["--resume", thread_id])
            if schema is not None:
                argv.extend(["--json-schema", json.dumps(schema)])
            stdout, returncode, stderr = self._runner(
                argv, workdir=workdir, prompt="",
                timeout_seconds=timeout_seconds, stream_path=stream_path,
                extra_env=_claude_env(),  # HOME/USER for ~/.grok auth
                on_launch=on_launch,
            )
        if returncode != 0:
            raise OracleError(
                "oracle.turn_failed",
                {"exit": returncode, "stderr": " ".join(stderr.split())[:600]},
            )
        session_id: str | None = None
        text_parts: list[str] = []
        tokens: int | None = None
        for event in _json_events(stdout):
            kind = event.get("type")
            if kind == "text" and isinstance(event.get("data"), str):
                text_parts.append(event["data"])
            elif kind == "error":
                raise OracleError(
                    "oracle.turn_reported_failure",
                    str(event.get("message") or "error")[:300],
                )
            elif kind == "end":
                session_id = event.get("sessionId") or session_id
                usage = event.get("usage") or {}
                if isinstance(usage.get("total_tokens"), int):
                    tokens = usage["total_tokens"]
        if not text_parts:
            raise OracleError("oracle.final_message_missing")
        message = "".join(text_parts).strip()
        _project_schema_checked_reply(message, schema, thread_id=session_id)
        return OracleTurn(
            engine_id=self.engine_id, thread_id=session_id,
            message=message, tokens=tokens,
            raw_stdout=stdout,
        )


class ClaudeOracleTransport(_CLIProcessBoundary):
    """`claude -p` planning turns in plan mode (read-only), resumable via
    --resume. No --output-schema equivalent: the caller embeds the schema in
    the prompt and validates the one returned effort."""

    engine_id = "claude"

    def __init__(self, *, executable: Path, model: str | None = EFFORT_SELECTED_MODEL,
                 state_root_path: Path | None = None, input_only: bool = False,
                 cancelled: Callable[[], bool] | None = None) -> None:
        self.executable = executable
        # ``model`` reads as the Opus default so consumers that copy a
        # configured pin (library review) stay on Opus at every effort.
        self._effort_selected = model == EFFORT_SELECTED_MODEL
        self.model = CLAUDE_ORACLE_MODEL if self._effort_selected else model
        self._state_root = Path(state_root_path) if state_root_path else None
        self._active_oauth_token: str | None = None
        self.input_only, self.cancelled = input_only, cancelled

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn:
        images = _input_images(input_images, self.engine_id)
        _check_session_id(thread_id)
        argv = [
            self.executable.as_posix(), "-p",
            "--output-format", "stream-json", "--verbose",
            "--setting-sources", "", "--strict-mcp-config",
            "--permission-mode", "plan",
            # No subagents: their full transcripts stream into this one and
            # were 70-75% of every planning stream that hit the Fly worker's
            # 1 MiB output cap (write.linux_output_too_large), which killed
            # the turn mid-plan (4 of 75 turns since 2026-10-20). The tool is
            # Agent in current CLIs and Task in older ones.
            "--disallowedTools", "Agent,Task",
        ]
        if self.input_only:
            if thread_id:
                raise OracleError('oracle.input_only_resume_refused')
            argv.extend(['--tools', '', '--mcp-config', '{"mcpServers":{}}',
                         '--disable-slash-commands', '--no-session-persistence'])
        if reasoning_effort:
            argv.extend(["--effort", reasoning_effort])
        if thread_id:
            argv.extend(["--resume", thread_id])
        chosen = model or (claude_oracle_model(reasoning_effort)
                           if self._effort_selected else self.model)
        if chosen:
            argv.extend(["--model", chosen])
        full_prompt = prompt
        if schema is not None:
            full_prompt += (
                "\n\nRespond with ONLY a JSON object matching this schema — "
                "no prose, no code fences:\n" + json.dumps(schema)
            )
        if images:
            argv.extend(['--input-format', 'stream-json'])
            full_prompt = claude_input(full_prompt, images, thread_id)
        token = None if self._remote else _claude_oauth_token(self._state_root)
        self._active_oauth_token = token
        env = _claude_env()
        if token is not None:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        prior_stream_bytes = (
            stream_path.stat().st_size
            if stream_path is not None and stream_path.is_file() else 0
        )
        with image_diagnostics(images, stream_path=stream_path) as redact:
            stdout, returncode, stderr = self._runner(
                argv, workdir=workdir, prompt=full_prompt,
                timeout_seconds=timeout_seconds, stream_path=stream_path,
                extra_env=env,
                on_launch=on_launch,
                **({'cancelled': self.cancelled} if self.cancelled is not None else {}),
                **({'output_filter': redact} if images else {}),
            )
            stdout, stderr = redact(stdout), redact(stderr)
        stdout = _redact_claude_oauth_token(stdout, token)
        stderr = _redact_claude_oauth_token(stderr, token)
        if stream_path is not None and token is not None:
            # _run_streaming tee'd the child's raw stdout into stream_path
            # (append mode) before redaction; rewrite only THIS run's segment
            # with the redacted capture, never clobbering prior attempts.
            with stream_path.open("r+b") as stream:
                stream.seek(prior_stream_bytes)
                stream.write(stdout.encode("utf-8"))
                stream.truncate()
        if returncode != 0:
            # Claude reports provider refusals (usage credits, 429) in the
            # stream-json result on stdout, not on stderr: keep them under the
            # Codex "stream" key so quota classification and the planning
            # engine fallback see them (2026-10-30 credit outage).
            stream_errors = [
                line for line in stdout.splitlines()
                if '"error"' in line or '"is_error":true' in line.replace(" ", "")
            ]
            raise OracleError(
                "oracle.turn_failed",
                {"exit": returncode, "stderr": " ".join(stderr.split())[:800],
                 "stream": " ".join(stream_errors)[-600:]},
            )
        session_id: str | None = None
        message: str | None = None
        for event in _json_events(stdout):
            if event.get("type") == "system" and event.get("subtype") == "init":
                session_id = event.get("session_id") or session_id
            elif event.get("type") == "result":
                session_id = event.get("session_id") or session_id
                if event.get("is_error"):
                    raise OracleError(
                        "oracle.turn_reported_failure",
                        event.get("subtype") or "error",
                    )
                if isinstance(event.get("result"), str):
                    message = event["result"]
        if message is None:
            raise OracleError("oracle.final_message_missing")
        _project_schema_checked_reply(message, schema, thread_id=session_id)
        return OracleTurn(
            engine_id=self.engine_id, thread_id=session_id,
            message=message, tokens=None, raw_stdout=stdout,
        )


_SCHEMA_TYPE_CHECKS = {
    "null": lambda item: item is None,
    "boolean": lambda item: type(item) is bool,
    "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
    "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
    "string": lambda item: isinstance(item, str),
    "array": lambda item: isinstance(item, list),
    "object": lambda item: isinstance(item, dict),
    # The schema of an undeclared key inside a closed object.
    "absent": lambda item: False,
}


def _schema_valid(value: object, schema: dict) -> bool:
    """Small JSON-Schema subset used by Agent OS turn/review schemas."""
    return _schema_mismatch(value, schema, "$") is None


def _json_type(value: object) -> str:
    return next((kind for kind, check in _SCHEMA_TYPE_CHECKS.items()
                 if check(value)), type(value).__name__)


def _schema_types(schema: dict) -> str:
    if "anyOf" in schema:
        return " or ".join(_schema_types(branch) for branch in schema["anyOf"])
    if "enum" in schema:
        return f"one of {schema['enum']!r}"
    expected = schema.get("type", "any")
    return " or ".join(expected) if isinstance(expected, list) else expected


def _scalar_matches(value: object, schema: dict) -> bool:
    expected = schema.get("type")
    choices = expected if isinstance(expected, list) else [expected]
    typed = expected is None or any(
        _SCHEMA_TYPE_CHECKS.get(kind, lambda _: True)(value) for kind in choices)
    return typed and value in schema.get("enum", [value])


def _first_mismatch(candidates) -> dict | None:
    return next(filter(None, (_schema_mismatch(*candidate) for candidate in candidates)), None)


def _schema_mismatch(value: object, schema: dict, path: str) -> dict | None:
    """The first rejected field as {field, expected, observed}, else None."""
    mismatch = {"field": path, "expected": _schema_types(schema),
                "observed": _json_type(value)}
    if "anyOf" in schema:
        valid = any(_schema_mismatch(value, branch, path) is None
                    for branch in schema["anyOf"])
        return None if valid else mismatch
    if not _scalar_matches(value, schema):
        return mismatch
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return _first_mismatch((item, schema["items"], f"{path}[{index}]")
                               for index, item in enumerate(value))
    return _object_mismatch(value, schema, path) if isinstance(value, dict) else None


def _object_mismatch(value: dict, schema: dict, path: str) -> dict | None:
    properties = schema.get("properties") or {}
    extra = {"type": "absent"} if schema.get("additionalProperties") is False else {}
    missing = [key for key in schema.get("required") or [] if key not in value]
    if missing:
        return {"field": f"{path}.{missing[0]}", "observed": "missing",
                "expected": _schema_types(properties.get(missing[0], {}))}
    return _first_mismatch((item, properties.get(key, extra), f"{path}.{key}")
                           for key, item in value.items())


def _checked_projection(projected, schema: dict | None, thread_id: str | None) -> None:
    """Refuse a failed or empty projected turn, then check its envelope."""
    if projected.errors:
        raise OracleError("oracle.turn_reported_failure", projected.errors)
    if not projected.final_message:
        raise OracleError("oracle.final_message_missing")
    _project_schema_checked_reply(projected.final_message, schema,
                                  thread_id=projected.session_id or thread_id)


def _planning_reply_envelope(parsed: dict, schema: dict) -> dict:
    """Wrap a valid bare planning body only when its kind is offered.

    Validate the whole candidate before inferring a kind; incomplete bodies
    retain their missing-kind error, and other response schemas stay strict.
    """
    if "kind" in parsed:
        return parsed
    properties = schema.get("properties") or {}
    kinds = (properties.get("kind") or {}).get("enum") or []
    candidates = []
    if "proposal" in kinds and "mission" in properties:
        candidates.append({"kind": "proposal", "text": "", "mission": parsed})
    if "project_plan" in kinds and {"text", "requirements", "groups"} <= parsed.keys():
        if isinstance(parsed["requirements"], list) and isinstance(parsed["groups"], list):
            candidates.append({**parsed, "kind": "project_plan"})
    for candidate in candidates:
        for key in schema.get("required") or []:
            if key not in candidate and _nullable(properties.get(key)):
                candidate[key] = None
        if _schema_valid(candidate, schema):
            return candidate
    return parsed


def _project_schema_checked_reply(message: str, schema: dict | None, *,
                                  thread_id: str | None = None) -> dict | None:
    """Shared final-turn reducer: extract JSON from a transport's final
    message and validate it against the caller's schema. A no-op (returns
    None) when no schema was requested. Raises oracle.reply_schema_invalid
    when the message is not JSON or does not match the schema (a mismatch
    carries the rejected field path and expected/observed types) — every
    transport funnels its response-shape check through here so a fix or an
    added keyword lands for all providers at once. When the transport knows
    the provider thread that produced the reply, the mismatch names it as
    ``thread_id`` so the caller can ask that same thread for a repaired
    envelope instead of abandoning the turn (planner.py, 2026-10-27)."""
    if schema is None:
        return None
    thread = {"thread_id": thread_id} if thread_id else {}
    try:
        parsed = _planning_reply_envelope(extract_json(message), schema)
    except OracleError:
        raise OracleError("oracle.reply_schema_invalid", {
            'field': '$', 'expected': 'JSON', 'observed': 'invalid_json',
            **thread, **_reply_evidence(message)}) from None
    if isinstance(parsed, dict):
        # The reply envelope's own optional keys (a sense request, say) are
        # nullable and required; a provider without strict structured
        # output may leave one out instead of writing null. That is the
        # same answer, so it is filled in here. Nested bodies (the Mission
        # contract) get no such tolerance: every field must be present.
        for key in schema.get("required") or []:
            if key not in parsed and _nullable(
                    (schema.get("properties") or {}).get(key)):
                parsed[key] = None
        # The one Mission field added after providers learned the contract:
        # a plan without requirements leaves covers null, and readiness
        # blocks a plan with requirements that omits it (2026-11-06).
        mission = parsed.get("mission")
        mission_schema = (schema.get("properties") or {}).get("mission") or {}
        if isinstance(mission, dict) and "covers" in (mission_schema.get("properties") or {}):
            mission.setdefault("covers", None)
    mismatch = _schema_mismatch(parsed, schema, "$")
    if mismatch is not None:
        raise OracleError("oracle.reply_schema_invalid",
                          {**mismatch, **thread, **_reply_evidence(message)})
    return parsed


#: Preserve the existing character budget as well as the UTF-8 byte ceiling.
REPLY_EXCERPT_CHARS, REPLY_EXCERPT_BYTES = 3000, 8192


def _reply_evidence(message: str) -> dict:
    """A bounded, redacted excerpt of a rejected reply and why it is not JSON.

    The planner's provider thread does not outlive its Fly Machine, so a
    reply that failed the shape check was lost and its cause unreadable
    (four planning jobs on 2026-11-06/07, one after the lenient read).
    """
    from ..flight_recorder import redact
    from ..runner.remote import redact_secret_material
    text = redact_secret_material(redact(message))
    evidence = {"reply_chars": len(text)}
    evidence["reply_excerpt"] = text.encode("utf-8")[:REPLY_EXCERPT_BYTES].decode(
        "utf-8", errors="ignore")[:REPLY_EXCERPT_CHARS]
    start, end = text.find("{"), text.rfind("}")
    try:
        json.loads(text[start:end + 1] if start != -1 and end > start else text)
    except json.JSONDecodeError as exc:
        evidence["reply_parse_error"] = f"{exc.msg} at line {exc.lineno} column {exc.colno}"
    return evidence


def _nullable(property_schema: object) -> bool:
    if not isinstance(property_schema, dict):
        return False
    declared = property_schema.get("type")
    return "null" in (declared if isinstance(declared, list) else [declared])


class OpenCodeOracleTransport(_CLIProcessBoundary):
    """Resumable OpenCode planning turns using its built-in read-only agent."""

    engine_id = "opencode"
    # The host-selected model/provider is opaque. Never claim this transport
    # is independent from an executor during overseer fallback.
    independent_review_eligible = False

    def __init__(
        self, *, executable: Path, model: str = OPENCODE_DEFAULT_MODEL,
    ) -> None:
        self.executable = executable
        self.model = model

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn:
        _input_images(input_images, self.engine_id)
        _check_session_id(thread_id)
        del reasoning_effort
        from ..runner.opencode import opencode_environment
        if not self._remote and not self.executable.is_file():
            raise OracleError("oracle.executable_missing", {
                "path": self.executable.as_posix(),
            })
        with tempfile.TemporaryDirectory() as tmp:
            argv = [self.executable.as_posix(), "--pure", "run",
                    "--format", "json", "--thinking", "--auto",
                    "--agent", "plan", "--dir", workdir.as_posix()]
            if thread_id:
                argv.extend(["--session", thread_id])
            argv.extend(["--model", model or self.model])
            full_prompt = prompt
            if schema is not None:
                full_prompt += (
                    "\n\nRespond with ONLY a JSON object matching this schema; "
                    "no prose or code fences:\n" + json.dumps(schema)
                )
            stdout, returncode, stderr = self._runner(
                argv, workdir=workdir, prompt=full_prompt,
                timeout_seconds=timeout_seconds, stream_path=stream_path,
                extra_env=opencode_environment(
                    run_dir=Path(tmp), network=True, planning=True,
                ),
                on_launch=on_launch,
            )
        if returncode != 0:
            raise OracleError("oracle.turn_failed", {
                "exit": returncode, "stderr": " ".join(stderr.split())[:800],
            })
        from ..runner.opencode import OpenCodeAdapter
        projected = OpenCodeAdapter(executable=self.executable).parse_stream(stdout)
        _checked_projection(projected, schema, thread_id)
        return OracleTurn(
            engine_id=self.engine_id, thread_id=projected.session_id or thread_id,
            message=projected.final_message, tokens=projected.tokens,
            raw_stdout=stdout,
        )


class KimiOracleTransport(_CLIProcessBoundary):
    """Kimi K3 plan-mode transport with one authoritative effort."""

    engine_id = "kimi"
    independent_review_eligible = False

    def __init__(self, *, executable: Path, model: str = "kimi-code/k3") -> None:
        self.executable = executable
        self.model = model

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn:
        _input_images(input_images, self.engine_id)
        _check_session_id(thread_id)
        del reasoning_effort
        full_prompt = prompt
        if schema is not None:
            full_prompt += ("\n\nRespond with ONLY a JSON object matching this schema; "
                            "no prose or code fences:\n" + json.dumps(schema))
        argv = [self.executable.as_posix(), "-p", full_prompt,
                # kimi >=0.27 forbids combining -p with --plan; plan mode was never
                # needed for a non-interactive oracle turn.
                "--output-format", "stream-json",
                "--add-dir", workdir.resolve().as_posix(),
                "-m", model or self.model]
        if thread_id:
            argv.extend(["-S", thread_id])
        stdout, returncode, stderr = self._runner(
            argv, workdir=workdir, prompt="", timeout_seconds=timeout_seconds,
            stream_path=stream_path, extra_env=_claude_env(),
            on_launch=on_launch,
        )
        if returncode != 0:
            raise OracleError("oracle.turn_failed", {
                "exit": returncode, "stderr": " ".join(stderr.split())[:800],
            })
        from ..runner.kimi import KimiAdapter
        # Kimi frames the final reply as role=assistant/content and may put a
        # long, fenced Oracle object after tool events and advisory prose. The
        # execution adapter normally retains only a bounded display tail; an
        # Oracle turn needs the complete assistant frame so extraction cannot
        # cut a valid object in half before strict schema validation.
        projected = KimiAdapter(executable=self.executable).parse_stream(
            stdout, preserve_final_message=True)
        if projected.errors:
            raise OracleError("oracle.turn_reported_failure", projected.errors)
        if not projected.final_message:
            raise OracleError("oracle.final_message_missing")
        parsed = _project_schema_checked_reply(projected.final_message, schema,
                                      thread_id=projected.session_id or thread_id)
        message = (
            json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
            if parsed is not None else projected.final_message
        )
        return OracleTurn(
            engine_id=self.engine_id,
            thread_id=projected.session_id or thread_id,
            message=message, tokens=projected.tokens,
            raw_stdout=stdout,
        )


class MuseOracleTransport(_CLIProcessBoundary):
    """Fresh, read-only Muse planning turns with graph-owned continuity.

    Muse 0.1.0 exposes ``--session-id`` but does not document it as a resume
    contract for ``exec``. Brain therefore never relies on Muse session state:
    every turn starts fresh and receives the graph-side role thread in its
    prompt. The CLI's own read-only flags keep shell, writes, and web tools off;
    the hermetic XDG home excludes personal settings and observer agents.
    """

    engine_id = "muse"
    independent_review_eligible = False

    def __init__(
        self, *, executable: Path, model: str = MUSE_DEFAULT_MODEL,
        state_root_path: Path | None = None,
    ) -> None:
        self.executable = executable
        self.model = model
        self._state_root = Path(state_root_path) if state_root_path else None

    def run_turn(
        self, *, prompt: str, workdir: Path, thread_id: str | None = None,
        schema: dict | None = None, model: str | None = None,
        timeout_seconds: float = 900, reasoning_effort: str | None = None,
        stream_path: Path | None = None,
        on_launch: Callable[[], None] | None = None,
        input_images: tuple[OracleImageInput, ...] = (),
    ) -> OracleTurn:
        _input_images(input_images, self.engine_id)
        # A Muse exec session is not a documented resumable Oracle contract.
        # Graph context in prompt is authoritative; this hint is disposable.
        del thread_id
        full_prompt = prompt
        if schema is not None:
            full_prompt += (
                "\n\nRespond with ONLY a JSON object matching this schema; "
                "no prose or code fences:\n" + json.dumps(schema))
        from ..runner.muse import MuseAdapter
        adapter = MuseAdapter(
            executable=self.executable, model=model or self.model,
            state_root_path=self._state_root)
        with tempfile.TemporaryDirectory() as tmp:
            prompt_path = Path(tmp) / "prompt.txt"
            prompt_path.write_text(full_prompt, encoding="utf-8")
            argv = [
                self.executable.as_posix(), "exec", "--json",
                "--no-session-log", "--disable-write", "--disable-shell",
                "--disable-web-tools", "--no-foreign-personal-context",
                "--user-input-auto-resolve", "--max-model-steps", "4",
                "--max-tool-output-bytes", "4096",
                "--model", model or self.model,
            ]
            if reasoning_effort:
                argv.extend(["--reasoning-effort", reasoning_effort])
            argv.extend(["--prompt-file", prompt_path.as_posix()])
            stdout, returncode, stderr = self._runner(
                argv, workdir=workdir, prompt="",
                timeout_seconds=timeout_seconds, stream_path=stream_path,
                extra_env=({} if self._remote else adapter.environment_for_run(
                    run_dir=Path(tmp), network=True)),
                on_launch=on_launch,
            )
        if returncode != 0:
            raise OracleError("oracle.turn_failed", {
                "exit": returncode, "stderr": " ".join(stderr.split())[:800],
            })
        projected = adapter.parse_stream(stdout)
        # No thread to repair on: a Muse session is never resumed.
        _checked_projection(projected, schema, None)
        return OracleTurn(
            engine_id=self.engine_id,
            # Observed for provenance only. The next turn intentionally starts
            # fresh because continuity authority is graph state.
            thread_id=projected.session_id,
            message=projected.final_message, tokens=projected.tokens,
            raw_stdout=stdout,
        )


# -- G=20 logprob-expectation review scorer ---------------------------------
#
# A provider-neutral OpenAI-compatible-completions scorer: request one score
# token, read its top-20 returned logprobs, map the returned token strings
# onto the fixed A-T grade alphabet (G=20), and reduce that distribution to
# one deterministic expected score in [0, 1]. Endpoint, model, and
# credential are explicit configuration read once from the service state
# root; ScorerUnavailable represents exactly one condition -- no
# configuration file exists -- and every other misconfiguration (malformed
# JSON, an incomplete grade-token map, an invalid credential) raises instead
# of degrading to that sentinel.

GRADES = "ABCDEFGHIJKLMNOPQRST"
_GRADE_SET = frozenset(GRADES)
_GRADE_VALUE = {grade: index / (len(GRADES) - 1) for index, grade in enumerate(GRADES)}
_VISIBLE_ASCII = frozenset(range(0x21, 0x7F))
#: Providers round logprobs: a certain top token arrives as exactly 0.0
#: (probability 1) beside small alternatives, so the returned mass can sit
#: just above 1. That failed two binding reviews on 2026-11-14
#: (scorer.impossible_mass); a real defect such as two 0.9 grades still does.
_MASS_TOLERANCE = 1e-2
SCORER_CONFIG_FILENAME = "review_scorer.json"
SCORER_LEGACY_PROFILE = "chat-logprobs-v1"
SCORER_SOL_PROFILE = "gpt-6-sol-logprobs-v1"


class ScorerConfigError(RuntimeError):
    """Raised for every scorer-construction defect except a missing config
    file: malformed JSON, an invalid grade-token map, or a credential that
    fails existence/ownership/mode/content validation. Never carries secret
    bytes -- only stable codes, path strings, and exception type names."""

    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


class ScorerResponseError(RuntimeError):
    """Raised when a scoring endpoint's response cannot be reduced to a
    grade expectation: malformed logprobs, zero observed grade mass,
    ambiguous duplicate tokens, or impossible total probability mass."""

    def __init__(self, code: str, detail: object = None, *, provider_observation=None) -> None:
        self.code = code
        self.detail = detail
        self.provider_observation = provider_observation
        super().__init__(code + (f": {detail}" if detail is not None else ""))


class ScorerUnavailable:
    """The sole representation of exactly one condition: no scorer
    configuration file exists at the service state root. Never returned for
    a malformed configuration, an invalid credential, or an endpoint
    failure -- those raise ScorerConfigError instead."""

    reason = "scorer.no_configuration"


@dataclass(frozen=True)
class ScoreResult:
    expected_score: float
    grade_distribution: dict[str, float]
    observed_grade_mass: float
    observed_non_grade_mass: float
    omitted_mass: float
    provider_observation: dict | None = None


def _scorer_parameters(profile: str, model: str) -> dict:
    """Explicit request compatibility, never a fallback to a weaker protocol."""
    parameters = {"temperature": 0, "logprobs": True, "top_logprobs": len(GRADES)}
    if profile == SCORER_SOL_PROFILE:
        if model != "gpt-6-sol":
            raise ScorerConfigError("scorer.model_profile_unsupported")
        return {**parameters, "reasoning_effort": "none", "max_completion_tokens": 1}
    if profile != SCORER_LEGACY_PROFILE:
        raise ScorerConfigError("scorer.request_profile_invalid")
    if not isinstance(model, str) or model.startswith(("gpt-6-", "gpt-6.")):
        raise ScorerConfigError("scorer.model_profile_unsupported")
    return {**parameters, "max_tokens": 1}


def _scorer_identity_value(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[\w.\-:/]{1,200}", value, re.ASCII) else None


def _scorer_usage(raw: object) -> dict | None:
    """Only observed, valid token counts; absent/invalid counts remain unknown."""
    from ..usage import _number
    if not isinstance(raw, dict):
        return None
    result = {key: _number(raw.get(key), integer=True)
              for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
    for group, keys in (
            ("prompt_tokens_details", ("cached_tokens", "audio_tokens")),
            ("completion_tokens_details", ("reasoning_tokens", "audio_tokens",
                                          "accepted_prediction_tokens", "rejected_prediction_tokens"))):
        detail = raw.get(group)
        result[group] = ({key: _number(detail.get(key), integer=True) for key in keys}
                         if isinstance(detail, dict) else None)
    return result


def _scorer_observation(body: dict, duration_ms: int) -> dict:
    choices = body.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    return {
        "resolved_model": _scorer_identity_value(body.get("model")),
        "response_id": _scorer_identity_value(body.get("id")),
        "finish_reason": _scorer_identity_value(choice.get("finish_reason")) if isinstance(choice, dict) else None,
        "service_tier": _scorer_identity_value(body.get("service_tier")),
        "usage": _scorer_usage(body.get("usage")),
        "duration_ms": duration_ms,
        "cost_usd": None, "cost_missing_reason": "provider_did_not_report_cost",
    }


def _validate_credential_bytes(raw: bytes) -> str:
    """Accept only one or more visible ASCII characters (0x21-0x7E),
    optionally followed by exactly one trailing LF that is stripped. CR
    anywhere, embedded LF, NUL/tab/space/DEL/other controls, non-ASCII
    bytes, and empty or whitespace-only content are all rejected."""
    if not raw:
        raise ScorerConfigError("scorer.credential_empty")
    if b"\r" in raw:
        raise ScorerConfigError("scorer.credential_invalid_bytes")
    body = raw[:-1] if raw.endswith(b"\n") else raw
    if not body:
        raise ScorerConfigError("scorer.credential_empty")
    if b"\n" in body:
        raise ScorerConfigError("scorer.credential_invalid_bytes")
    if any(byte not in _VISIBLE_ASCII for byte in body):
        raise ScorerConfigError("scorer.credential_invalid_bytes")
    return body.decode("ascii")


def _load_scorer_credential(path: Path) -> str:
    """Load and validate exactly the configured credential path: it must
    exist, be a regular non-symlink file owned by the current user with
    mode exactly 0600, before its content is validated. No fallback to any
    other filename, environment variable, or path."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ScorerConfigError(
            "scorer.credential_unreadable", type(exc).__name__) from None
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ScorerConfigError("scorer.credential_not_regular_file")
        if metadata.st_uid != os.getuid():
            raise ScorerConfigError("scorer.credential_wrong_owner")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ScorerConfigError("scorer.credential_mode_invalid")
        with os.fdopen(fd, "rb") as source:
            fd = -1
            raw = source.read()
    finally:
        if fd >= 0:
            os.close(fd)
    return _validate_credential_bytes(raw)


def _validate_grade_token_ids(raw: object) -> dict[str, int] | None:
    """A configured grade-token map must cover A-T exactly, with unique
    non-negative integer token identifiers. Absent configuration means the
    endpoint's response is classified by returned token string instead."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ScorerConfigError("scorer.grade_token_ids_invalid", "not_object")
    if set(raw) != _GRADE_SET:
        raise ScorerConfigError("scorer.grade_token_ids_incomplete", {
            "missing": sorted(_GRADE_SET - set(raw)),
            "extra": sorted(set(raw) - _GRADE_SET),
        })
    token_ids: dict[str, int] = {}
    seen: set[int] = set()
    for grade in GRADES:
        token_id = raw[grade]
        if isinstance(token_id, bool) or not isinstance(token_id, int) or token_id < 0:
            raise ScorerConfigError(
                "scorer.grade_token_ids_invalid", f"{grade}={token_id!r}")
        if token_id in seen:
            raise ScorerConfigError("scorer.grade_token_ids_duplicate", token_id)
        seen.add(token_id)
        token_ids[grade] = token_id
    return token_ids


def _build_grade_aliases() -> MappingProxyType[str, str]:
    """Build the frozen grade-token alias map from exactly two aliases per
    grade -- the bare letter and one ASCII space followed by the letter --
    raising on any duplicate so a colliding alias can never silently
    overwrite an earlier entry."""
    aliases: dict[str, str] = {}
    for grade in GRADES:
        for alias in (grade, f" {grade}"):
            if alias in aliases:
                raise ValueError(f"duplicate grade alias: {alias!r}")
            aliases[alias] = grade
    return MappingProxyType(aliases)


_GRADE_ALIASES = _build_grade_aliases()


def _classify_token(token: str) -> str | None:
    """Exact lookup only -- no strip, no whitespace normalization. A token
    is a grade if and only if it is one of the frozen aliases: the bare
    letter A-T, or that letter preceded by exactly one ASCII space."""
    return _GRADE_ALIASES.get(token)


class GradeScorer:
    """Provider-neutral G=20 logprob-expectation scorer against an
    OpenAI-compatible chat-completions endpoint: request one score token
    with its top-20 logprobs, classify each returned token string as a
    grade or not, and reduce the observed grade distribution to one
    deterministic expected score in [0, 1]."""

    def __init__(
        self, *, endpoint: str, model: str, credential: str | None,
        grade_token_ids: dict[str, int] | None = None,
        client: httpx.Client | None = None, timeout: float = 30.0,
        request_profile: str = SCORER_LEGACY_PROFILE,
    ) -> None:
        self.endpoint = endpoint
        self.model = model
        self.request_profile = request_profile
        self.request_parameters()  # Refuse unsupported profiles before any HTTP client or request.
        self._credential = credential
        self.grade_token_ids = (
            dict(grade_token_ids) if grade_token_ids is not None else None)
        self._client = client if client is not None else httpx.Client(timeout=timeout)

    def request_parameters(self) -> dict:
        return _scorer_parameters(self.request_profile, self.model)

    def configuration(self) -> dict:
        return {"endpoint": self.endpoint, "model": self.model,
                "grade_token_ids": self.grade_token_ids or {},
                "request_profile": self.request_profile,
                "request_parameters": self.request_parameters()}

    def _request_payload(self, prompt: str) -> dict:
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            **self.request_parameters(),
        }
        if self.grade_token_ids is not None:
            payload["logit_bias"] = {
                str(token_id): 100 for token_id in self.grade_token_ids.values()
            }
        return payload

    def score(self, prompt: str) -> ScoreResult:
        headers = {"Content-Type": "application/json"}
        if self._credential is not None:
            headers["Authorization"] = f"Bearer {self._credential}"
        started = time.monotonic()
        try:
            response = self._client.post(
                self.endpoint, json=self._request_payload(prompt), headers=headers)
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPError as exc:
            raise ScorerResponseError(
                "scorer.request_failed", type(exc).__name__) from None
        except ValueError as exc:
            raise ScorerResponseError(
                "scorer.response_not_json", type(exc).__name__) from None
        observation = _scorer_observation(
            body if isinstance(body, dict) else {}, max(0, round((time.monotonic() - started) * 1000)))
        try:
            result = _project_score(body)
        except ScorerResponseError as exc:
            exc.provider_observation = observation
            raise
        return replace(result, provider_observation=observation)


def _project_score(body: dict) -> ScoreResult:
    try:
        top = body["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ScorerResponseError(
            "scorer.malformed_logprobs", type(exc).__name__) from None
    if not isinstance(top, list) or not top:
        raise ScorerResponseError("scorer.malformed_logprobs", "empty_top_logprobs")
    grade_mass = {grade: 0.0 for grade in GRADES}
    non_grade_mass = 0.0
    seen_tokens: set[str] = set()
    for item in top:
        if not isinstance(item, dict):
            raise ScorerResponseError("scorer.malformed_logprobs", "entry_not_object")
        token, logprob = item.get("token"), item.get("logprob")
        if not isinstance(token, str):
            raise ScorerResponseError("scorer.malformed_logprobs", "token_not_string")
        if token in seen_tokens:
            raise ScorerResponseError("scorer.duplicate_token")
        seen_tokens.add(token)
        if isinstance(logprob, bool) or not isinstance(logprob, (int, float)):
            raise ScorerResponseError("scorer.malformed_logprobs", "logprob_not_number")
        logprob = float(logprob)
        if not math.isfinite(logprob) or logprob > 1e-9:
            raise ScorerResponseError("scorer.malformed_logprobs", "logprob_out_of_range")
        probability = math.exp(logprob)
        grade = _classify_token(token)
        if grade is not None:
            grade_mass[grade] += probability
        else:
            non_grade_mass += probability
    observed_grade_mass = sum(grade_mass.values())
    total_returned_mass = observed_grade_mass + non_grade_mass
    if total_returned_mass > 1.0 + _MASS_TOLERANCE:
        raise ScorerResponseError("scorer.impossible_mass")
    if observed_grade_mass <= 0.0:
        raise ScorerResponseError("scorer.no_grade_probability")
    omitted_mass = max(0.0, 1.0 - total_returned_mass)
    grade_distribution = {
        grade: grade_mass[grade] / observed_grade_mass for grade in GRADES}
    expected_score = sum(
        grade_distribution[grade] * _GRADE_VALUE[grade] for grade in GRADES)
    return ScoreResult(
        expected_score=expected_score,
        grade_distribution=grade_distribution,
        observed_grade_mass=observed_grade_mass,
        observed_non_grade_mass=non_grade_mass,
        omitted_mass=omitted_mass,
    )


def build_review_scorer(state_root_path: Path) -> "GradeScorer | ScorerUnavailable":
    """Load review-scorer configuration once from the service state root.

    Absence of state_root/review_scorer.json is the only condition
    represented by ScorerUnavailable; every other defect -- malformed JSON,
    a missing required field, an incomplete grade-token map, or a
    credential that fails validation -- raises ScorerConfigError and stops
    construction instead."""
    path = Path(state_root_path) / SCORER_CONFIG_FILENAME
    if not path.exists():
        return ScorerUnavailable()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ScorerConfigError(
            "scorer.config_invalid", type(exc).__name__) from None
    if not isinstance(raw, dict):
        raise ScorerConfigError("scorer.config_invalid", "root_not_object")
    allowed = {"endpoint", "model", "credential_path", "grade_token_ids", "request_profile"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ScorerConfigError("scorer.config_unknown_field", ",".join(unknown))
    endpoint, model = raw.get("endpoint"), raw.get("model")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ScorerConfigError("scorer.endpoint_invalid")
    if not isinstance(model, str) or not model.strip():
        raise ScorerConfigError("scorer.model_invalid")
    if "credential_path" not in raw:
        raise ScorerConfigError("scorer.credential_path_required")
    credential_path = raw["credential_path"]
    credential: str | None = None
    if credential_path is not None:
        if (not isinstance(credential_path, str)
                or not Path(credential_path).is_absolute()):
            raise ScorerConfigError("scorer.credential_path_invalid")
        credential = _load_scorer_credential(Path(credential_path))
    grade_token_ids = _validate_grade_token_ids(raw.get("grade_token_ids"))
    return GradeScorer(
        endpoint=endpoint, model=model, credential=credential,
        grade_token_ids=grade_token_ids,
        request_profile=raw.get("request_profile", SCORER_LEGACY_PROFILE),
    )


def select_cli_transport(engine, *, executable=None, state_root_path=None, hosts=None,
                         fly=None, **options):
    """Choose a local CLI or a registered Fly worker without probing either."""
    constructors = {"codex": CodexOracleTransport, "claude": ClaudeOracleTransport,
        "grok": GrokOracleTransport, "kimi": KimiOracleTransport,
        "opencode": OpenCodeOracleTransport, "muse": MuseOracleTransport}
    if engine not in constructors:
        raise OracleError("oracle.transport_unavailable", {"engine": engine})
    if state_root_path is not None and engine in {"claude", "muse"}:
        options["state_root_path"] = state_root_path
    if executable is not None:
        return constructors[engine](executable=executable, **options)
    from ..runner.remote import load_hosts, oracle_role_first, HostConfigError
    from .remote_turn import FlyOracleTransport
    root = Path(state_root_path) if state_root_path else state_root()
    try:
        registered = load_hosts(root) if hosts is None else hosts
    except (HostConfigError, OSError):
        registered = ()
    hosts = oracle_role_first(
        item for item in registered if item.kind == "fly" and engine in item.engines)
    if not hosts:
        raise OracleError("oracle.transport_unavailable", {"engine": engine})
    delegate = constructors[engine](executable=Path("/usr/local/bin") / engine, **options)
    return FlyOracleTransport(delegate, hosts[0], state_root=root, fly=fly, alternates=hosts[1:])
