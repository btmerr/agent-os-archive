"""Portable, ordered process ownership for the Agent OS core."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import urlopen
import uuid

from . import code_swap, external_postgres, paths

NAMES = ('postgres', 'serve', 'worker', 'deploy', 'watchdog')
# The tailnet child is optional: a hosted Machine joins the tailnet itself,
# a Mac core keeps its host-level Tailscale.
OPTIONAL = ('tailscale',)
READINESS = ('pg_isready', 'http', 'worker-heartbeat', 'ack', 'ack', 'ack')
DIRECTORIES = {'postgres': 'postgres', 'bodies': 'bodies',
               'deploy_checkout': 'deploy-checkout', 'runs': 'runs',
               'worktrees': 'worktrees', 'control': 'core', 'tailscale': 'tailscale'}
FILES = {'repositories': 'repositories.json', 'postgres_config': 'postgres.json'}
# A restored postgres.json selects cluster/data and blobs/ below the root.
NESTED = ('postgres', 'bodies')
SERVE_PORT, HEALTH_PORT = 4747, 4748
SERVE_READINESS_TIMEOUT_SECONDS = 120.0
SOLE_WRITER_FILE = 'i-am-the-only-writer'
WAIT_SECONDS = 30
#: Consecutive failures of one child before the supervisor stops retrying it
#: (1+2+4+8+16 s, then 30 s per try: about three minutes of backoff).
MAX_CONSECUTIVE_FAILURES = 10
#: A child that stays up this long has recovered: its backoff and failure
#: count start again from the beginning.
STABLE_SECONDS = 300.0
#: The core cannot serve without these. When one fails for good the
#: supervisor exits non-zero, so the platform restarts the whole process tree
#: (fly.core.toml restart policy "always"). Any other child is only held.
ESSENTIAL = ('postgres', 'serve', 'worker')
SHARED_BUFFERS = re.compile(r'[1-9][0-9]{0,4}(MB|GB)')


def resolve_state_root(value=None):
    selected = value or os.environ.get('AGENTOS_STATE_ROOT') or paths.state_root()
    # Keep the final component unresolved so ensure_state_root rejects symlinks.
    return Path(os.path.abspath(Path(selected).expanduser()))


@dataclass(frozen=True)
class Child:
    name: str
    argv: tuple[str, ...]
    readiness: str
    timeout: float = 120.0


def tailscale_enabled(value=None):
    if value is None:
        return os.environ.get('AGENTOS_CORE_TAILSCALE') == '1'
    return bool(value)


def _restored_layout(config):
    """Durable locations an existing postgres.json selects (a restore writes both)."""
    try:
        data = json.loads(config.read_text())
    except (OSError, ValueError):
        return {}
    return {key: data[name] for key, name in (('postgres', 'data_dir'), ('bodies', 'blobs_dir'))
            if isinstance(data.get(name), str)}


def require_postgres_port(port):
    if type(port) is not int or not 1 <= port <= 65535 or port in (SERVE_PORT, HEALTH_PORT):
        raise ValueError('invalid PostgreSQL port')
    return port


def make_plan(root, *, postgres_port=5432, tailscale=None):
    require_postgres_port(postgres_port)
    root = resolve_state_root(root)
    durable = {key: str(root / name) for key, name in (DIRECTORIES | FILES).items()}
    durable.update(_restored_layout(root / FILES['postgres_config']))
    names = NAMES + (OPTIONAL if tailscale_enabled(tailscale) else ())
    # -P keeps the working directory off sys.path: children run inside the
    # deploy checkout, and without it `import agentos` resolved to the
    # checkout's copy, which can lag the image (2026-10-12 stamp outage).
    prefix = (sys.executable, '-B', '-P', '-m', 'agentos.core_supervisor',
              '--state-root', str(root), '--postgres-port', str(postgres_port), '--child')
    children = [Child(name, (*prefix, name), probe,
                      300.0 if name in OPTIONAL else
                      SERVE_READINESS_TIMEOUT_SECONDS if name == 'serve' else 120.0)
                for name, probe in zip(names, READINESS)]
    return {'state_root': str(root), 'postgres_port': postgres_port,
            'paths': durable, 'children': [asdict(child) for child in children],
            **external_postgres.plan_fields(root / FILES['postgres_config'])}


def validate_plan(plan):
    root = paths.ensure_state_root(Path(plan['state_root']))
    require_postgres_port(plan.get('postgres_port'))
    if [row['name'] for row in plan['children']] not in (list(NAMES), list(NAMES + OPTIONAL)):
        raise ValueError('invalid child ordering')
    for row in plan['children']:
        if not row['argv'] or row['timeout'] <= 0 or row['readiness'] not in set(READINESS):
            raise ValueError('invalid child definition')
    for key, value in plan['paths'].items():
        target = Path(value)
        inside = (target != root and target.is_relative_to(root)) if key in NESTED else target.parent == root
        if target.is_symlink() or not inside:
            raise ValueError(f'durable path outside state root: {key}')
        if key in DIRECTORIES:
            paths.ensure_state_root(target)
        elif target.exists() and not target.is_file():
            raise ValueError(f'durable file is not a regular file: {key}')
    config = Path(plan['paths']['postgres_config'])
    if config.exists():
        data = json.loads(config.read_text())
        if (data.get('blobs_dir') != plan['paths']['bodies']
                or data.get('data_dir', plan['paths']['postgres']) != plan['paths']['postgres']):
            raise ValueError('postgres.json must select the plan bodies and cluster directories')
        for key in ('dsn_file', 'backup_dsn_file'):
            if key in data and not Path(data[key]).resolve().is_relative_to(root.resolve()):
                raise ValueError(f'postgres.json {key} must be inside state root')
    # External mode: the DSN and password files must select the same remote database.
    external_postgres.validate_plan(plan)


def postgres_socket(plan):
    """A restored cluster (cluster/data) keeps its socket where its DSN files point."""
    data, root = Path(plan['paths']['postgres']), Path(plan['state_root'])
    return data.parent if data.name == 'data' and data.parent != root else data


def child_environment(plan, name=None):
    env = {**os.environ, 'AGENTOS_STATE_ROOT': plan['state_root'],
           'AGENTOS_BRAIN_REPO': plan['paths']['deploy_checkout'],
           'PYTHONDONTWRITEBYTECODE': '1'}
    # Ambient configuration must never silently select a different database.
    env.pop('AGENTOS_POSTGRES_CONFIG', None)
    if Path(plan['paths']['postgres_config']).exists():
        env['AGENTOS_POSTGRES_CONFIG'] = plan['paths']['postgres_config']
    if name != 'tailscale':
        # The tailnet key is a Machine secret for the tailnet child alone.
        env.pop('TS_AUTHKEY', None)
    # The Fly token lives only in the state-root file seed_fly_api_token writes.
    env.pop(FLY_TOKEN_ENV, None)
    env[external_postgres.MODE_ENV] = external_postgres.mode_name(plan)
    return env


def boot_decision(root, *, checkpoint=None, sole_writer=False, require_checkpoint=False):
    """Decide, without side effects, how this core obtains its database.

    A checkpoint beside an explicit sole-writer declaration rebuilds an
    empty state root. An empty root with no checkpoint only initializes a
    fresh cluster when the deployment allows it; a hosted core refuses, so a
    lost volume can never come back as an empty database that looks healthy.
    """
    root = resolve_state_root(root)
    if (root / FILES['postgres_config']).exists():
        return 'configured'
    if (root / 'postgres.inactive.json').exists():
        return 'refuse:restored state root was never activated; run agentos recover activate'
    if checkpoint is not None and Path(checkpoint).is_dir():
        if not sole_writer:
            return f'refuse:checkpoint present without the {SOLE_WRITER_FILE} declaration'
        if root.exists() and any(root.iterdir()):
            return 'refuse:checkpoint present but the state root is not empty'
        return 'restore'
    if (root / DIRECTORIES['postgres'] / 'PG_VERSION').exists():
        return 'existing'
    if require_checkpoint:
        return 'refuse:empty state root and no checkpoint; an empty core must not look healthy'
    return 'initdb'


def await_boot(root, *, checkpoint, declared, require_checkpoint, sleep=time.sleep):
    """A hosted core waits, unhealthy, for its checkpoint instead of crash-looping.

    The operator uploads the checkpoint and the declaration file while the
    Machine runs; nothing starts until the decision stops being a refusal.
    """
    while True:
        decision = boot_decision(root, checkpoint=checkpoint, sole_writer=declared(),
                                 require_checkpoint=require_checkpoint)
        if not (require_checkpoint and decision.startswith('refuse:')):
            return decision
        print(json.dumps({'boot': decision, 'waiting_seconds': WAIT_SECONDS}), file=sys.stderr, flush=True)
        sleep(WAIT_SECONDS)


def restore_into(root, checkpoint):
    """Rebuild the state root from a sealed checkpoint; verification failures propagate."""
    from .storage.recovery_restore import activate, restore
    restore(checkpoint, root)
    return activate(root, i_am_the_only_writer=True)


FLY_TOKEN_ENV = 'AGENTOS_FLY_API_TOKEN'


def seed_fly_api_token(root):
    """Write ``fly-api-token`` from the staged Machine secret.

    The secret is the authority on the core, so a changed value replaces the
    file (rotation). The write is atomic and owner-only; children never see
    the variable (child_environment drops it).
    """
    token = os.environ.get(FLY_TOKEN_ENV, '').strip()
    target = Path(root) / 'fly-api-token'
    if not token or target.is_symlink():
        return False
    if target.exists() and target.read_text().strip() == token:
        return False
    staging = target.with_name('.fly-api-token.tmp')
    staging.unlink(missing_ok=True)
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(token + '\n')
    os.replace(staging, target)
    return True


def seed_agent_token(root):
    """Write the agent token from the environment once; an existing file wins."""
    token = os.environ.get('AGENTOS_AGENT_TOKEN', '').strip()
    target = Path(root) / 'agent-token'
    if not token or target.exists() or target.is_symlink():
        return False
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(token + '\n')
    return True


def readiness_status(opener=urlopen, timeout=5):
    """The HTTP status serve gives /api/v1/readiness over loopback; 0 when unreachable."""
    try:
        with opener(f'http://127.0.0.1:{SERVE_PORT}/api/v1/readiness', timeout=timeout) as response:
            return response.status
    except HTTPError as exc:
        return exc.code
    except (OSError, ValueError):
        return 0


# The relay probes serve every PROBE_INTERVAL seconds, waiting at most
# PROBE_TIMEOUT, and reports ready while a 200 is at most READY_MAX_AGE old
# (three Machine check intervals of 15 s).
PROBE_INTERVAL, PROBE_TIMEOUT, READY_MAX_AGE = 5.0, 2.0, 45.0


class ReadinessRelay(threading.Thread):
    """Answer the Machine health check from the private network with serve's loopback readiness.

    Ready means: serve answered 200 on /api/v1/readiness within the last
    ``max_age`` seconds. A background probe asks serve every ``interval``
    seconds with a short timeout and records the answer; the check handler
    never waits on serve, so a stalled upstream cannot outlast Fly's own 5 s
    timeout. A stopped or persistently not-ready serve fails the check within
    ``max_age`` seconds. A momentary 503 does not: serve's readiness route
    fails its own 100 ms latency budget for a few seconds each minute on the
    core (PostgreSQL checkpoints), which flapped the check once a minute
    (2026-10-12) while every dependency stayed ready.
    """

    def __init__(self, bind, port=HEALTH_PORT, status=None, *, clock=time.monotonic,
                 interval=PROBE_INTERVAL, max_age=READY_MAX_AGE):
        super().__init__(name='readiness-relay', daemon=True)
        self.status = status or (lambda: readiness_status(timeout=PROBE_TIMEOUT))
        self.clock, self.interval, self.max_age = clock, interval, max_age
        self.stopped, self.primed = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.upstream, self.observed_at, self.ready_at = 0, None, None
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                ready, body = relay.answer()
                body = json.dumps(body).encode()
                self.send_response(200 if ready else 503)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ':' in bind else socket.AF_INET
            daemon_threads = True

            def server_bind(self):
                # '::' then also accepts IPv4: Fly's Machine check connects
                # over the Machine's IPv4 address, not its 6PN address.
                if self.address_family == socket.AF_INET6:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                super().server_bind()

        self.server = Server((bind, port), Handler)

    def probe(self):
        """One upstream probe; records the status and the time of the last 200."""
        upstream, now = self.status(), self.clock()
        with self.lock:
            self.upstream, self.observed_at = upstream, now
            if upstream == 200:
                self.ready_at = now
        return upstream

    def answer(self):
        """(ready, body) from the recorded probes alone; never touches serve."""
        now = self.clock()
        with self.lock:
            upstream, observed_at, ready_at = self.upstream, self.observed_at, self.ready_at
        ready_age = None if ready_at is None else round(now - ready_at, 3)
        ready = ready_age is not None and ready_age <= self.max_age
        return ready, {'ready': ready, 'upstream_status': upstream,
                       'observed_age_seconds': None if observed_at is None else round(now - observed_at, 3),
                       'ready_age_seconds': ready_age, 'max_age_seconds': self.max_age}

    def probe_loop(self):
        while not self.stopped.wait(self.interval):
            self.probe()

    def run(self):
        self.probe()
        self.primed.set()
        threading.Thread(target=self.probe_loop, name='readiness-probe', daemon=True).start()
        self.server.serve_forever()

    def close(self):
        self.stopped.set()
        self.server.shutdown()
        self.server.server_close()


def start_relay():
    """On a Fly Machine listen on every address; the relay answers only ready/not ready."""
    bind = os.environ.get('AGENTOS_CORE_HEALTH_BIND') or ('::' if os.environ.get('FLY_PRIVATE_IP') else '')
    if not bind:
        return None
    relay = ReadinessRelay(bind)
    relay.start()
    return relay


def write_json(path, payload):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload))
    temporary.replace(path)


def record_event(event, **fields):
    """One JSON line in the supervisor's log (Fly keeps the Machine's stdout)."""
    print(json.dumps({'event': event, **fields}, sort_keys=True), flush=True)


def pid_alive(pid):
    """A request sender's liveness; a PID another user owns counts as alive."""
    try:
        return type(pid) is int and pid > 0 and ManagedProcess(pid).poll() is None
    except PermissionError:
        return True


def application_ready(child, process, plan):
    try:
        if child.readiness == 'pg_isready':
            return subprocess.run(
                external_postgres.readiness_argv(plan),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=2, check=False).returncode == 0
        if child.readiness == 'http':
            # The listener must answer before worker startup; full admission
            # readiness deliberately depends on the worker's later canaries,
            # so any HTTP answer from the readiness route counts (503 while
            # canaries run). '/' is not used: a restored owner identity makes
            # it 403 for a loopback caller, which restarted serve forever.
            try:
                with urlopen(f'http://127.0.0.1:{SERVE_PORT}/api/v1/readiness', timeout=2):
                    return True
            except HTTPError:
                return True
        if child.readiness == 'worker-heartbeat':
            from .worker import read_heartbeat
            beat = read_heartbeat(Path(plan['state_root']))
            return bool(beat and beat.get('pid') == process.pid)
        ack = Path(plan['paths']['control']) / f'{child.name}-ready.json'
        return json.loads(ack.read_text()).get('pid') == process.pid
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


class Supervisor:
    def __init__(self, plan, *, popen=subprocess.Popen, probe=application_ready,
                 clock=time.monotonic, sleep=None, stop_event=None,
                 terminate=None, backoff=1.0, backoff_cap=30.0, record=record_event,
                 alive=pid_alive, max_failures=MAX_CONSECUTIVE_FAILURES,
                 stable_seconds=STABLE_SECONDS, log_monitor=None, listen=None, release=None,
                 drain=None, health=None):
        self.plan = plan
        # agentos.log_signals.LogMonitor: copies each child's output to this
        # process's stdout and classifies it. None leaves output inherited.
        self.log_monitor = log_monitor
        self.children = [Child(**row) for row in plan['children']]
        self.popen, self.probe, self.clock = popen, probe, clock
        self.stop = stop_event if stop_event is not None else threading.Event()
        self.sleep = sleep if sleep is not None else self.stop.wait
        self.terminate = terminate if terminate is not None else stop_process
        self.backoff, self.backoff_cap = backoff, backoff_cap
        self.record, self.alive = record, alive
        self.max_failures, self.stable_seconds = max_failures, stable_seconds
        self.running = {}
        self.delays = {}
        self.held = set()
        # The pid that sent the 'stop' holding serve and worker.
        self.hold_owner = None
        self.failures, self.started = {}, {}
        self.exit_code = 0
        # Code swaps (agentos/code_swap.py): ``listen`` binds serve's port once
        # for every serve child; ``release`` is the code the application
        # children run, None for the image's own.
        self.listen, self.listener, self.release = listen, None, release
        self.drain = drain if drain is not None else code_swap.drain_process
        self.health = health if health is not None else readiness_status

    def child(self, name):
        return next((child for child in self.children if child.name == name), None)

    def handle_sigterm(self, _signum, _frame):
        self.stop.set()

    def _spawn(self, child, predecessor=None):
        if self.stop.is_set():
            return
        options = {} if self.log_monitor is None else {'stdout': subprocess.PIPE, 'stderr': subprocess.STDOUT}
        env = child_environment(self.plan, child.name)
        if child.name in code_swap.APPLICATION:
            env.update(code_swap.release_env(self.release))
        if child.name == 'serve' and self.listener is not None:
            env.update(code_swap.listener_env(self.listener, self.plan['paths']['control'], predecessor))
            options['pass_fds'] = (self.listener.fileno(),)
        process = self.popen(child.argv, env=env, cwd=self.plan['paths']['deploy_checkout'],
                             stdin=subprocess.DEVNULL, start_new_session=True, **options)
        if self.log_monitor is not None:
            self.log_monitor.attach(child.name, process)
        self.running[child.name] = process
        self.started[child.name] = self.clock()

    def _wait_ready(self, child):
        deadline = self.clock() + child.timeout
        while not self.stop.is_set():
            process = self.running[child.name]
            if process.poll() is not None:
                return False
            if self.probe(child, process, self.plan):
                return not self.stop.is_set()
            if self.clock() >= deadline:
                return False
            self._refuse_request(f'{child.name} is starting')
            self.sleep(min(0.1, max(0, deadline - self.clock())))
        return False

    def _stop_child(self, name):
        process = self.running.pop(name, None)
        if process is not None:
            self.terminate(process)

    def _restart(self, child):
        while not self.stop.is_set():
            self._stop_child(child.name)
            self.failures[child.name] = self.failures.get(child.name, 0) + 1
            if self.log_monitor is not None:
                self.log_monitor.note_failure(child.name, self.failures[child.name])
            if self.failures[child.name] >= self.max_failures:
                return self._give_up(child)
            delay = self.delays.get(child.name, self.backoff)
            self.delays[child.name] = min(delay * 2, self.backoff_cap)
            deadline = self.clock() + delay
            while not self.stop.is_set() and self.clock() < deadline:
                self._refuse_request(f'{child.name} is restarting')
                self.sleep(min(0.1, deadline - self.clock()))
            if self.stop.is_set():
                return False
            self._spawn(child)
            if self._wait_ready(child):
                return True
        return False

    def _give_up(self, child):
        """Stop retrying a child that keeps failing, and say so in the log."""
        essential = child.name in ESSENTIAL
        self.record('supervisor.child_failed', child=child.name,
                    failures=self.failures[child.name], action='exit' if essential else 'hold')
        if essential:
            self.exit_code = 1
            self.stop.set()
        return False

    def _note_stable(self, name):
        if name in self.failures and self.clock() - self.started.get(name, 0) >= self.stable_seconds:
            self.failures.pop(name)
            self.delays.pop(name, None)

    def _refuse_request(self, reason):
        """Answer a lifecycle request that arrives while a start holds the loop.

        The loop services requests only between starts; a sender waiting on a
        long readiness wait or restart backoff gets a recorded refusal now.
        """
        request = Path(self.plan['paths']['control']) / 'request.json'
        try:
            message = json.loads(request.read_text())
        except (OSError, ValueError):
            return
        request.unlink(missing_ok=True)
        self.record('supervisor.request_refused', action=message.get('action'), reason=reason)
        write_json(request.with_name('response.json'),
                   {'id': message.get('id'), 'pid': None, 'error': f'supervisor busy: {reason}'})

    def _release_orphaned_hold(self):
        """Restart serve and worker when the deploy that stopped them died before 'start'."""
        if not self.held or self.alive(self.hold_owner):
            return
        self.record('supervisor.hold_released', children=sorted(self.held), owner=self.hold_owner)
        held, self.held, self.hold_owner = self.held, set(), None
        for child in self.children:
            if child.name in held and not self.stop.is_set():
                self._stop_child(child.name)
                self._spawn(child)
                if not self._wait_ready(child):
                    self._restart(child)

    def start_all(self):
        for child in self.children:
            if self.stop.is_set():
                return
            self._spawn(child)
            if not self._wait_ready(child):
                # A held auxiliary child does not stop the later ones.
                self._restart(child)

    def _control(self):
        """Keep deploy replacement inside the same process ownership tree."""
        request = Path(self.plan['paths']['control']) / 'request.json'
        if self.stop.is_set() or not request.exists():
            return
        try:
            message = json.loads(request.read_text())
        except (OSError, ValueError) as exc:
            # A request written by another user (root over SSH) is unreadable.
            # Raising here ended the supervisor on every boot (2026-11-28).
            self.record('supervisor.control_request_unreadable', error=str(exc)[:200])
            request.unlink(missing_ok=True)
            return
        request.unlink()
        action = message['action']
        error, extra = None, {}
        if action == 'stop':
            self.held.update(('serve', 'worker'))
            self.hold_owner = message.get('pid')
            for name in ('worker', 'serve'):
                self._stop_child(name)
        elif action == 'start':
            for child in self.children[1:3]:
                if self.stop.is_set():
                    return
                self._stop_child(child.name)
                self._spawn(child)
                if not self._wait_ready(child):
                    error = f'{child.name} readiness timed out'
                    break
            if error is None:
                self.held.difference_update(('serve', 'worker'))
                self.hold_owner = None
        elif action == 'swap':
            extra = code_swap.perform(self, message)
            error = extra.pop('error', None)
        elif action == 'probe':
            # Reached only between starts: every child runs, so a switch can
            # run. A start or restart answers "supervisor busy" instead.
            pass
        else:
            raise ValueError('invalid deploy lifecycle request')
        if not self.stop.is_set():
            process = self.running.get('serve')
            write_json(request.with_name('response.json'),
                       {'id': message['id'], 'pid': process.pid if process else None,
                        'error': error, **extra})

    def _bind_listener(self):
        if self.listen is not None:
            self.listener = self.listen(SERVE_PORT)
            if self.listener is not None:
                self.probe = code_swap.ListenerProbe(self.probe, self.plan['paths']['control'])
            self.record('supervisor.serve_listener', bound=self.listener is not None)
        code_swap.advertise(self.plan['paths']['control'], listener=self.listener)

    def run(self):
        try:
            self._bind_listener()
            self.start_all()
            while not self.stop.is_set():
                self._control()
                self._release_orphaned_hold()
                for child in self.children:
                    if self.stop.is_set():
                        break
                    process = self.running.get(child.name)
                    if child.name not in self.held and process is not None:
                        self._observe(child, process.poll())
                self.sleep(0.1)
        finally:
            self.stop.set()
            # Dictionary insertion order tracks each currently owned start,
            # including replacement processes after a crash or deployment.
            with ExitStack() as cleanup:
                for name in self.running:
                    cleanup.callback(self._stop_child, name)
            if self.listener is not None:
                self.listener.close()

    def _observe(self, child, code):
        if code is None:
            self._note_stable(child.name)
        elif code == 0:
            # Not restarted (a clean exit is deliberate), but never silent.
            self.running.pop(child.name)
            self.record('supervisor.child_exited', child=child.name, code=0)
        else:
            self._restart(child)


def stop_process(process):
    # Children own sessions, so helpers cannot survive a wrapper's death.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)
    # A wrapper can exit before its helpers. Reap any remaining group members.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


#: Settings measured on the core on 2026-10-26 (ideas 01M5X3D29A and
#: 01M5X3SD6R, owner pre-approved): nobody could see which statements cost
#: what, 61 GB of temporary files at the 4 MB work_mem default, 16 hours of
#: checkpointer writes at max_wal_size 1 GB, random_page_cost 4 on an SSD
#: volume, and JIT compiling the short queries that dominate.
POSTGRES_SETTINGS = (
    'shared_preload_libraries=pg_stat_statements', 'pg_stat_statements.track=top',
    'work_mem=32MB', 'maintenance_work_mem=256MB', 'random_page_cost=1.1', 'jit=off',
    'max_wal_size=4GB')


def postgres_options():
    """Server options: the measured settings, then a bounded shared_buffers size from the deployment."""
    options = [arg for setting in POSTGRES_SETTINGS for arg in ('-c', setting)]
    value = os.environ.get('AGENTOS_POSTGRES_SHARED_BUFFERS')
    if value is None:
        return options
    if not SHARED_BUFFERS.fullmatch(value):
        raise ValueError('invalid AGENTOS_POSTGRES_SHARED_BUFFERS')
    return [*options, '-c', f'shared_buffers={value}']


def postgres_argv(plan):
    data = Path(plan['paths']['postgres'])
    return ['postgres', '-D', str(data), '-h', external_postgres.listen_addresses(),
            '-p', str(plan['postgres_port']),
            '-k', str(postgres_socket(plan)), *postgres_options()]


def run_postgres(plan):
    external_postgres.require_local(plan)
    data = Path(plan['paths']['postgres'])
    if not (data / 'PG_VERSION').exists():
        subprocess.run(['initdb', '-D', str(data), '--auth-local=trust',
                        '--auth-host=scram-sha-256'], check=True)
    os.execvp('postgres', postgres_argv(plan))


def tailscale_state_dir(plan):
    """Where the node key lives: AGENTOS_TAILSCALE_STATE, outside the state root, or the root's tailscale/.

    Outside the root, a restore into an emptied root keeps the Machine's one
    tailnet identity and needs no new auth key.
    """
    configured = os.environ.get('AGENTOS_TAILSCALE_STATE', '').strip()
    if not configured:
        return Path(plan['paths']['tailscale'])
    target = Path(os.path.abspath(configured))
    root = Path(plan['state_root'])
    if not Path(configured).is_absolute() or target == root or target.is_relative_to(root):
        raise ValueError('AGENTOS_TAILSCALE_STATE must be an absolute path outside the state root')
    return target


def adopt_tailscale_state(plan):
    """Move a node key from the root's tailscale/ to the configured directory once; never overwrite one."""
    target, legacy = tailscale_state_dir(plan), Path(plan['paths']['tailscale'])
    if target == legacy:
        return target
    paths.ensure_state_root(target)
    if not (target / 'tailscaled.state').exists() and (legacy / 'tailscaled.state').is_file():
        for entry in legacy.iterdir():
            os.replace(entry, target / entry.name)
    return target


def tailscale_commands(plan):
    """The daemon, login and publication commands for the Machine's tailnet node."""
    sock = Path(plan['paths']['control']) / 'tailscaled.sock'
    cli = ['tailscale', f'--socket={sock}']
    hostname = os.environ.get('AGENTOS_TS_HOSTNAME', 'agentos-core')
    if not re.fullmatch(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?', hostname):
        raise ValueError('invalid AGENTOS_TS_HOSTNAME')
    return {
        # Userspace networking needs no tun device or root; the node key
        # persists on the volume so a restart keeps one tailnet identity.
        'daemon': ['tailscaled', '--tun=userspace-networking',
                   f'--statedir={tailscale_state_dir(plan)}', f'--socket={sock}'],
        # The CLI does not read TS_AUTHKEY (only Tailscale's container
        # entrypoint does); run_tailscale hands the key over as a private
        # file through --auth-key=file:, so it never appears on a command line.
        'up': [*cli, 'up', f'--hostname={hostname}'],
        'serve': [*cli, 'serve', '--bg', '--https=443', f'http://127.0.0.1:{SERVE_PORT}'],
    }


def _auth_key_file(control):
    """Write TS_AUTHKEY to an owner-only file for `tailscale up`, or None when unset.

    A persisted node key makes later boots log in without it; the file is
    removed as soon as the login loop ends, whatever its outcome.
    """
    key = os.environ.get('TS_AUTHKEY', '').strip()
    if not key:
        return None
    path = Path(control) / '.tailscale-authkey'
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(key)
    return path


def run_tailscale(plan, *, popen=subprocess.Popen, run=subprocess.run, clock=time.monotonic,
                  sleep=time.sleep):
    """Own tailscaled: join the tailnet, publish serve over HTTPS, then follow the daemon."""
    adopt_tailscale_state(plan)
    commands = tailscale_commands(plan)
    daemon = popen(commands['daemon'])
    deadline = clock() + 240
    key_file = _auth_key_file(Path(plan['paths']['control']))
    up = commands['up'] + ([f'--auth-key=file:{key_file}'] if key_file else [])
    try:
        while run(up, check=False, timeout=120).returncode != 0:
            if daemon.poll() is not None or clock() >= deadline:
                daemon.terminate()
                return 1
            sleep(2)
    finally:
        if key_file:
            key_file.unlink(missing_ok=True)
    run(commands['serve'], check=True, timeout=60)
    write_json(Path(plan['paths']['control']) / 'tailscale-ready.json', {'pid': os.getpid()})
    # A daemon exit is a failure to the supervisor, which restarts this child.
    return daemon.wait() or 1


def run_serve():
    # Taken first, so no process serve starts inherits the listening socket.
    listener = code_swap.inherited_listener()
    from . import server
    from .cli import build_service
    from .storage.report_walks import install as read_walk_reports, installed

    class ExternalWorker(server._WorkerSupervisor):
        def _spawn(self):
            # Retain heartbeat mirroring and health reporting, with worker
            # ownership in the core parent rather than a second worker
            # supervisor. Serve still owns the brain child everywhere, and
            # the reports plane wherever it reads walk reports from files
            # (#1241; the core started neither until 2026-11-07). During a code
            # swap the old serve's Brain runs until that serve exits.
            code_swap.await_predecessor(listener)
            self._spawn_plane("brain")
            if installed(self.service.graph):
                self._spawn_plane("reports")

    server._WorkerSupervisor = ExternalWorker
    from .heap_report import arm_gc_posture
    arm_gc_posture()
    service = build_service()
    # History walks run only in the reports plane serve supervises (#1241).
    read_walk_reports(service.graph)
    server.serve(service, port=4747,
                 ts_identity=os.environ.get('AGENTOS_TS_IDENTITY'), listener=listener)


def lifecycle_request(root, action):
    control = Path(root) / 'core'
    identity = uuid.uuid4().hex
    write_json(control / 'request.json', {'id': identity, 'action': action, 'pid': os.getpid()})
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        try:
            response = json.loads((control / 'response.json').read_text())
        except (OSError, ValueError):
            response = {}
        if response.get('id') == identity:
            if response.get('error'):
                raise RuntimeError(response['error'])
            return response.get('pid')
        time.sleep(0.1)
    raise RuntimeError('core lifecycle request timed out')


class ManagedProcess:
    """The deploy proof observes a child owned and reaped by the core parent."""
    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return 1
        return None


def deploy_tick(plan):
    # A hosted core runs the image it was built from: there is no mutable
    # checkout to activate, and a release is a new image on the Machine.
    # agentos/core_release.py gates origin/main and releases it behind
    # deploy.core_auto_release; off, the tick only reports that.
    from .deploy import DeployConfig, DeployError, deployment_transaction
    from .core_release import CoreReleaser, core_auto_release_enabled
    config = DeployConfig(repo=Path(plan['paths']['deploy_checkout']),
                          python=Path(sys.executable), state_root=Path(plan['state_root']))
    if not core_auto_release_enabled(config.state_root):
        print(json.dumps({'status': 'skipped', 'reason': 'core_auto_release_disabled'}),
              flush=True)
        return
    with ExitStack() as transaction:
        try:
            transaction.enter_context(deployment_transaction(config))
        except DeployError as exc:
            # A merge gate holds the deploy lock for minutes. Raising here crashed this
            # child ten times in a row and the supervisor held it, stopping releases
            # (2026-10-30); the loop retries on its next tick instead.
            print(json.dumps({'status': 'deferred', 'reason': 'deploy_lock_busy',
                              'detail': str(exc)}), flush=True)
            return
        driver = CoreReleaser(config)
        try:
            print(json.dumps(driver.observe()), flush=True)
        except DeployError as exc:
            print(json.dumps({'status': 'error', 'detail': str(exc)}), flush=True)
        finally:
            try:
                driver.sweep_stale_candidates()
            except DeployError:
                pass  # no checkout yet: nothing staged to sweep


def provision_readonly_login(plan):
    """Create the read-only login once per boot (idea 01M5X3SSZ8).

    A hosted core release is a new image, so the deploy driver's migration
    step, which creates it elsewhere, never runs here. A failure names only
    its type, never a DSN, and never stops the deploy child.
    """
    from .storage import deploy_state
    try:
        target = deploy_state.provision_readonly(plan['state_root'])
        print(json.dumps({'readonly_login': str(target) if target else 'skipped'}), flush=True)
    except Exception as exc:
        print(json.dumps({'readonly_login': 'failed', 'error': type(exc).__name__}), flush=True)


_watchdog_module = None


def watchdog_module():
    """The watchdog loaded once per child process: its tick keeps state
    between ticks (the reused graph export), which a fresh load per tick
    threw away, so every tick exported the workspace again (2026-10-26)."""
    global _watchdog_module
    if _watchdog_module is None:
        # tools is shipped beside the installed package in the container source.
        source = Path(__file__).resolve().parents[1] / 'tools' / 'infra_watchdog.py'
        spec = importlib.util.spec_from_file_location('core_watchdog', source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _watchdog_module = module
    return _watchdog_module


def watchdog_tick(plan):
    module = watchdog_module()
    module.STATE_ROOT = plan['state_root']
    module.CANONICAL_REPO = plan['paths']['deploy_checkout']
    module.run_tick(state_root=plan['state_root'])


def run_child(name, plan):
    # Before the update below rewrites it from this child's own plan.
    external_postgres.require_same_mode(plan)
    os.environ.update(child_environment(plan, name))
    if name == 'postgres' and external_postgres.selected(plan):
        return external_postgres.run_monitor(plan)
    if name == 'postgres':
        run_postgres(plan)
    elif name == 'serve':
        run_serve()
    elif name == 'worker':
        from .cli import main as cli_main
        return cli_main(['worker'])
    elif name == 'tailscale':
        return run_tailscale(plan)
    else:
        tick = deploy_tick if name == 'deploy' else watchdog_tick
        first = name == 'deploy'
        while True:
            write_json(Path(plan['paths']['control']) / f'{name}-ready.json',
                       {'pid': os.getpid()})
            if first:
                provision_readonly_login(plan)
                first = False
            tick(plan)
            time.sleep(60)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', type=Path)
    parser.add_argument('--postgres-port', type=int, default=5432)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--restore-checkpoint', type=Path,
                        default=os.environ.get('AGENTOS_CORE_CHECKPOINT') or None,
                        help='sealed recovery checkpoint that rebuilds an empty state root')
    parser.add_argument('--i-am-the-only-writer', action='store_true',
                        help=f'declare the checkpoint source fenced (or place a {SOLE_WRITER_FILE} '
                             'file beside the checkpoint directory)')
    parser.add_argument('--child', choices=NAMES + OPTIONAL, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = resolve_state_root(args.state_root)
    checkpoint = args.restore_checkpoint

    def declared():
        return args.i_am_the_only_writer or (
            checkpoint is not None and (Path(checkpoint).parent / SOLE_WRITER_FILE).is_file())

    require_checkpoint = os.environ.get('AGENTOS_CORE_REQUIRE_CHECKPOINT') == '1'
    if args.check or args.child:
        decision = boot_decision(root, checkpoint=checkpoint, sole_writer=declared(),
                                 require_checkpoint=require_checkpoint)
    else:
        # The relay answers the Machine check (503) while the core waits.
        start_relay()
        decision = await_boot(root, checkpoint=checkpoint, declared=declared,
                              require_checkpoint=require_checkpoint)
        if decision.startswith('refuse:'):
            print(json.dumps({'boot': decision}), file=sys.stderr, flush=True)
            return 3
        if decision == 'restore':
            print(json.dumps({'boot': decision, 'restore': restore_into(root, checkpoint)}), flush=True)
    plan = make_plan(root, postgres_port=args.postgres_port)
    plan['boot'] = decision
    validate_plan(plan)
    if args.check:
        print(json.dumps(plan, indent=2))
        return 0
    if args.child:
        return run_child(args.child, plan)
    seed_agent_token(root)
    seed_fly_api_token(root)
    from .log_signals import LogMonitor
    monitor = LogMonitor(plan['paths']['control'])
    monitor.start()
    release = code_swap.boot_release(root)
    if release is not None:
        record_event('supervisor.code_release', commit=release['commit'], path=release['path'])
    supervisor = Supervisor(plan, log_monitor=monitor, listen=code_swap.bind_listener, release=release)
    # Stops a runaway agentos Python process (the Brain was OOM-killed four
    # times on 2026-11-14) before the kernel does; reads only /proc.
    from .core_memory_guard import start_guard
    start_guard(plan['state_root'], supervisor.stop)
    previous = signal.signal(signal.SIGTERM, supervisor.handle_sigterm)
    try:
        supervisor.run()
    finally:
        signal.signal(signal.SIGTERM, previous)
        monitor.stop()
    return supervisor.exit_code


if __name__ == '__main__':
    raise SystemExit(main())
