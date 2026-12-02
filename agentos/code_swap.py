"""Switch the core's application children to new code without a restart.

The operator runs ``python3 -m agentos.code_swap release <commit>`` on the
core (agentos/code_release.py): it builds the release directory, checks the
commit changes only application code, applies new schema versions, and asks
the supervisor to switch. ``status`` and ``rollback`` complete the command.
The core supervisor (agentos/core_supervisor.py) owns the switch, so
PostgreSQL, its warm cache and its connections never restart:

* The supervisor binds serve's port once and passes the listening socket to
  each serve child (``AGENTOS_SERVE_LISTEN_FD``). A new serve starts beside
  the old one and proves readiness. Only then does the old one stop
  accepting and finish its requests, bounded by ``DRAIN_SECONDS``. Waiting
  connections stay in the shared queue, so none is refused. Without an
  inherited socket (local development, the startup proof) serve binds
  its own port as before.
* Worker, watchdog and deploy restart one at a time on the new release:
  ``PYTHONPATH`` and ``AGENTOS_BUILD_STAMP`` point at its directory. The
  children keep ``-P``, so the working directory never wins an import.
  PostgreSQL and the tailnet child keep running on the image's code.
* The switch is proved by each child's readiness and then a 200 from
  serve's readiness route within ``HEALTH_SECONDS``. A failure switches back
  the same way. A release that migrated the schema is held instead: the
  previous code cannot read the new schema (core_release.py, "held").

The supervisor process itself always runs the image's code. That is why
the modules it imports at start are image inputs
(code_release.SUPERVISOR_MODULES).

Which code a booting supervisor starts (``boot_release``): the recorded
release when it was swapped onto this very image (a Machine restart, or an
image rollback to it), or when its commit is strictly newer than the image's
(the image's commit is its ancestor in the release source repository).
Anything else runs the image's own code: an image built from the same or
newer code (the usual manual ``fly deploy``), an unrelated one, or a missing
or damaged release directory.

Records under ``<state root>/releases``:

* ``<commit>/``: the exact gated tree plus ``build-stamp.json``, read-only.
* ``live.json``: the release the application children run, the image
  commit it was swapped onto, the release before it and the schema
  versions the swap applied.
* ``live-path``: that directory as one line, for shell tools; absent while
  the core runs the image's code.
* ``swap-verdict.json``: the last switch's outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time

RELEASES = 'releases'
SOURCE = 'core-release-source'
LIVE = 'live.json'
LIVE_PATH = 'live-path'
VERDICT = 'swap-verdict.json'
STAMP = 'build-stamp.json'
CAPABILITY = 'supervisor.json'
SERVE_READY = 'serve-ready.json'
LIVE_SCHEMA = 'agentos.core-live-release.v1'
VERDICT_SCHEMA = 'agentos.core-code-swap-verdict.v1'
LISTEN_FD_ENV = 'AGENTOS_SERVE_LISTEN_FD'
READY_FILE_ENV = 'AGENTOS_SERVE_READY_FILE'
PREDECESSOR_ENV = 'AGENTOS_SERVE_PREDECESSOR_PID'
BUILD_STAMP_ENV = 'AGENTOS_BUILD_STAMP'
IMAGE_STAMP_ENV = 'AGENTOS_CORE_IMAGE_STAMP'
#: Restarted in this order on a switch; PostgreSQL and tailscale never are.
APPLICATION = ('serve', 'worker', 'watchdog', 'deploy')
#: The old serve finishes its requests within this bound. Its idle keep-alive
#: connections close after serve's 30 s socket timeout, and a request that
#: arrives on one meanwhile is answered and then the connection closes.
DRAIN_SECONDS = 45.0
#: After the switch, serve's readiness route must answer 200 within this.
HEALTH_SECONDS = 300.0
#: A new serve holds its Brain and reports planes until the old serve exits,
#: so two Brain drivers never run at once; past this it starts them anyway.
PREDECESSOR_WAIT_SECONDS = 120.0
BACKLOG = 128
_COMMIT = re.compile(r'[0-9a-f]{40}')


def read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.tmp')
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def read_stamp(path):
    """{commit, tree} from a build stamp; empty when unreadable or malformed."""
    stamp = read_json(path) or {}
    commit, tree = str(stamp.get('commit') or '').lower(), str(stamp.get('tree') or '').lower()
    return {'commit': commit, 'tree': tree} if _COMMIT.fullmatch(commit) and _COMMIT.fullmatch(tree) else {}


def image_stamp_path():
    """The image's own stamp, also from inside a swapped release."""
    configured = os.environ.get(IMAGE_STAMP_ENV) or os.environ.get(BUILD_STAMP_ENV)
    return Path(configured) if configured else Path(__file__).resolve().parents[1] / STAMP


def releases_dir(state_root):
    return Path(state_root) / RELEASES


def release_env(release):
    """What a child on ``release`` needs; nothing for the image's own code."""
    if not release:
        return {}
    path = Path(release['path'])
    return {'PYTHONPATH': str(path), BUILD_STAMP_ENV: str(path / STAMP),
            IMAGE_STAMP_ENV: str(image_stamp_path())}


def valid_release(state_root, path, commit, tree):
    """The release at ``releases/<commit>`` whose stamp names commit and tree, else None."""
    if not (isinstance(commit, str) and _COMMIT.fullmatch(commit) and isinstance(path, str)):
        return None
    expected = releases_dir(state_root) / commit
    candidate = Path(path)
    if (candidate != expected or candidate.is_symlink() or not candidate.is_dir()
            or read_stamp(candidate / STAMP) != {'commit': commit, 'tree': tree}):
        return None
    return {'commit': commit, 'tree': tree, 'path': str(candidate)}


def git_env():
    return {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}


def newer_than(state_root, ancestor, descendant):
    """True only when the release source proves ``descendant`` strictly newer."""
    if ancestor == descendant:
        return False
    git_dir = Path(state_root) / SOURCE / '.git'
    try:
        done = subprocess.run(['git', f'--git-dir={git_dir}', 'merge-base', '--is-ancestor',
                               ancestor, descendant], env=git_env(), capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def selected_release(state_root, image=None, *, newer=newer_than):
    """The release the application children start on (module docstring), or
    None for the image's own code. Reads only."""
    image = read_stamp(image_stamp_path()) if image is None else image
    record = read_json(releases_dir(state_root) / LIVE) or {}
    if not image or record.get('schema') != LIVE_SCHEMA:
        return None
    recorded = valid_release(state_root, record.get('path'), record.get('commit'), record.get('tree'))
    if recorded and (record.get('image') == image['commit']
                     or newer(state_root, image['commit'], recorded['commit'])):
        return recorded
    return None


def boot_release(state_root, image=None, *, newer=newer_than):
    """``selected_release``, with ``live-path`` written to match."""
    release = selected_release(state_root, image, newer=newer)
    _write_live_path(state_root, release)
    return release


def _write_live_path(state_root, release):
    target = releases_dir(state_root) / LIVE_PATH
    if release is None:
        target.unlink(missing_ok=True)
        return
    temporary = target.with_name(f'.{LIVE_PATH}.tmp')
    temporary.write_text(release['path'] + '\n', encoding='utf-8')
    os.replace(temporary, target)


def write_live(state_root, release, *, previous, applied=()):
    """Record what the application children run now; the image removes the record."""
    root = releases_dir(state_root)
    if release is None:
        (root / LIVE).unlink(missing_ok=True)
    else:
        write_json(root / LIVE, {
            'schema': LIVE_SCHEMA, **release, 'switched_at': time.time(),
            'image': read_stamp(image_stamp_path()).get('commit'), 'previous': previous,
            'applied_schema_versions': list(applied)})
    _write_live_path(state_root, release)


def advertise(control, *, listener):
    """Tell the release command (agentos/code_release.py) this supervisor swaps code."""
    write_json(Path(control) / CAPABILITY, {'pid': os.getpid(), 'code_swap': True, 'probe': True,
                                            'listener': bool(listener)})


# -- the shared serve listener ------------------------------------------------

def bind_listener(port, host='127.0.0.1'):
    """Bind serve's port once for every serve child; None when it is taken."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(BACKLOG)
        # Two serves accept from one queue during a switch: a blocking accept
        # could wait for the next connection with its shutdown request unseen.
        sock.setblocking(False)
    except OSError:
        sock.close()
        return None
    return sock


def listener_env(listener, control, predecessor=None):
    env = {LISTEN_FD_ENV: str(listener.fileno()), READY_FILE_ENV: str(Path(control) / SERVE_READY)}
    if predecessor is not None:
        env[PREDECESSOR_ENV] = str(predecessor)
    return env


@dataclass
class Inherited:
    """The listening socket a serve child received, and its readiness file."""
    sock: socket.socket
    ready_path: Path
    predecessor: int | None = None


def inherited_listener(environ=None):
    """Take the inherited socket out of the environment, so grandchildren never see it."""
    environ = os.environ if environ is None else environ
    descriptor = environ.pop(LISTEN_FD_ENV, None)
    ready = environ.pop(READY_FILE_ENV, None)
    predecessor = environ.pop(PREDECESSOR_ENV, None)
    if not (descriptor and ready):
        return None
    sock = socket.socket(fileno=int(descriptor))
    sock.set_inheritable(False)
    sock.setblocking(False)
    return Inherited(sock, Path(ready), int(predecessor) if predecessor else None)


class _SharedServer(ThreadingHTTPServer):
    def get_request(self):
        connection, address = self.socket.accept()
        # Some platforms hand a non-blocking listener's connections over non-blocking.
        connection.setblocking(True)
        return connection, address


def http_server(address, handler, listener=None, *, plain=ThreadingHTTPServer):
    """Serve's HTTP server: on the inherited socket, armed to drain, when the
    core supervisor passed one; else ``plain`` binding ``address`` itself."""
    if listener is None:
        return plain(address, handler)
    server = _SharedServer(address, handler, bind_and_activate=False)
    server.socket.close()
    server.socket = listener.sock
    host, port = listener.sock.getsockname()[:2]
    server.server_address, server.server_name, server.server_port = (host, port), socket.getfqdn(host), port
    arm(server, listener)
    return server


def arm(server, listener):
    """With an inherited socket: acknowledge readiness once the accept loop
    runs, and drain on SIGTERM instead of dying with requests in flight. A
    SIGTERM before the loop starts makes the loop end at once."""
    if listener is None:
        return
    original, acknowledged = server.service_actions, []

    def service_actions():
        if not acknowledged:
            acknowledged.append(True)
            write_json(listener.ready_path, {'pid': os.getpid()})
        original()

    def drain(_signum, _frame):
        # Every later answer closes its connection, so keep-alive peers move on.
        server.RequestHandlerClass.protocol_version = 'HTTP/1.0'
        threading.Thread(target=server.shutdown, name='serve-drain', daemon=True).start()

    server.service_actions = service_actions
    signal.signal(signal.SIGTERM, drain)


def await_predecessor(listener, *, clock=time.monotonic, sleep=time.sleep,
                      seconds=PREDECESSOR_WAIT_SECONDS):
    """Return once the serve this one replaces has exited, bounded."""
    if listener is None or not listener.predecessor:
        return
    deadline = clock() + seconds
    while clock() < deadline:
        try:
            os.kill(listener.predecessor, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        sleep(0.2)


class ListenerProbe:
    """Serve is ready once its own accept loop runs and the port answers HTTP."""

    def __init__(self, probe, control):
        self.inner, self.ready_path = probe, Path(control) / SERVE_READY

    def __call__(self, child, process, plan):
        if child.name == 'serve' and (read_json(self.ready_path) or {}).get('pid') != process.pid:
            return False
        return self.inner(child, process, plan)


def drain_process(process, seconds=DRAIN_SECONDS):
    """Ask a serve process group to drain, then reap it within the bound."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


# -- the switch -----------------------------------------------------------------

def handoff_serve(sup, child):
    """Start the new serve beside the old one; stop the old one only after
    the new one is ready. A new serve that fails leaves the old one serving."""
    old = sup.running.pop('serve', None)
    if old is None or old.poll() is not None or sup.listener is None:
        if old is not None:
            sup.terminate(old)
        sup._spawn(child)
        return sup._wait_ready(child)
    sup._spawn(child, predecessor=old.pid)
    if sup._wait_ready(child):
        sup.drain(old)
        return True
    sup._stop_child('serve')
    sup.running['serve'] = old
    return False


def switch(sup, release, names=APPLICATION):
    """Restart ``names`` one at a time on ``release``; the first that fails, or None."""
    sup.release = release
    for name in names:
        child = sup.child(name)
        if child is None:
            continue
        if name == 'serve':
            ready = handoff_serve(sup, child)
        else:
            sup._stop_child(name)
            sup._spawn(child)
            ready = sup._wait_ready(child)
        if not ready or sup.stop.is_set():
            return name
    return None


def await_health(sup, seconds=HEALTH_SECONDS):
    """None once serve's readiness answers 200 with every application child up."""
    deadline = sup.clock() + seconds
    while not sup.stop.is_set():
        for name in APPLICATION:
            process = sup.running.get(name)
            if sup.child(name) is not None and (process is None or process.poll() is not None):
                return f'{name} exited after the switch'
        if sup.health() == 200:
            return None
        if sup.clock() >= deadline:
            return f'serve readiness did not answer 200 within {seconds:g} s'
        sup._refuse_request('a code swap is proving its release')
        sup.sleep(1.0)
    return 'the supervisor is stopping'


def _reverted(failed, sup):
    """The children to move back: all switched ones, and a failed one that is down."""
    if failed is None:
        return APPLICATION
    names = APPLICATION[:APPLICATION.index(failed) + 1]
    serve = sup.running.get('serve')
    if failed == 'serve' and serve is not None and serve.poll() is None:
        return names[:-1]  # the old serve kept serving the previous code
    return names


def perform(sup, message):
    """Handle one ``swap`` request; the response fields for the requester."""
    root = sup.plan['state_root']
    # ``image``: back to the image's own code (the rollback of a first swap).
    target = None if message.get('image') is True else valid_release(
        root, message.get('path'), message.get('commit'), message.get('tree'))
    if target is None and message.get('image') is not True:
        return {'error': 'code swap refused: the release directory does not match its stamp'}
    applied = list(message.get('applied_schema_versions') or [])
    previous = sup.release
    named = target or {**read_stamp(image_stamp_path()), 'path': None}
    verdict = {'schema': VERDICT_SCHEMA, 'id': message.get('id'), 'candidate': named.get('commit'),
               'tree': named.get('tree'), 'path': named['path'], 'previous': previous,
               'applied_schema_versions': applied, 'issued_at': time.time(),
               'rollback': {'taken': False}}
    sup.record('supervisor.code_swap', phase='switching', commit=named.get('commit'),
               previous=(previous or {}).get('commit'))
    failed = switch(sup, target)
    detail = f'{failed} did not become ready on the new release' if failed else await_health(sup)
    verdict['switched_at'] = time.time()
    if detail is None:
        verdict.update(outcome='healthy', healthy_at=time.time())
        write_live(root, target, previous=previous, applied=applied)
    elif applied:
        verdict.update(outcome='held', detail=f'{detail}; schema versions {applied} were applied, '
                                              'so the release stays and is never switched back')
        write_live(root, target, previous=previous, applied=applied)
    else:
        rollback = {'taken': True, 'started_at': time.time(), 'to': previous}
        back = switch(sup, previous, _reverted(failed, sup))
        back = f'{back} did not become ready on the previous release' if back else await_health(sup)
        rollback['status'] = 'restored' if back is None else 'failed'
        verdict.update(outcome='restored' if back is None else 'rollback_failed', rollback=rollback,
                       detail=detail if back is None else f'{detail}; rollback: {back}')
        if back is None:
            write_live(root, previous, previous=None)
    write_json(releases_dir(root) / VERDICT, verdict)
    sup.record('supervisor.code_swap', phase='done', commit=named.get('commit'),
               outcome=verdict['outcome'], detail=verdict.get('detail'))
    return {'verdict': verdict}


if __name__ == '__main__':  # pragma: no cover - python3 -m agentos.code_swap
    # The command lives in its own module, outside the supervisor's imports.
    from agentos.code_release import main
    raise SystemExit(main())
