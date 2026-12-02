"""Ephemeral, read-only Oracle turns on registered Fly engine workers.

Provider argv construction and transcript projection stay in transport.py.
Only their process boundary moves: inputs are staged in a private runtime,
the worker uses its own login, and every call shares one monotonic deadline.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import threading
import time
import uuid

from ..runner.fly_exec import ORACLE_TURN_PREFIX, FlyExecTransport, release_finished_runs
from ..runner.host_lease import TURN_LEASE_WAIT_SECONDS, HostLease
from ..runner.linux_sandbox import ORACLE_SESSION_ROOT
from ..runner.remote import RemoteError
from .transport import OracleError

SNAPSHOT_LIMIT = 64 * 1024 * 1024
# Planning reads text; images, PDFs and other binaries stay out of the
# per-turn snapshot (agent-os-v1: 95 MB binary of 127 MB tracked).
BINARY_SUFFIXES = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.pdf', '.mp4',
                             '.mov', '.zip', '.gz', '.tgz', '.ttf', '.otf', '.woff', '.woff2',
                             '.heic', '.sqlite3', '.bin', '.car'})
TURN_INPUT_LIMIT = 16 * 1024 * 1024
RUN_RELEASE_SECONDS = 30.0  # how often a waiting turn looks for its process's finished runs
SESSION_ROOT = ORACLE_SESSION_ROOT
# A core restart stops the process polling a turn, but the turn keeps running
# on its worker. Its location is recorded here so the restarted core polls the
# same turn instead of launching a new 10-15 minute one (30 of 40 failed
# planning jobs on 2026-10-14 were restart-fenced). Plan:
# corpus/plans/2026-10-14-hot-restarts-on-the-fly-core.md, step 1.
TURN_RECORDS = "oracle-turns"
ADOPT_MAX_SECONDS = 3600  # fly_exec.TURN_LIVE_SECONDS: an older turn is not live
# Oracle turns spread over every fly host that advertises the engine. Each
# Machine runs one turn at a time, so with every turn sent to the first host
# four planning jobs ran one after another while two Claude Machines stayed
# stopped (2026-10-28). A new conversation takes the first free Machine; a
# resumed one returns to the Machine that holds its provider session, which
# is recorded here; an extra Machine that failed a turn sits out new turns
# for HOST_COOLDOWN_SECONDS so a broken Machine costs one attempt. When the
# home host declares the oracle role, a new conversation spreads only over
# oracle-role hosts (else waits for home), never onto Build hosts.
SESSION_HOSTS = "oracle-session-hosts"
SESSION_HOST_KEEP_SECONDS = 7 * 86400
HOST_COOLDOWN = "oracle-host-cooldown"
HOST_COOLDOWN_SECONDS = 1800
# A Build held a resumed conversation's Machine and the planning reply waited
# behind it for the whole lease budget while other Machines with the engine
# stood free. A caller that can replay the conversation (session_replay) lets
# the session host go after SESSION_AFFINITY_SECONDS: a free eligible host is
# held for it and the turn raises SESSION_HOST_BUSY, which the planner treats
# like a lost session. With no eligible host free for the whole budget, a new
# or resumed turn raises CAPACITY_UNAVAILABLE before anything is staged.
SESSION_AFFINITY_SECONDS = 30.0
SESSION_HOST_BUSY = "oracle.session_host_busy"
CAPACITY_UNAVAILABLE = "oracle.capacity_unavailable"
PROCESS_ID = uuid.uuid4().hex
_ROOT_PLACEHOLDER = "@@turn-root@@"
_adopt_lock = threading.Lock()
_replay = threading.local()


class _Handoff:
    """A free host held between a busy session host and its fresh session.

    One hand-off per block: the fresh session's own resumes (a schema repair)
    wait for their host as before.
    """

    def __init__(self):
        self.owner = self.host = self.lease = None
        self.used = False

    def hold(self, owner, host, lease):
        self.release()
        self.owner, self.host, self.lease, self.used = owner, host, lease, True

    def take(self, owner):
        if self.lease is None or self.owner is not owner:
            return None
        taken = self.host, self.lease
        self.owner = self.host = self.lease = None
        return taken

    def release(self):
        if self.lease is not None:
            self.lease.release()
        self.owner = self.host = self.lease = None


@contextmanager
def session_replay(enabled=True):
    """Let a resumed turn on this thread leave a busy session host.

    The caller must answer SESSION_HOST_BUSY by opening a fresh session with
    its replay inside the same block; that turn takes the held host. A host
    left unclaimed is released when the block ends.
    """
    previous = getattr(_replay, "handoff", None)
    handoff = _Handoff() if enabled else None
    _replay.handoff = handoff
    try:
        yield handoff
    finally:
        _replay.handoff = previous
        if handoff is not None:
            handoff.release()


def _kernel_boot():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _owner_gone(record):
    """The recording process cannot still be polling: another boot, or a dead pid."""
    if record.get("process") == PROCESS_ID:
        return False
    if record.get("kernel_boot") != _kernel_boot():
        return True
    try:
        import os
        os.kill(int(record.get("pid")), 0)
    except ProcessLookupError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    return False


def turn_key(request, snapshot):
    """Identity of one exact turn request, independent of where it runs."""
    body = {key: request[key] for key in ("engine", "argv", "prompt", "files", "session_key")}
    body["snapshot"] = hashlib.sha256(snapshot).hexdigest()
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _binary(path):
    """True for a file a planning turn cannot read as text: a binary suffix or a NUL byte."""
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    with path.open("rb") as stream:
        return b"\0" in stream.read(8192)


def session_key(engine, thread_id):
    return hashlib.sha256((engine + ":" + thread_id).encode()).hexdigest()


class FlyOracleTransport:
    """The local transcript contract with a contained Fly process runner."""

    def __init__(self, delegate, host, *, state_root, fly=None, alternates=()):
        self._turn = threading.local()
        self.delegate, self.host = delegate, host
        self._alternates = tuple(alternates)
        self.fly = fly if fly is not None else FlyExecTransport(state_root=state_root)
        self.records = Path(state_root) / TURN_RECORDS if state_root else None
        self.state_root = Path(state_root) if state_root else None
        self.engine_id, self.model = delegate.engine_id, delegate.model
        self.independent_review_eligible = getattr(delegate, "independent_review_eligible", True)
        delegate._remote, delegate._runner = True, self._run

    @property
    def host(self):
        """This thread's turn host, else the first (home) host."""
        return getattr(self._turn, "host", None) or self._home

    @host.setter
    def host(self, value):
        self._home = value

    def run_turn(self, **kwargs):
        self._turn.thread_id = kwargs.get("thread_id")
        self._turn.root = self._turn.key = self._turn.host = None
        self._turn.provider_started = None
        self._refresh_hosts()
        try:
            return self._run_turn(**kwargs)
        finally:
            # Ending here, in this process, the turn needs no adoption later.
            self._drop_record(getattr(self._turn, "key", None))

    def _refresh_hosts(self):
        """Take this turn's hosts from hosts.json by name, so a repinned
        worker image needs no restart: the process built this transport at
        start, and its stale pin refused every turn with
        fly_exec.image_mismatch (2026-10-30)."""
        if self.state_root is None:
            return
        from ..runner.remote import HostConfigError, load_hosts
        try:
            current = {host.name: host for host in load_hosts(self.state_root) if host.kind == "fly"}
        except (HostConfigError, OSError):
            return
        self._home = current.get(self._home.name, self._home)
        self._alternates = tuple(current.get(host.name, host) for host in self._alternates)

    def _run_turn(self, **kwargs):
        try:
            with self.fly.deadline(self.host, kwargs.get("timeout_seconds", 900),
                                   "fly_exec.turn_timeout"):
                try:
                    turn = self.delegate.run_turn(**kwargs)
                except OracleError as error:
                    thread_id = error.detail.get("thread_id") if isinstance(error.detail, dict) else None
                    if thread_id:
                        self._finish_turn(thread_id)
                    raise
                self._finish_turn(turn.thread_id)
                return turn
        except RemoteError as error:
            code = "oracle.turn_timeout" if "timeout" in error.code else "oracle.transport_unavailable"
            evidence = {**error.failure.to_evidence(),
                        "provider_started": getattr(self._turn, "provider_started", None)}
            raise OracleError(code, evidence) from None
        except subprocess.TimeoutExpired:
            raise OracleError("oracle.turn_timeout") from None
        except OSError:
            raise OracleError("oracle.transport_unavailable", "turn inputs unavailable") from None

    def _finish_turn(self, thread_id):
        if thread_id and self.engine_id != "muse" and self._turn.root:
            key = session_key(self.engine_id, thread_id)
            self._call(self._turn.machine, _SAVE_SESSION, self._turn.root, key)
            self._remember_session(key)
        if self._turn.root:
            self._call(self._turn.machine, _REMOVE, self._turn.root)

    def _call(self, machine, program, *args, stdin=None):
        return self.fly._checked(self.host, machine, ["python3", "-c", program, *args],
                                 stdin=stdin, timeout=self.fly.remaining())

    def _snapshot(self, workdir):
        # Git lists the tracked working files, including uncommitted edits.
        result = subprocess.run(["git", "-C", str(workdir), "ls-files", "-z"],
                                capture_output=True, timeout=self.fly.remaining(), check=False)
        if result.returncode:
            raise OracleError("oracle.transport_unavailable", "repository snapshot unavailable")
        output, total = io.BytesIO(), 0
        # Compression time is not repository identity: a restarted core must
        # derive the same adoption key from the same snapshot bytes.
        with (gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
              tarfile.open(fileobj=compressed, mode="w") as archive):
            for name in result.stdout.decode().split("\0"):
                if not name:
                    continue
                path = Path(workdir) / name
                if path.is_symlink() or not path.is_file() or _binary(path):
                    continue
                self.fly.remaining()
                total += path.stat().st_size
                if total > SNAPSHOT_LIMIT:
                    raise OracleError("oracle.transport_unavailable", "repository snapshot too large")
                archive.add(path, arcname=name, recursive=False)
        return output.getvalue()

    def _run(self, argv, *, workdir, prompt, timeout_seconds, stream_path,
             on_launch=None, cancelled=None, output_filter=None, **unused):
        del unused  # No local environment or credential crosses the wire.
        snapshot = self._snapshot(workdir)
        files, remote_argv = self._remote_argv(argv, workdir)
        thread_id = getattr(self._turn, "thread_id", None)
        request = {"engine": self.engine_id, "argv": remote_argv, "prompt": prompt, "files": files,
                   "session_key": session_key(self.engine_id, thread_id) if thread_id else None}
        key = turn_key(request, snapshot)
        # An existing record may name a provider still running after a restart.
        self._turn.provider_started = (None if self.records is not None
            and (self.records / f"{key}.json").exists() else False)
        # The Machine admits one sandboxed identity at a time: a second turn
        # started there is lost on the worker, so each turn holds its host.
        lease = None
        if self.state_root is not None:
            self._turn.host, lease = self._claim_host(key, timeout_seconds)
        try:
            return self._run_leased(request, snapshot, key, stream_path=stream_path,
                                    on_launch=on_launch, cancelled=cancelled,
                                    output_filter=output_filter)
        except (OracleError, RemoteError) as error:
            self._note_failure(error)
            raise
        finally:
            if lease is not None:
                lease.release()

    def _claim_host(self, key, timeout_seconds):
        """The host for this turn, leased.

        A live earlier turn for this exact request keeps its Machine (the
        restarted core adopts it) and waits for that host alone. A resumed
        conversation waits for the Machine that holds its session; inside
        session_replay it gives that host up after SESSION_AFFINITY_SECONDS
        when another eligible host is free, holding that host for the fresh
        session (SESSION_HOST_BUSY). A new conversation takes a host held
        for it that way, else the first free eligible host in declared
        order, skipping an extra host with a live turn record or a recent
        failure, and otherwise waits for the home host as every turn did
        before, trying the others again while it waits. When the home host
        (as hosts.json declares it now) has the oracle role, only oracle-role
        hosts are eligible, so planning never queues behind a Build on a
        Build host. A new or resumed turn that finds no host within its
        budget raises CAPACITY_UNAVAILABLE before anything is staged.
        """
        clock = {"monotonic": getattr(self.fly, "_monotonic", time.monotonic),
                 "sleep": getattr(self.fly, "_sleep", time.sleep)}
        monotonic = clock["monotonic"]
        hosts = (self._home, *self._alternates)
        release_finished_runs(self.state_root, hosts)
        live = self._live_turns(hosts)
        budget = min(TURN_LEASE_WAIT_SECONDS, float(timeout_seconds or TURN_LEASE_WAIT_SECONDS))
        deadline = monotonic() + budget
        if key in live:
            host = self._named(hosts, live[key])
            lease = HostLease(self.state_root, host.name, **clock)
            while not lease.acquire(min(RUN_RELEASE_SECONDS, max(0.0, deadline - monotonic()))):
                if monotonic() >= deadline:
                    raise OracleError(
                        "oracle.transport_unavailable",
                        f"fly host {host.name} busy for {int(budget)}s: another Oracle turn "
                        "or run holds its Machine")
                release_finished_runs(self.state_root, (host,))
            return host, lease
        handoff = getattr(_replay, "handoff", None)
        pinned = self._session_host()
        if pinned is None:
            held = handoff.take(self) if handoff is not None else None
            if held is not None and held[0].name in {host.name for host in hosts}:
                return self._named(hosts, held[0].name), held[1]
            if held is not None:
                held[1].release()
            host = self._home
            lease = HostLease(self.state_root, host.name, **clock)
            while True:
                free = self._free_host(hosts, live, clock)
                if free is not None:
                    return free
                if lease.acquire(min(RUN_RELEASE_SECONDS, max(0.0, deadline - monotonic()))):
                    return host, lease
                if monotonic() >= deadline:
                    raise self._no_capacity(host, budget)
                release_finished_runs(self.state_root, hosts)
                live = self._live_turns(hosts)
        host = self._named(hosts, pinned)
        lease = HostLease(self.state_root, host.name, **clock)
        affinity = monotonic() + SESSION_AFFINITY_SECONDS
        movable = handoff is not None and not handoff.used
        while True:
            wait = max(0.0, deadline - monotonic())
            if movable and monotonic() < affinity:
                wait = min(wait, affinity - monotonic())
            if lease.acquire(min(RUN_RELEASE_SECONDS, wait)):
                return host, lease
            if movable and monotonic() >= affinity:
                free = self._free_host(hosts, self._live_turns(hosts), clock,
                                       exclude=host.name, strict=True)
                if free is not None:
                    handoff.hold(self, *free)
                    raise OracleError(SESSION_HOST_BUSY,
                        f"fly host {host.name}, which holds this conversation's session, stayed "
                        f"busy for {int(SESSION_AFFINITY_SECONDS)}s; {free[0].name} is held "
                        "for a fresh session")
            if monotonic() >= deadline:
                raise self._no_capacity(host, budget)
            release_finished_runs(self.state_root, (host,))

    def _named(self, hosts, name):
        return next((item for item in hosts if item.name == name), self._home)

    def _eligible(self, hosts):
        """Hosts a new session may use: the engine's, and oracle-role ones under an oracle-role home."""
        if "oracle" in (getattr(self._home, "roles", None) or ()):
            hosts = tuple(host for host in hosts if "oracle" in (getattr(host, "roles", None) or ()))
        return tuple(host for host in hosts
                     if getattr(host, "engines", None) is None or self.engine_id in host.engines)

    def _free_host(self, hosts, live, clock, *, exclude=None, strict=False):
        """The first eligible host whose lease is free now, leased; else None.

        An extra host with a live turn record or a recent failure sits out;
        ``strict`` holds the home host to the same rule.
        """
        avoid = set(live.values()) | self._cooling()
        for host in self._eligible(hosts):
            if host.name == exclude or ((strict or host is not self._home) and host.name in avoid):
                continue
            lease = HostLease(self.state_root, host.name, **clock)
            if lease.acquire(0.0):
                return host, lease
        return None

    @staticmethod
    def _no_capacity(host, budget):
        return OracleError(CAPACITY_UNAVAILABLE,
            f"fly host {host.name} busy for {int(budget)}s: another Oracle turn or run holds "
            "its Machine and no other eligible host was free; nothing was staged")

    def _live_turns(self, hosts):
        """Turn key -> host for every recorded turn that may still run on one of ``hosts``."""
        if self.records is None or not self.records.is_dir():
            return {}
        names, now, live = {host.name for host in hosts}, time.time(), {}
        for path in self.records.glob("*.json"):
            try:
                record = json.loads(path.read_text())
                if (record.get("host") in names
                        and now - float(record.get("launched_at") or 0) <= ADOPT_MAX_SECONDS):
                    live[path.stem] = record["host"]
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        return live

    def _session_host(self):
        """The host name a resumed conversation must return to; None for a new one."""
        thread_id = getattr(self._turn, "thread_id", None)
        if not thread_id:
            return None
        path = self.state_root / SESSION_HOSTS / f"{session_key(self.engine_id, thread_id)}.json"
        try:
            name = json.loads(path.read_text()).get("host")
        except (OSError, ValueError, AttributeError):
            name = None
        # Sessions from before the spread live on the home host.
        return name if isinstance(name, str) and name else self._home.name

    def _remember_session(self, key):
        if self.state_root is None:
            return
        directory = self.state_root / SESSION_HOSTS
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / f".{key}.{uuid.uuid4().hex}"
        temporary.write_text(json.dumps({"host": self.host.name, "at": time.time()}))
        temporary.replace(directory / f"{key}.json")
        cutoff = time.time() - SESSION_HOST_KEEP_SECONDS
        for path in directory.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    def _note_failure(self, error):
        """An extra host that failed a turn sits out new turns for a while."""
        code = str(getattr(error, "code", ""))
        if (self.state_root is None or self.host is self._home
                or "timeout" in code or code == "oracle.cancelled"):
            return
        directory = self.state_root / HOST_COOLDOWN
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{self.host.name}.json").write_text(
            json.dumps({"until": time.time() + HOST_COOLDOWN_SECONDS, "code": code}))

    def _cooling(self):
        directory = self.state_root / HOST_COOLDOWN
        cooling, now = set(), time.time()
        for path in directory.glob("*.json") if directory.is_dir() else ():
            try:
                if float(json.loads(path.read_text()).get("until") or 0) > now:
                    cooling.add(path.stem)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        return cooling

    def _remote_argv(self, argv, workdir):
        files, remote_argv = {}, list(argv)
        remote_argv[0] = "/usr/local/bin/" + self.engine_id
        for index, value in enumerate(argv[1:], 1):
            if value in (str(workdir), str(Path(workdir).resolve())):
                remote_argv[index] = "/tmp/repository"
            elif index > 1 and argv[index - 1] in ("--prompt-file", "--output-schema", "--image"):
                data = Path(value).read_bytes()
                name = str(len(files)) + Path(value).suffix
                files[name] = base64.b64encode(data).decode()
                remote_argv[index] = _ROOT_PLACEHOLDER + "/runtime/inputs/" + name
        return files, remote_argv

    def _run_leased(self, request, snapshot, key, *, stream_path,
                    on_launch=None, cancelled=None, output_filter=None):
        # Snapshots arrive directly; no GitHub credential or provisioning is
        # needed for an Oracle turn on an already registered worker.
        self.fly.placement_guard(self.host, repository_required=False)
        machine = self.fly.ensure_started(self.host, create=False, repository_required=False)
        request = {**request, "seconds": self.fly.remaining(900),
                   "repository_path": self.host.repository_path}
        self._turn.key = key
        root = self._adopt(key, machine)
        if root is None:
            root = ORACLE_TURN_PREFIX + uuid.uuid4().hex
            request["argv"] = [value.replace(_ROOT_PLACEHOLDER, root) for value in request["argv"]]
            payload = json.dumps(request).encode()
            if len(payload) > TURN_INPUT_LIMIT:
                raise OracleError("oracle.transport_unavailable", "turn inputs too large")
            self._turn.root, self._turn.machine = root, machine
            self._call(machine, _CREATE, root)
            self.fly.push_bytes(self.host, machine, snapshot, path=root + "/snapshot.tar.gz",
                                timeout=self.fly.remaining(600))
            self.fly.push_bytes(self.host, machine, payload, path=root + "/request.bytes",
                                timeout=self.fly.remaining(600))
            # Mark before dispatch: a lost launch response is uncertain work.
            self._turn.provider_started = None
            self._call(machine, _LAUNCH, root, stdin=json.dumps({
                "sha256": hashlib.sha256(payload).hexdigest(), "seconds": self.fly.remaining(900)}))
            self._record(key, machine, root)
        self._turn.provider_started = True
        self._turn.root, self._turn.machine = root, machine
        if on_launch is not None:
            on_launch()
        offset = 0
        while True:
            if cancelled is not None and cancelled():
                self._call(machine, _CANCEL, root)
                raise OracleError("oracle.cancelled")
            try:
                result = json.loads(self._call(machine, _POLL, root, str(offset))["stdout"])
            except ValueError:
                raise OracleError("oracle.transport_unavailable", "unreadable worker status") from None
            if isinstance(result, dict) and result.get("missing"):
                raise OracleError("oracle.transport_unavailable", "turn directory vanished on the worker")
            if (not isinstance(result, dict) or not isinstance(result.get("stdout"), str)
                    or not isinstance(result.get("transcript"), str)
                    or (result.get("status") is not None and not isinstance(result["status"], dict))):
                raise OracleError("oracle.transport_unavailable", "invalid worker status")
            chunk = result.get("stdout", "")
            offset += len(chunk)
            if stream_path is not None and chunk:
                stream_path.parent.mkdir(parents=True, exist_ok=True)
                with stream_path.open("a", encoding="utf-8") as stream:
                    stream.write(output_filter(chunk) if output_filter else chunk)
            status = result.get("status")
            if status is not None:
                if status.get("error") == "timeout":
                    raise OracleError("oracle.turn_timeout", status["error"])
                if status.get("error"):
                    # An older worker records the error alone; its detail stays the bare error.
                    raise OracleError("oracle.transport_unavailable",
                        f"{status['error']}: {status.get('exception', '')}: {status.get('detail', '')}".rstrip(": "))
                return result["transcript"], status["exit_code"], result.get("stderr", "")
            self.fly._sleep(min(0.25, self.fly.remaining()))


    def _record(self, key, machine, root):
        if self.records is None:
            return
        import os
        self.records.mkdir(parents=True, exist_ok=True)
        temporary = self.records / f".{key}.{uuid.uuid4().hex}"
        temporary.write_text(json.dumps({
            "host": self.host.name, "machine": machine, "root": root, "launched_at": time.time(),
            "process": PROCESS_ID, "kernel_boot": _kernel_boot(), "pid": os.getpid()}))
        temporary.replace(self.records / f"{key}.json")

    def _drop_record(self, key):
        if self.records is not None and key:
            (self.records / f"{key}.json").unlink(missing_ok=True)

    def _adopt(self, key, machine):
        """The root of a live earlier turn for this exact request, claimed for this process."""
        if self.records is None:
            return None
        path = self.records / f"{key}.json"
        with _adopt_lock:
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                return None
            if (not isinstance(record, dict) or record.get("host") != self.host.name
                    or record.get("machine") != machine
                    or not str(record.get("root") or "").startswith(ORACLE_TURN_PREFIX)
                    or time.time() - float(record.get("launched_at") or 0) > ADOPT_MAX_SECONDS):
                path.unlink(missing_ok=True)
                return None
            if not _owner_gone(record):
                return None
            try:
                probe = json.loads(self._call(machine, _POLL, record["root"], "0")["stdout"])
            except (RemoteError, ValueError):
                return None
            if not isinstance(probe, dict) or probe.get("missing"):
                path.unlink(missing_ok=True)
                return None
            self._record(key, machine, record["root"])  # claim: this process now polls it
            return record["root"]


_CREATE = "import os,sys; os.umask(0o077); os.mkdir(sys.argv[1])"

# The owned waiter bounds the entire worker handler, including containment
# probes and provider execution. It kills/reaps its child on timeout/cancel.
_WAITER = r'''
import json,os,signal,subprocess,sys,time
root,seconds=sys.argv[1],float(sys.argv[2])
handler="from agentos.oracle.remote_turn import worker_turn; import sys; worker_turn(sys.argv[1])"
child=subprocess.Popen(['python3','-c',handler,root],stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
end=time.monotonic()+seconds
try:
    while child.poll() is None:
        if time.monotonic()>=end or os.path.isfile(root+'/cancel'):
            raise TimeoutError
        time.sleep(min(0.1,max(0,end-time.monotonic())))
    if not os.path.isfile(root+'/status.json'):
        json.dump({'error':'worker unavailable'},open(root+'/status.json','w'))
except TimeoutError:
    child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid,signal.SIGKILL); child.wait()
    json.dump({'error':'timeout'},open(root+'/status.json','w'))
'''
_LAUNCH = (
    "import hashlib,json,os,subprocess,sys\n"
    "root=sys.argv[1]; control=json.load(sys.stdin)\n"
    "data=open(root+'/request.bytes','rb').read(" + str(TURN_INPUT_LIMIT + 1) + ")\n"
    "if hashlib.sha256(data).hexdigest()!=control['sha256']: sys.exit(65)\n"
    "request=json.loads(data); request['seconds']=control['seconds']\n"
    "json.dump(request,open(root+'/request.json','w'))\n"
    "subprocess.Popen(['python3','-c'," + repr(_WAITER) + ",root,str(request['seconds'])],"
    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)\n"
)
_CANCEL = "import sys; open(sys.argv[1]+'/cancel','w').close()"
_REMOVE = "import shutil,sys; shutil.rmtree(sys.argv[1])"
_SAVE_SESSION = "from agentos.oracle.remote_turn import _save_session; import sys; _save_session(sys.argv[1],sys.argv[2])"


def _save_session(root, key):
    """Keep only provider session state in the worker's ephemeral runtime."""
    import os
    import shutil
    os.umask(0o077)
    home = Path(root) / "runtime" / "home"
    if home.is_symlink() or len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
        raise ValueError("invalid provider session")
    Path(SESSION_ROOT).mkdir(mode=0o700, exist_ok=True)
    shutil.copytree(home, Path(SESSION_ROOT) / key, symlinks=True, dirs_exist_ok=True)

_POLL = r'''
import json,os,sys
root,offset=sys.argv[1],int(sys.argv[2])
read=lambda name: open(root+'/'+name).read() if os.path.isfile(root+'/'+name) else ''
stdout=read('stdout'); status=read('status.json')
print(json.dumps({'stdout':stdout[offset:],'transcript':stdout,'stderr':read('stderr'),
    'status':json.loads(status) if status else None,'missing':not os.path.isdir(root)}))
'''


def worker_turn(root):
    """Worker-only handler; containment refusal precedes provider launch."""
    from ..runner.linux_sandbox import run_oracle_readonly
    import signal
    def interrupted(*unused):
        raise TimeoutError
    signal.signal(signal.SIGTERM, interrupted)
    root = Path(root)
    request = json.loads((root / "request.json").read_text())
    repository = root / "repository"
    repository.mkdir()
    with tarfile.open(root / "snapshot.tar.gz") as archive:
        archive.extractall(repository, filter="data")
    runtime = root / "runtime"
    inputs = runtime / "inputs"
    inputs.mkdir(parents=True)
    for name, data in request["files"].items():
        if Path(name).name != name:
            raise ValueError("invalid input path")
        (inputs / name).write_bytes(base64.b64decode(data))
    try:
        def streamed(text):
            temporary = root / ".stdout.tmp"
            temporary.write_text(text)
            temporary.replace(root / "stdout")
        stdout, code, stderr = run_oracle_readonly(
            request, repository=repository, runtime=runtime, on_output=streamed,
            session_root=SESSION_ROOT)
        (root / "stdout").write_text(stdout)
        (root / "stderr").write_text(stderr)
        status = {"exit_code": code}
    except (TimeoutError, subprocess.TimeoutExpired):
        status = {"error": "timeout"}
    except Exception as exc:
        # The core records only this status; name the real failure without
        # carrying worker paths into the event.
        detail = str(exc)
        for path, label in sorted(((str(SESSION_ROOT), "<session>"), (str(root), "<turn>")),
                                  key=lambda pair: -len(pair[0])):
            detail = detail.replace(path, label)
        status = {"error": "containment or worker unavailable",
                  "exception": type(exc).__name__, "detail": detail[:300]}
    temporary = root / ".status.tmp"
    temporary.write_text(json.dumps(status))
    temporary.replace(root / "status.json")
