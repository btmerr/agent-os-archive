"""The executor egress cell: loopback-only Seatbelt plus a per-run allow-list proxy.

Seatbelt cannot name a remote address. Its ``remote ip`` filter accepts only
``*`` or ``localhost`` as the host (the compiler says "host must be * or
localhost in network address"), and a path filter such as
``(literal "1.2.3.4:443")`` never matches a TCP connect. So the kernel can deny
every socket except loopback, and nothing more precise. The precision comes
from user space: the supervisor runs one HTTP ``CONNECT`` proxy on 127.0.0.1
for the run, the engine reaches it through ``HTTPS_PROXY`` (codex, claude,
grok, kimi, opencode, and muse all honor it; probed 2026-09-07), and the proxy
admits only the allow-listed ``host:port`` pairs: the engine's own API hosts
plus the mission's declared destinations. Every ``CONNECT`` decision is
appended to ``egress.log`` in the run directory; ``egress.json`` records the
allow-list the run was given.

Two things bind the proxy to its run. Each run's proxy demands the run's own
credential (``Proxy-Authorization``, carried in the proxy URL the engine is
handed), so a concurrent run on the same host cannot borrow a peer's wider
allow-list. And the supervisor opens the log before the provider starts,
refusing a symlink and keeping the descriptor, while the cell profile denies
the executor any write to the manifest or the log: the evidence is the
supervisor's, not the executor's.

Staged: the ``scope.executor_egress`` policy is ``open`` by default, which
leaves every engine's network posture exactly as it was. ``scoped`` turns the
cell on for the write-sandboxed engines and for codex, which then runs inside
the Agent OS profile with its own sandbox off so one boundary governs both
writes and egress.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import json
import os
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence, TextIO

SCHEMA = "executor-egress.v1"
MANIFEST_NAME = "egress.json"
LOG_NAME = "egress.log"
MODES = frozenset({"open", "scoped"})
DEFAULT_PORT = 443
# Every spelling the engine CLIs consult (curl and Python read the lowercase
# forms; Node, Rust reqwest, and Bun read the uppercase ones).
PROXY_VARIABLES = (
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
    "https_proxy", "http_proxy", "all_proxy",
)
# Loopback bypasses the proxy: the profile already allows it directly, and a
# tool talking to the repository's own dev server must not be tunnelled.
NO_PROXY_VALUE = "localhost,127.0.0.1,::1"
NO_PROXY_VARIABLES = ("NO_PROXY", "no_proxy")
PROXY_USER = "agentos"
_HEADER_LIMIT = 16 * 1024
_HEADER_TIMEOUT = 10.0
_UPSTREAM_TIMEOUT = 30.0
_CHUNK = 65536


class EgressError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class EgressPolicy:
    """What one run may reach beyond loopback, decided from the mission."""

    mode: str
    destinations: tuple[str, ...] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise EgressError("egress.mode_invalid", self.mode)


OPEN = EgressPolicy("open", (), "policy:open")


def mission_egress(payload: Mapping[str, object], *, mode: str) -> EgressPolicy:
    """Decide the cell for one mission payload under the configured mode.

    ``network=false`` scopes egress to the engine's own hosts. ``network=true``
    with declared destinations adds them. A legacy ``network=true`` payload
    that declared nothing cannot be scoped truthfully, so it stays open.
    """
    if mode not in MODES:
        raise EgressError("egress.mode_invalid", str(mode))
    if mode == "open":
        return OPEN
    if not payload.get("network"):
        return EgressPolicy("scoped", (), "network=false")
    from .. import mission as mission_mod
    declared = mission_mod.declared_network_destinations(dict(payload))
    if declared is None:
        return EgressPolicy("open", (), "network=true without declared destinations")
    return EgressPolicy(
        "scoped", tuple(normalize_target(item) for item in declared),
        "network=true with declared destinations")


def normalize_target(value: str) -> str:
    """Canonical ``host:port`` for one destination; ``*`` keeps any port."""
    text = str(value).strip().lower()
    if not text or "://" in text or "/" in text or any(c.isspace() for c in text):
        raise EgressError("egress.target_invalid", str(value))
    host, port = text, str(DEFAULT_PORT)
    if text.startswith("["):
        close = text.find("]")
        if close < 1:
            raise EgressError("egress.target_invalid", str(value))
        host, suffix = text[1:close], text[close + 1:]
        if suffix:
            if not suffix.startswith(":"):
                raise EgressError("egress.target_invalid", str(value))
            port = suffix[1:]
    else:
        try:
            ipaddress.ip_address(text)
        except ValueError:
            head, separator, tail = text.rpartition(":")
            if separator and head:
                host, port = head, tail
    if port != "*" and not (port.isdigit() and 0 < int(port) < 65536):
        raise EgressError("egress.target_invalid", str(value))
    if not host:
        raise EgressError("egress.target_invalid", str(value))
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return f"{host}:{port}"
    rendered = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"{rendered}:{port}"


def is_loopback_target(target: str) -> bool:
    host = target.rpartition(":")[0]
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def allowlist(engine_hosts: Sequence[str], policy: EgressPolicy) -> tuple[str, ...]:
    """The exact set the proxy admits: engine hosts plus the mission's
    destinations, minus loopback (the profile allows that directly)."""
    entries = {normalize_target(item) for item in (*engine_hosts, *policy.destinations)}
    return tuple(sorted(item for item in entries if not is_loopback_target(item)))


@dataclass(frozen=True)
class ExecutorCell:
    """One run's scoped egress: who the engine is and what it may reach."""

    engine: str
    engine_hosts: tuple[str, ...]
    policy: EgressPolicy

    @property
    def allowlist(self) -> tuple[str, ...]:
        return allowlist(self.engine_hosts, self.policy)


def write_manifest(run_dir: Path, cell: ExecutorCell) -> Path:
    path = run_dir / MANIFEST_NAME
    payload = {
        "schema": SCHEMA,
        "mode": cell.policy.mode,
        "engine": cell.engine,
        "engine_hosts": [normalize_target(item) for item in cell.engine_hosts],
        "mission_destinations": list(cell.policy.destinations),
        "reason": cell.policy.reason,
        "allowlist": list(cell.allowlist),
        "no_proxy": NO_PROXY_VALUE,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def open_log(path: Path) -> TextIO:
    """Create the run's egress log with a descriptor the executor cannot
    redirect: it must not exist yet (``O_EXCL``), a symlink in its place is
    refused (``O_NOFOLLOW``), and the caller keeps the handle instead of ever
    reopening an executor-writable path."""
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
             | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise EgressError("egress.log_unavailable",
                          f"{path}: {exc.strerror}") from exc
    return os.fdopen(descriptor, "a", encoding="utf-8")


def read_manifest(run_dir: Path) -> dict[str, object] | None:
    """The run's manifest, validated; ``None`` when the run has no cell.

    A malformed manifest fails closed: the supervisor refuses to launch
    rather than running the engine with an allow-list it cannot trust.
    """
    path = run_dir / MANIFEST_NAME
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EgressError("egress.manifest_invalid", str(exc)) from exc
    if (not isinstance(payload, dict) or payload.get("schema") != SCHEMA
            or payload.get("mode") not in MODES
            or not isinstance(payload.get("allowlist"), list)
            or any(not isinstance(item, str) for item in payload["allowlist"])):
        raise EgressError("egress.manifest_invalid", path.as_posix())
    try:
        payload["allowlist"] = [normalize_target(item) for item in payload["allowlist"]]
    except EgressError as exc:
        raise EgressError("egress.manifest_invalid", exc.detail) from exc
    return payload


class AllowlistProxy:
    """An HTTP ``CONNECT`` proxy on loopback that admits only ``allowlist``.

    Runs its own asyncio loop on a daemon thread so the supervisor's plain
    polling loop stays untouched. Plain (non-CONNECT) requests are refused:
    every engine speaks HTTPS to its provider, so a tunnel is all the cell
    needs, and refusing the rest keeps the proxy from ever originating a
    request of its own. With a ``token`` every request must carry the run's
    own ``Proxy-Authorization`` (the engine gets it in the proxy URL), which
    is what keeps one run from using another run's proxy.
    """

    def __init__(self, allowlist: Sequence[str], *, log: TextIO,
                 token: str | None = None, host: str = "127.0.0.1") -> None:
        self._allowlist = frozenset(normalize_target(item) for item in allowlist)
        self._sink = log
        self._token = token
        self._credential = (
            base64.b64encode(f"{PROXY_USER}:{token}".encode()).decode()
            if token is not None else None)
        self._host = host
        self._port: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.base_events.Server | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._failure: BaseException | None = None
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._port is None:
            raise EgressError("egress.proxy_not_started")
        return self._port

    def permits(self, target: str) -> bool:
        host, _, port = target.rpartition(":")
        return target in self._allowlist or f"{host}:*" in self._allowlist

    def environment(self) -> dict[str, str]:
        userinfo = f"{PROXY_USER}:{self._token}@" if self._token is not None else ""
        url = f"http://{userinfo}{self._host}:{self.port}"
        variables = {name: url for name in PROXY_VARIABLES}
        for name in NO_PROXY_VARIABLES:
            variables[name] = NO_PROXY_VALUE
        return variables

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        if self._credential is None:
            return True
        value = headers.get("proxy-authorization", "")
        scheme, _, presented = value.strip().partition(" ")
        return (scheme.lower() == "basic"
                and hmac.compare_digest(presented.strip(), self._credential))

    def start(self) -> int:
        if self._thread is not None:
            raise EgressError("egress.proxy_already_started")
        self._thread = threading.Thread(
            target=self._serve, name="agentos-egress-proxy", daemon=True)
        self._thread.start()
        if not self._ready.wait(10.0):
            raise EgressError("egress.proxy_start_timeout")
        if self._failure is not None:
            raise EgressError("egress.proxy_start_failed", repr(self._failure))
        return self.port

    def stop(self, timeout: float = 5.0) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        if thread.is_alive():
            loop.call_soon_threadsafe(self._shutdown)
            thread.join(timeout)
        self._thread = None

    def _serve(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as exc:  # surfaced through start()
            self._failure = exc
            self._ready.set()

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stopped = self._loop.create_future()
        self._server = await asyncio.start_server(
            self._handle, self._host, 0, reuse_address=False)
        self._port = self._server.sockets[0].getsockname()[1]
        self._ready.set()
        async with self._server:
            await self._stopped
        for task in list(self._connections):
            task.cancel()
        if self._connections:
            await asyncio.gather(*self._connections, return_exceptions=True)

    def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
        if not self._stopped.done():
            self._stopped.set_result(None)

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            await self._tunnel(reader, writer)
        except asyncio.CancelledError:
            pass
        finally:
            self._connections.discard(task)
            writer.close()

    async def _tunnel(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), _HEADER_TIMEOUT)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, ConnectionError):
            return
        if len(head) > _HEADER_LIMIT:
            await self._refuse(writer, 431, "Request Header Fields Too Large")
            return
        request_line, _, header_block = head.decode("ascii", "replace").partition("\r\n")
        parts = request_line.split(" ")
        method = parts[0] if parts else ""
        raw_target = parts[1] if len(parts) > 1 else ""
        headers: dict[str, str] = {}
        for line in header_block.split("\r\n"):
            name, separator, value = line.partition(":")
            if separator and name.strip().lower() not in headers:
                headers[name.strip().lower()] = value.strip()
        if not self._authorized(headers):
            # Checked before anything else: a caller without this run's
            # credential learns nothing about the allow-list.
            self._log(target=raw_target, method=method, decision="unauthenticated")
            await self._refuse(writer, 407, "Proxy Authentication Required",
                               'Proxy-Authenticate: Basic realm="agentos-egress"')
            return
        if method != "CONNECT":
            self._log(target=raw_target, method=method, decision="refused")
            await self._refuse(writer, 405, "Method Not Allowed")
            return
        try:
            target = normalize_target(raw_target)
        except EgressError:
            self._log(target=raw_target, method=method, decision="refused")
            await self._refuse(writer, 400, "Bad Request")
            return
        if not self.permits(target):
            self._log(target=target, method=method, decision="denied")
            await self._refuse(writer, 403, "Forbidden")
            return
        host, _, port = target.rpartition(":")
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, int(port)), _UPSTREAM_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as exc:
            self._log(target=target, method=method, decision="unreachable",
                      error=str(exc))
            await self._refuse(writer, 502, "Bad Gateway")
            return
        counters = {"up": 0, "down": 0}
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(
                self._pump(reader, upstream_writer, counters, "up"),
                self._pump(upstream_reader, writer, counters, "down"),
            )
        finally:
            upstream_writer.close()
            self._log(target=target, method=method, decision="allowed",
                      bytes_up=counters["up"], bytes_down=counters["down"])

    @staticmethod
    async def _pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter,
                    counters: dict[str, int], key: str) -> None:
        try:
            while True:
                chunk = await source.read(_CHUNK)
                if not chunk:
                    break
                counters[key] += len(chunk)
                sink.write(chunk)
                await sink.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            try:
                if sink.can_write_eof():
                    sink.write_eof()
            except (ConnectionError, OSError):
                pass

    @staticmethod
    async def _refuse(writer: asyncio.StreamWriter, status: int, reason: str,
                      *extra_headers: str) -> None:
        try:
            lines = [f"HTTP/1.1 {status} {reason}", "Content-Length: 0",
                     "Connection: close", *extra_headers]
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    def _log(self, **entry: object) -> None:
        record = {"at": datetime.now(timezone.utc).isoformat(), **entry}
        self._sink.write(json.dumps(record, sort_keys=True) + "\n")
        self._sink.flush()


@dataclass
class RunCell:
    """A started cell: the proxy, its protected log, and the environment
    the provider must be handed."""

    proxy: AllowlistProxy
    log: TextIO

    @property
    def environment(self) -> dict[str, str]:
        return self.proxy.environment()

    def stop(self) -> None:
        self.proxy.stop()
        self.log.close()


def start_cell(run_dir: Path) -> RunCell | None:
    """Start the run's cell from its manifest; ``None`` when the run has none.

    The launcher (supervisor or canary) calls this before the provider
    starts and ``stop()`` after it exits, so the proxy and the log live for
    exactly the provider's lifetime. A fresh per-run token is minted here
    and reaches the engine only through the environment.
    """
    manifest = read_manifest(run_dir)
    if manifest is None or manifest["mode"] != "scoped":
        return None
    log = open_log(run_dir / LOG_NAME)
    proxy = AllowlistProxy(
        list(manifest["allowlist"]), log=log, token=secrets.token_urlsafe(24))
    try:
        proxy.start()
    except EgressError:
        log.close()
        raise
    return RunCell(proxy, log)


@contextmanager
def run_cell(run_dir: Path) -> Iterator[dict[str, str]]:
    """``with run_cell(run_dir) as environment:`` around one provider launch."""
    cell = start_cell(run_dir)
    try:
        yield cell.environment if cell is not None else {}
    finally:
        if cell is not None:
            cell.stop()
