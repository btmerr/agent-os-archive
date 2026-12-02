"""Automatic release of the hosted Agent OS core from its own deploy driver.

The core runs the image it was built from, so a release is a new image on
its one Fly Machine. The deploy driver on the core observes origin/main
exactly as the Mac driver does (the same focused gate, offloaded to Fly;
the same deferral reasons; the same failed-candidate park), then releases
with the design below instead of ``fly deploy`` from inside the Machine.

Before any gate or build, the candidate must keep the committed assurance
floor and pass the owner's protected assurance copy, run against its exact
commit under verification containment (``CoreReleaser._assurance_floor``);
a failing, missing or unproven verdict holds the release once a protected
verdict has passed on this core. Before that first pass the verdict is
recorded but does not hold (``CoreReleaser._protected_enforced``).

Design: the core builds, a release watcher Machine deploys and observes.

A ``fly deploy`` issued from inside the core Machine dies when Fly replaces
that Machine, and nothing outside it then observes health or restores the
previous image; Fly's restart policy restarts a broken image forever. So
the core only prepares the release:

1. build the candidate's core image with Fly's remote builder (``flyctl
   deploy --build-only --push`` from a clean snapshot of exactly the gated
   commit, the way the gate image is built), bound to its pushed digest,
   then run that image once in the gate app through its own entrypoint and
   refuse it unless the agentos user can import the supervisor. The registry
   may not serve a just-pushed manifest at once, so the run waits, bounded,
   for it; the release then binds the digest the registry resolved;
2. persist the previous Machine configuration for a manual restore and a
   pending-release record on the volume;
3. create one ephemeral release watcher Machine in the gate app. It runs the
   currently deployed core image, never the candidate's, so the code that
   rolls back is the code that already proved itself. It holds the Fly
   token only in its environment.

The watcher updates the core Machine to the new digest through the Machines
API, then observes Fly's own readiness check on that Machine (the check
reaches serve's readiness through the supervisor's loopback relay). Passing
checks that were produced after the update, on the new digest, with the
Machine started, are health. Anything else within the window restores the
previous configuration on the same Machine and volume and waits for the
same observation, starting the Machine when Fly left the restored version
stopped; a refused start is a failed rollback (exit 3). The watcher records its verdict as its own Machine
metadata and exit code, then exits.

The restore rule applies only when the release migrated no schema versions
beyond the running code's expected set. A release that migrated the schema
is held, never rolled back: on failed readiness the watcher leaves the
candidate digest in place, starts it once if Fly left it stopped, and reports
``held`` (exit 5) with the applied versions and last Machine state and checks.
The next tick parks that candidate, keeps the watcher and records failure
evidence without deploy receipts. Recover by rolling forward with a fix
commit; the previous image cannot read the new schema.

The next driver tick on the core finalizes: the new image's driver after a
healthy release, the restored image's driver after a rollback. It reads the
verdict, cross-checks its own build stamp and the Machine's digest, and
only then records the attestation (``continuous-deploy.json`` ``fly_core``,
as the Mac path does), the release evidence under
``verification-evidence/deploy/<commit>.release.json``, the deploy receipts
and the remote checkout sync, and destroys the watcher. A rolled-back or
unobserved release records the candidate as failed, so it parks until a new
commit lands, exactly like a red gate.

Everything is behind ``deploy.core_auto_release`` (default off) and needs
``AGENTOS_CORE_RELEASE_REPOSITORY`` (the GitHub slug the core is built
from) so the driver can clone its own source and keep a detached deploy
checkout at the running build-stamp commit to stage candidates from. Gate
scope selection runs inside each candidate's own worktree
(``Deployer._candidate_gate_scope``), judged by the candidate's declarations.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

from . import assurance_suite
from . import core_supervisor
from . import deploy as deploy_mod
from . import policy as policy_mod
from .deploy import (
    ATTESTATION_SCHEMA, CORE_RELEASE_PENDING_NAME, DeployError, Deployer, FLY_CORE_APP,
    FLY_CORE_CONFIG, FLY_CORE_TARGET, FLY_GATE_APP_VAR, FLY_GATE_REGION_VAR, _IMAGE_DIGEST)
from .runner.fly_gate import MachinesApi, RUNNING_STATES, parse_machine_time

POLICY_KEY = "deploy.core_auto_release"
INTERVAL_KEY = "deploy.core_auto_release_min_interval_seconds"
DRAIN_KEY = "deploy.core_release_drain_after_seconds"
REPOSITORY_VAR = "AGENTOS_CORE_RELEASE_REPOSITORY"
INSTRUCTION_VAR = "AGENTOS_CORE_RELEASE"
SOURCE_NAME = "core-release-source"
PENDING_NAME = CORE_RELEASE_PENDING_NAME
VERDICT_KEY = "agentos_core_release_verdict"
#: The image stamps the commit it was built from (containers/core/Dockerfile).
#: The image names its own stamp: the deploy child runs with the deploy
#: checkout as its working directory, so a path relative to this module
#: resolves into the checkout (which carries no stamp) once it exists.
BUILD_STAMP_VAR = "AGENTOS_BUILD_STAMP"
BUILD_STAMP = Path(os.environ.get(BUILD_STAMP_VAR) or
                   Path(__file__).resolve().parents[1] / "build-stamp.json")
#: Update, stop with the 90 s kill timeout, boot PostgreSQL, serve and the
#: tailnet, then pass the readiness check with its 300 s grace period.
WATCH_TIMEOUT_SECONDS = 900.0
WATCH_POLL_SECONDS = 5.0
#: Past this, a watcher that reported nothing is treated as lost.
WATCH_GRACE_SECONDS = 300.0
EXIT_CODES = {"healthy": 0, "restored": 2, "rollback_failed": 3, "aborted": 4, "held": 5}
_OUTCOMES = {code: outcome for outcome, code in EXIT_CODES.items()}
_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_MACHINE_ID = re.compile(r"[A-Za-z0-9_-]+")
#: Runs after the image's entrypoint drops to the agentos user, exactly as
#: the core's supervisor starts. Running it as root would not have caught
#: the 2026-10-12 image whose package files only root could read.
SMOKE_CMD = ["python3", "-c", "import agentos.core_supervisor, agentos.core_release"]
SMOKE_TIMEOUT_SECONDS = 300.0
#: registry.fly.io can answer the first manifest fetch after ``flyctl deploy
#: --push`` returns with MANIFEST_UNKNOWN: on 2026-10-12 the smoke Machine
#: asked 1.2 s after the push for a digest the registry served minutes
#: later. The releaser waits, bounded, for the pushed manifest to appear.
IMAGE_RESOLVE_TIMEOUT_SECONDS = 180.0
IMAGE_RESOLVE_POLL_SECONDS = 10.0
_IMAGE_UNRESOLVABLE = re.compile(r"failed to get manifest|manifest[ _]unknown", re.IGNORECASE)
#: What flyctl prints for a pushed build: the label tag plus the digest.
_BUILT_IMAGE = re.compile(
    r"registry\.fly\.io/agentos-core:deploy-[0-9a-f]{12}@(sha256:[0-9a-f]{64})")
#: A remote build that fails is the builder's or the registry's doing far more
#: often than the candidate's (2026-10-28: ff586f61 "exited 1" on the core,
#: green from a Mac minutes later), so the tick retries it; this many failed
#: ticks in a row park the candidate like a red gate.
IMAGE_BUILD_PARK_AFTER = 3
#: A release restarts the core and cuts every turn and pipeline in flight (on
#: 2026-10-28 one release ended four planning turns and a reply). The tick
#: holds a release while any job or Build runs, but never longer than this:
#: a wedged job must not hold releases forever (the 2026-07-30 deadlock).
#: Written by the first passed protected verdict; from then on a failing,
#: missing or unproven verdict holds every release.
PROTECTED_ENFORCED_NAME = "protected-enforced.json"
IDLE_HOLD_KEY = "idle_hold"
IDLE_HOLD_MAX_SECONDS = 6 * 3600
#: Written while the protected check runs (about 11 minutes on five cells, an
#: hour on one), so the watchdog reads the undeployed tip as a release at work
#: rather than a silent park (2026-11-09: it paged at 17:29 and 19:29Z).
ASSURANCE_HOLD_KEY = "assurance_hold"
ASSURANCE_HOLD_MAX_SECONDS = 2 * 3600
#: While a fresh protected check runs, the driver prints a status line this
#: often. It printed nothing for the whole check, so on 2026-11-19 the release
#: looked stalled for 29 minutes (12:40Z to 13:09Z, and 00:49Z to 01:18Z).
WAIT_REPORT_SECONDS = 60.0
# A merge's composition gate runs on the core for about five minutes, and the
# restart cuts it off (#1427, 2026-11-01). The release waits this long for a
# running gate, then defers to the next tick.
MERGE_GATE_RELEASE_WAIT_SECONDS = 900.0
#: The commit whose protected check passed. Later ticks release this commit
#: and not the new tip of main: with a new candidate per merge, every tick
#: started the eleven-minute check again and no release finished (2026-11-09,
#: five hours behind main). Later merges go in the next release.
RELEASE_PIN_KEY = "release_pin"
IMAGE_BUILD_FAILURES_KEY = "image_build_failures"
#: How much of the build output the record keeps (the token redacted).
_BUILD_OUTPUT_TAIL = 600


@dataclass(frozen=True)
class SmokeSpec:
    """What one image smoke runs in the gate app, and how its refusals read."""
    cmd: tuple[str, ...]
    imports: str
    label: str = "fly-core"
    code: str = "core_image"
    env: tuple[tuple[str, str], ...] = ()
    resolve_seconds: float = IMAGE_RESOLVE_TIMEOUT_SECONDS


CORE_SMOKE = SmokeSpec(cmd=tuple(SMOKE_CMD), imports="agentos.core_supervisor")


@contextlib.contextmanager
def reporting_wait(status: dict, *, stream=None, first_after: float = 0.0, every: float | None = None):
    """Print ``status`` with the seconds elapsed, after ``first_after`` and then
    every ``every`` seconds (``WAIT_REPORT_SECONDS``), until the block ends."""
    stop, started = threading.Event(), time.monotonic()
    out = stream if stream is not None else sys.stdout
    every = WAIT_REPORT_SECONDS if every is None else every

    def report():
        wait = first_after
        while not stop.wait(wait):
            out.write(json.dumps({**status, "elapsed_seconds": int(time.monotonic() - started)}) + "\n")
            out.flush()
            wait = every
    thread = threading.Thread(target=report, name="release-wait-report", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


class ImageUnresolvable(DeployError):
    """The registry did not serve a pushed image within the smoke's wait."""


class ImageBuildFailed(DeployError):
    """``flyctl deploy --build-only --push`` exited non-zero."""


def core_auto_release_enabled(state_root: Path) -> bool:
    """The key from this driver's own state root, never ambient."""
    return policy_mod.PolicyStore(policy_mod.policy_path(state_root)).get_bool(POLICY_KEY)


def release_drain(state_root: Path | None = None) -> dict:
    """Read the gated work hold and its policy, without changing release state."""
    path = policy_mod.policy_path(state_root)
    threshold = policy_mod.PolicyStore(path).get_int(DRAIN_KEY)
    inactive = {"active": False, "commit": None, "held_seconds": 0}
    try:
        data = json.loads((path.parent / "continuous-deploy.json").read_text())
        hold = data.get(IDLE_HOLD_KEY) if isinstance(data, dict) else None
        if not isinstance(hold, dict) or not _COMMIT.fullmatch(str(hold.get("gated_commit") or "")):
            return inactive
        held = max(0, int(time.time() - float(hold["since"])))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return inactive
    return {"active": threshold > 0 and held >= threshold,
            "commit": hold["gated_commit"], "held_seconds": held}


def release_waits_on(state_root: Path, mission_id: str | None) -> bool:
    """Whether the pending core release is held for running work that includes this Build.

    On 2026-11-23 a release deferred ``work_active`` on Build 01M84T1531 after
    its advance died in REVIEWING, and the Build's retry_pipeline was refused
    because that release was pending: each waited on the other until the six
    hour cap. Retrying the Build the release waits on is how the release goes
    ahead, so that retry may start. The shared deploy lock still excludes the
    release's activation until the retry's result commits. Unreadable state
    never allows it.
    """
    if not mission_id or not (Path(state_root) / PENDING_NAME).exists():
        return False
    try:
        data = json.loads((policy_mod.policy_path(state_root).parent / "continuous-deploy.json").read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not isinstance(data.get(IDLE_HOLD_KEY), dict):
        return False
    from .storage import deploy_state
    return mission_id in deploy_state.busy(state_root)


def release_draining(state_root: Path | None = None) -> bool:
    """Whether new execution should wait for a gated core release.

    Launches and job claims hold while this is true, so running work can
    finish and the release go live; before this, operator and API work kept
    the core busy until the six-hour cap (2026-11-14). An unreadable state
    never holds work."""
    try:
        return bool(release_drain(state_root)["active"])
    except Exception:
        return False


def build_stamp(path: Path = BUILD_STAMP) -> dict[str, str]:
    """The commit and tree this image was built from; empty when unknown."""
    try:
        stamp = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    commit = str(stamp.get("commit") or "").lower() if isinstance(stamp, dict) else ""
    tree = str(stamp.get("tree") or "").lower() if isinstance(stamp, dict) else ""
    if not (_COMMIT.fullmatch(commit) and _COMMIT.fullmatch(tree)):
        return {}
    return {"commit": commit, "tree": tree}


def normalize_snapshot_modes(root: Path) -> None:
    """Give a snapshot the file modes git records: 0644, 0755 and 0755 dirs.

    The core's processes run with umask 0077, so a checkout there is private
    to the agentos user; ``COPY . .`` keeps those modes and the image's
    agentos user then cannot read its own package (2026-10-12 incident).
    Git tracks only the executable bit, so the snapshot stays clean.
    """
    for directory, _subdirectories, files in os.walk(root):
        os.chmod(directory, 0o755)
        for name in files:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o755 if os.stat(path).st_mode & 0o100 else 0o644)


def _output_tail(completed, token: str) -> str:
    """The end of a build's output, one line, with the Fly token redacted."""
    text = " ".join(((completed.stderr or "") + " " + (completed.stdout or "")).split())
    if token:
        text = text.replace(token, "[fly-token]")
    return text[-_BUILD_OUTPUT_TAIL:] or "no output"


def _serve_proof_line(output):
    for line in output.splitlines():
        try:
            proof = json.loads(line)
        except ValueError:
            continue
        if (isinstance(proof, dict)
                and proof.get("schema") == "agentos.serve-startup-proof.<redacted>"
                and proof.get("listening") is True
                and type(proof.get("port")) is int and 0 < proof["port"] < 65536):
            return line
    return None


def exit_code(machine: dict) -> int | None:
    """The init process's recorded exit code from the newest exit event."""
    for event in machine.get("events") or ():
        if isinstance(event, dict) and event.get("type") == "exit":
            code = ((event.get("request") or {}).get("exit_event") or {}).get("exit_code")
            return code if isinstance(code, int) else None
    return None


def image_unresolvable(detail: str) -> bool:
    """True when the Machines API could not fetch the image's manifest."""
    return _IMAGE_UNRESOLVABLE.search(detail) is not None


def machine_facts(machine: dict) -> dict[str, object]:
    """Digest, state, checks and configuration of one Machines API object."""
    facts = Deployer._fly_core_facts(machine)
    checks = machine.get("checks") if isinstance(machine.get("checks"), list) else []
    facts["checks"] = [
        {"name": item.get("name"), "status": item.get("status"),
         "updated_at": parse_machine_time(item.get("updated_at"))}
        for item in checks if isinstance(item, dict)]
    return facts


def _core_guest(stage: Path) -> dict:
    """Translate the candidate's single declared VM into the Machines API shape."""
    try:
        vms = tomllib.loads((stage / FLY_CORE_CONFIG).read_text())["vm"]
        if not isinstance(vms, list) or len(vms) != 1 or not isinstance(vms[0], dict):
            raise ValueError("one VM is required")
        size = re.fullmatch(r"(performance|shared-cpu)-([1-9][0-9]*)x", str(vms[0].get("size")))
        memory = re.fullmatch(r"([1-9][0-9]*)(mb|gb)", str(vms[0].get("memory")).lower())
        if size is None or memory is None:
            raise ValueError("explicit size and memory are required")
        return {"cpu_kind": "shared" if size[1] == "shared-cpu" else "performance",
                "cpus": int(size[2]), "memory_mb": int(memory[1]) * (1024 if memory[2] == "gb" else 1)}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DeployError("fly-core VM configuration is invalid") from exc


def _guest_matches(facts: dict, guest: dict | None) -> bool:
    actual = facts["config"].get("guest")
    return not guest or isinstance(actual, dict) and all(actual.get(key) == value for key, value in guest.items())


def _healthy(facts: dict, digest: str, issued_at: float, guest: dict | None = None) -> bool:
    """Started on the declared image and VM, with fresh passing checks."""
    return (_guest_matches(facts, guest) and facts["digest"] == digest and facts["state"] == "started"
            and bool(facts["checks"])
            and all(check["status"] == "passing" and check["updated_at"] is not None
                    and check["updated_at"] > issued_at for check in facts["checks"]))


def _held_detail(digest: str, versions: list, facts: dict) -> str:
    return (f"candidate {digest} held after applying schema versions {versions}: "
            f"readiness not observed; last Machine state={facts.get('state')}, "
            f"checks={json.dumps(facts.get('checks'), sort_keys=True)}")


def watch(instruction: dict, api: MachinesApi, *, clock=time.monotonic, sleep=time.sleep,
          now=time.time) -> dict[str, object]:
    """Update and observe readiness; hold a migrated schema, otherwise restore.

    Returns the verdict; never raises for a Fly failure. The previous
    configuration comes from the live Machine immediately before the update,
    so the rollback restores exactly what ran.
    """
    machine_id, image = str(instruction["machine_id"]), str(instruction["image"])
    digest, previous = str(instruction["image_digest"]), str(instruction["previous_digest"])
    # Environment that moves with the image, such as the check-cell pin
    # (worker_release.check_cell_env); the rollback restores the old one.
    moved = instruction.get("env") if isinstance(instruction.get("env"), dict) else {}
    guest = instruction.get("guest") if isinstance(instruction.get("guest"), dict) else {}
    timeout = float(instruction.get("timeout_seconds") or WATCH_TIMEOUT_SECONDS)
    applied = instruction.get("applied_schema_versions") or []
    last_facts: dict = {}

    def observe() -> dict | None:
        nonlocal last_facts
        try:
            last_facts = machine_facts(api.call("GET", f"/machines/{machine_id}"))
            return last_facts
        except RuntimeError:
            return None

    def await_health(expected: str, issued_at: float, start: dict | None = None, *, guest=None) -> dict | None:
        """Health on ``expected``; with ``start``, also start a Machine left stopped.

        Fly leaves an updated Machine stopped when it was not started before
        the update, as the crash-looping candidate was not (2026-10-12). Two
        observations in a row avoid starting one mid-update; ``start`` records
        the attempt, and a refused start ends the wait at once.
        """
        deadline = clock() + timeout
        stopped_seen = False
        while True:
            facts = observe()
            if facts is not None:
                if facts["state"] == "destroyed":
                    return None
                if _healthy(facts, expected, issued_at, guest):
                    return facts
                stopped = facts["digest"] == expected and facts["state"] in ("stopped", "created")
                if start is not None and not start and stopped and stopped_seen:
                    start["issued_at"] = now()
                    try:
                        api.call("POST", f"/machines/{machine_id}/start")
                    except RuntimeError as exc:
                        start["error"] = str(exc)
                        return None
                stopped_seen = stopped
            if clock() >= deadline:
                return None
            sleep(WATCH_POLL_SECONDS)

    verdict: dict[str, object] = {"candidate": instruction.get("candidate"),
                                  "image_digest": digest, "machine_id": machine_id}
    before = observe()
    if before is None or before["digest"] != previous or before["state"] != "started":
        return {**verdict, "outcome": "aborted", "detail": "machine_changed_before_update",
                "rollback": {"taken": False}}
    # Restore by digest, never by the tag the configuration names: a tag can
    # move, the digest that ran cannot.
    config = {**before["config"], "image": before["image"]}
    issued_at = now()
    try:
        api.call("POST", f"/machines/{machine_id}", {"config": {
            **config, "image": image,
            **({"guest": {**(config.get("guest") or {}), **guest}} if guest else {}),
            **({"env": {**(config.get("env") or {}), **moved}} if moved else {})}})
    except RuntimeError as exc:
        return {**verdict, "outcome": "aborted", "detail": f"update refused: {exc}",
                "rollback": {"taken": False}}
    verdict["issued_at"] = issued_at
    candidate_start: dict[str, object] = {}
    healthy = await_health(digest, issued_at, candidate_start if applied else None, guest=guest)
    if healthy is not None:
        return {**verdict, "outcome": "healthy", "checks": healthy["checks"],
                "healthy_at": now(), "rollback": {"taken": False}}
    if applied:
        detail = _held_detail(digest, applied, last_facts)
        if "error" in candidate_start:
            detail += f"; candidate start refused: {candidate_start['error']}"
        return {**verdict, "outcome": "held", "detail": detail,
                "applied_schema_versions": applied,
                "observed": {key: last_facts.get(key) for key in ("digest", "state", "checks")},
                "started": candidate_start, "rollback": {"taken": False}}
    rollback = {"taken": True, "image_digest": previous, "issued_at": now()}
    try:
        api.call("POST", f"/machines/{machine_id}", {"config": config})
    except RuntimeError as exc:
        return {**verdict, "outcome": "rollback_failed", "detail": f"restore refused: {exc}",
                "rollback": {**rollback, "status": "failed"}}
    start: dict[str, object] = {}
    restored = await_health(previous, rollback["issued_at"], start)
    if start:
        rollback["started"] = start
    if restored is None:
        detail = ("the restored Machine stayed stopped: start refused: " + str(start["error"])
                  if "error" in start else "readiness not observed on the previous image")
        return {**verdict, "outcome": "rollback_failed", "detail": detail,
                "rollback": {**rollback, "status": "failed"}}
    return {**verdict, "outcome": "restored", "detail": "readiness not observed within the window",
            "rollback": {**rollback, "status": "restored", "checks": restored["checks"]}}


def main(argv: list[str] | None = None, *, environ=os.environ, stdout=sys.stdout) -> int:
    """``python3 -m agentos.core_release watch`` inside the watcher Machine."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv != ["watch"]:
        print("usage: python3 -m agentos.core_release watch", file=sys.stderr)
        return 64
    try:
        instruction = json.loads(environ[INSTRUCTION_VAR])
        api = MachinesApi(app=str(instruction["app"]), token=environ.get("FLY_API_TOKEN", ""))
    except (KeyError, ValueError, TypeError):
        print("core release instruction or token is missing", file=sys.stderr)
        return 64
    verdict = watch(instruction, api)
    own_app, own_id = environ.get("FLY_APP_NAME"), environ.get("FLY_MACHINE_ID")
    if own_app and own_id:
        try:
            MachinesApi(app=own_app, token=environ["FLY_API_TOKEN"]).call(
                "POST", f"/machines/{own_id}/metadata/{VERDICT_KEY}",
                {"value": json.dumps(verdict, sort_keys=True)})
        except RuntimeError as exc:
            verdict["metadata_error"] = str(exc)
    print(json.dumps({"core_release": verdict}, sort_keys=True), file=stdout, flush=True)
    return EXIT_CODES[str(verdict["outcome"])]


class CoreReleaser(Deployer):
    """The core's deploy driver: observe, gate, build, hand off, finalize."""

    def __init__(self, config, *, http=None, build_stamp_path: Path = BUILD_STAMP, **kwargs):
        super().__init__(config, **kwargs)
        self._http = http
        self._build_stamp_path = build_stamp_path
        self.gate_app = self.gate_region = ""
        #: Where waiting status lines go; the deploy child's stdout by default.
        self.status_stream = None

    @property
    def gate_lock_wait_seconds(self) -> float:
        """The release takes its turn behind a running merge gate at every step."""
        return MERGE_GATE_RELEASE_WAIT_SECONDS

    # The core never restarts its own serve from the deploy driver.
    def _deploy_target(self) -> str:
        return FLY_CORE_TARGET

    def stop_owner(self, pid):
        raise DeployError("the core's deploy driver never stops its own serve")

    def start_service(self):
        raise DeployError("the core's deploy driver never starts its own serve")

    def terminate_candidate(self, process):
        self.stop_owner(None)

    def terminate_portless_serve(self, process):
        self.stop_owner(None)

    def _machines_api(self, app: str, token: str) -> MachinesApi:
        return MachinesApi(app=app, token=token, http=self._http)

    @property
    def pending_file(self) -> Path:
        return self.config.state_root / PENDING_NAME

    def observe(self) -> dict[str, object]:
        if not core_auto_release_enabled(self.config.state_root):
            return {"status": "skipped", "reason": "core_auto_release_disabled"}
        slug = os.environ.get(REPOSITORY_VAR, "").strip()
        if not _SLUG.fullmatch(slug) or ".." in slug:
            return {"status": "skipped", "reason": "release_repository_unconfigured",
                    "detail": f"{REPOSITORY_VAR} must name the GitHub slug the core is built from"}
        # The watcher lives in the gate app: the same posture the gate uses.
        self.gate_app = os.environ.get(FLY_GATE_APP_VAR, "").strip()
        self.gate_region = os.environ.get(FLY_GATE_REGION_VAR, "").strip()
        if not (self.gate_app and self.gate_region):
            return {"status": "skipped", "reason": "release_watcher_app_unconfigured",
                    "detail": f"{FLY_GATE_APP_VAR} and {FLY_GATE_REGION_VAR} select the watcher app"}
        stamp = build_stamp(self._build_stamp_path)
        if not stamp:
            raise DeployError("core build stamp is unavailable; this image cannot attest its commit")
        pending = self._pending()
        if pending is not None:
            result = self._finalize(pending, stamp)
        else:
            self._bootstrap(slug, stamp)
            result = super().observe()
        if result.get("status") in {"unchanged", "deployed"}:
            self._clear_idle_hold()
        elif result.get("reason") == "candidate_gate_failed":
            self._end_gated_drain()
        if result.get("status") in {"unchanged", "deployed"} or result.get("retry") == "new_commit":
            self._clear_release_pin()
        return result

    def _release_candidate(self, tip: str) -> str:
        """The pinned commit while it can still be released, else the tip of main."""
        data = self._attestation()
        pin = data.get(RELEASE_PIN_KEY)
        if pin is None:
            return tip
        if self._pin_holds(pin, tip, (data.get("fly_core") or {}).get("deployed_commit")):
            return pin["commit"]
        data.pop(RELEASE_PIN_KEY)
        self._write_attestation(data)
        return tip

    def _pin_holds(self, pin, tip: str, deployed) -> bool:
        if (not isinstance(pin, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(pin.get("commit")))
                or not isinstance(pin.get("since"), (int, float)) or deployed in (pin["commit"], tip)
                or not 0 <= time.time() - pin["since"] < IDLE_HOLD_MAX_SECONDS):
            return False
        # The pin is on main, after what the core runs and no later than the tip.
        return all(self.git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0
                   for older, newer in ((deployed or "HEAD", pin["commit"]), (pin["commit"], tip)))

    def _pin_release(self, candidate: str) -> None:
        data = self._attestation()
        pin = data.get(RELEASE_PIN_KEY)
        if not isinstance(pin, dict) or pin.get("commit") != candidate:
            data[RELEASE_PIN_KEY] = {"commit": candidate, "since": time.time()}
            self._write_attestation(data)

    def _clear_release_pin(self) -> None:
        data = self._attestation()
        if data.pop(RELEASE_PIN_KEY, None) is not None:
            self._write_attestation(data)

    def _clear_idle_hold(self):
        data = self._attestation()
        if data.pop(IDLE_HOLD_KEY, None) is not None:
            self._write_attestation(data)

    def _end_gated_drain(self):
        """A red candidate ends the drain but not the clock: the same core
        stays deployed, and clearing the hold restarted the six-hour cap
        (2026-11-07: one smoke flake at 16:13Z moved the cap from 16:49Z
        to 22:37Z with 64 commits waiting)."""
        data = self._attestation()
        hold = data.get(IDLE_HOLD_KEY)
        if isinstance(hold, dict) and hold.pop("gated_commit", None) is not None:
            self._write_attestation(data)

    def _record_candidate_failure(self, candidate, error):
        super()._record_candidate_failure(candidate, error)
        self._end_gated_drain()
        self._clear_release_pin()

    def _assurance_floor(self, previous, candidate):
        """The committed floor comparison, then the protected copy's verdict.

        The floor check still reads committed literals only. The verdict comes
        from the owner's protected catalog, cases and expectations run against
        the exact candidate under verification containment
        (``assurance_suite.run_protected``), never from the candidate's own
        tests. Either refusal holds the release before anything is built.
        """
        report, deferred = super()._assurance_floor(previous, candidate)
        if deferred is not None:
            return report, deferred
        from . import worker_release
        from .runner.worker_contract import check_image_findings
        if not worker_release.enabled(self.config.state_root):
            findings = check_image_findings(
                candidate, os.environ.get(worker_release.CHECK_IMAGE_ENV, "").strip(), self._source_at)
            if findings:
                return report, {"status": "deferred", "reason": "check_image_stale",
                                "commit": candidate, "detail": "; ".join(findings), "retry": "next_tick"}
        protected = self._protected_assurance(candidate)
        report = {**report, "ok": report["ok"] is True and protected["ok"] is True, "protected": protected}
        record = protected["protected"]
        if report["ok"]:
            self._protected_enforced(record)
            self._pin_release(candidate)
            return report, None
        if not self._protected_enforced(record):
            return {**report, "protected_advisory": True}, None
        failed = record["status"] == "failed"
        return report, {
            "status": "deferred", "commit": candidate, "assurance": report,
            "reason": "assurance_protected_failed" if failed else "assurance_protected_unavailable",
            "protected": {key: record.get(key) for key in (
                "status", "suite_id", "digest", "candidate_commit", "mismatches", "error")},
            "retry": "new_commit" if failed else "protected_assurance"}

    def _protected_enforced(self, record: dict) -> bool:
        """Whether a protected verdict that did not pass holds the release.

        The protected verifier shipped unable to pass its own catalog
        (2026-11-09: 0 of 25 scenarios on the real copy), and a held release
        could not deliver its fix. So the first passed verdict on this core
        turns enforcement on for good; until then the verdict is recorded in
        the release evidence (``protected_advisory``) but does not hold.
        """
        path = self.config.state_root / "verification-evidence" / "assurance" / PROTECTED_ENFORCED_NAME
        if record["status"] == "passed" and not path.exists():
            _write_json(path, {**{key: record.get(key) for key in ("suite_id", "digest", "candidate_commit")},
                               "enforced_at": time.time()})
        return path.exists()

    def _protected_assurance(self, candidate: str) -> dict:
        """The protected verdict, reused only for this exact candidate and copy.

        A passed or failed verdict is kept per candidate, so a release held by
        running work does not rerun every case each tick; an unavailable one
        is retried.
        """
        path = self.config.state_root / "verification-evidence" / "assurance" / f"{candidate}.json"
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        data = self._attestation()
        data[ASSURANCE_HOLD_KEY] = {"commit": candidate, "since": time.time()}
        self._write_attestation(data)
        # A fresh check runs for half an hour; a reused verdict returns at once.
        waiting = {"status": "waiting", "reason": "assurance_protected_running", "commit": candidate}
        try:
            with reporting_wait(waiting, stream=self.status_stream,
                                first_after=0.0 if cached is None else WAIT_REPORT_SECONDS):
                verdict = assurance_suite.run_protected(
                    self.config.repo, candidate, state_root=self.config.state_root,
                    work_root=self.config.state_root, reuse=cached)
        finally:
            data = self._attestation()
            data.pop(ASSURANCE_HOLD_KEY, None)
            self._write_attestation(data)
        record = verdict["protected"]
        if record["status"] in ("passed", "failed") and not record.get("reused"):
            _write_json(path, verdict)
        return verdict

    def _planning_deferral(self, previous, candidate, fly_core, phase):
        """Hold the release while work runs, bounded by IDLE_HOLD_MAX_SECONDS."""
        if not fly_core:
            return super()._planning_deferral(previous, candidate, fly_core, phase)
        from .storage import deploy_state
        if not deploy_state.selected():
            return None
        work = deploy_state.busy(self.config.state_root)
        data = self._attestation()
        hold = data.get(IDLE_HOLD_KEY)
        if not work:
            if hold is not None and not release_drain(self.config.state_root)["active"]:
                data.pop(IDLE_HOLD_KEY)
                self._write_attestation(data)
            return None
        # The clock runs while the same core stays deployed: with a new
        # commit per landing, a per-commit clock held releases for good
        # (2026-10-30, main ahead of the core for hours).
        kept = isinstance(hold, dict) and hold.get("deployed") == previous
        if not kept or hold.get("commit") != candidate:
            hold = {**(hold if kept else {}), "commit": candidate, "deployed": previous,
                    "since": float(hold.get("since") or 0) if kept else time.time()}
            data[IDLE_HOLD_KEY] = hold
            self._write_attestation(data)
        if phase == "during" and hold.get("gated_commit") != candidate:
            hold["gated_commit"] = candidate
            self._write_attestation(data)
        held = time.time() - float(hold["since"])
        if held >= IDLE_HOLD_MAX_SECONDS:
            return None  # the cap passed: release; the record clears once idle
        drain_after = policy_mod.PolicyStore(policy_mod.policy_path(self.config.state_root)).get_int(DRAIN_KEY)
        if phase == "before" and 0 < drain_after <= held:
            # A busy drain never goes idle, so the gate never ran and the Brain's
            # hold, which needs a gated commit, never started (2026-11-07: six
            # hours behind main). Past the threshold, gate while work runs; a
            # passing gate marks the hold gated at "during".
            return None
        return {"status": "deferred", "reason": "work_active", "commit": candidate,
                "work": work[:10], "held_seconds": int(time.time() - float(hold["since"])),
                "hold_max_seconds": IDLE_HOLD_MAX_SECONDS, "retry": "work_idle"}

    def _release_interval_deferral(self, candidate: str, released: dict) -> dict | None:
        """A merge inside the window joins the next release: one restart per batch.

        Every release restarts the core and interrupts its running work, so
        a run of merges a few minutes apart (2026-10-27: six in an afternoon)
        restarted it six times. The window counts from the last successful
        release; once it elapses the tick releases whatever origin/main holds.
        """
        proved_at = released.get("proved_at")
        if not isinstance(proved_at, (int, float)) or isinstance(proved_at, bool):
            return None
        interval = policy_mod.PolicyStore(
            policy_mod.policy_path(self.config.state_root)).get_int(INTERVAL_KEY)
        elapsed = time.time() - float(proved_at)
        if interval <= 0 or elapsed >= interval:
            return None
        return {"status": "deferred", "reason": "release_interval", "commit": candidate,
                "released_at": float(proved_at), "interval_seconds": interval,
                "retry_after_seconds": int(interval - elapsed), "retry": "interval_elapsed"}

    # -- checkout and attestation bootstrap --------------------------------

    def _bootstrap(self, slug: str, stamp: dict[str, str]) -> None:
        """A detached deploy checkout of this image's own commit, attested."""
        checkout, source = self.config.repo, self.config.state_root / SOURCE_NAME
        url = f"https://github.com/{slug}.git"
        if not (checkout / ".git").exists():
            if not (source / ".git").exists():
                self.git("clone", "--quiet", url, str(source), cwd=self.config.state_root)
            self.git("fetch", "--quiet", self.config.remote, self.config.branch, cwd=source)
            self.git("worktree", "add", "--quiet", "--detach", str(checkout), stamp["commit"],
                     cwd=source)
            common = self._output("rev-parse", "--path-format=absolute", "--git-common-dir",
                                  cwd=source)
            self._write_attestation({
                "schema": ATTESTATION_SCHEMA, "deployed_commit": stamp["commit"],
                "checkout": str(checkout), "source_repository": str(source),
                "git_common_dir": str(Path(common).resolve()),
                "remote": {"name": self.config.remote, "url": url}, "initialized": True})
        data = self._attestation()
        release = data.get("fly_core") if isinstance(data.get("fly_core"), dict) else {}
        if data["deployed_commit"] != stamp["commit"]:
            # Another release path (the Mac operator script) moved the core:
            # follow the running image, never the stale checkout.
            self.git("fetch", "--quiet", self.config.remote, self.config.branch)
            self.git("reset", "--hard", stamp["commit"])
            if self._output("rev-parse", "HEAD") != stamp["commit"]:
                raise DeployError("deploy checkout could not follow the running build stamp")
            self.record(stamp["commit"])
            data = self._attestation()
        if release.get("deployed_commit") != stamp["commit"]:
            token = self._fly_core_token()
            machine = self._fly_core_machine(token, FLY_CORE_APP)
            data["fly_core"] = {
                "deployed_commit": stamp["commit"], "image_digest": machine["digest"],
                "image": machine["image"], "machine_id": machine["id"],
                "volume": machine["volume"], "seeded_from": "build_stamp",
                "proved_at": time.time()}
            self._write_attestation(data)

    # -- release hand-off --------------------------------------------------

    def _release_fly_core(self, previous, candidate, released, gate_receipt, fast_path):
        """Build the candidate image, then hand the Machine update to a watcher."""
        token = self._fly_core_token()
        stage, tree = self._fly_core_snapshot(candidate)
        try:
            normalize_snapshot_modes(stage)
            # Retries ran beside the protected check and the gate. From the worker
            # moves through the hand-off, the deploy lock is exclusive: each retry
            # in flight commits first, and a new one is refused until the restarted
            # core finalizes (the pending marker refuses it after this tick).
            with self._activation(candidate, deploy_mod.ACTIVATION_LOCK_WAIT_SECONDS) as deferred:
                if deferred is not None:
                    return deferred
                waiting = self._check_worker_images(stage, candidate=candidate,
                                                    deployed=released.get("deployed_commit") or previous,
                                                    token=token)
                if waiting is not None:
                    return waiting
                settings = {**self._fly_core_settings(stage), "guest": _core_guest(stage)}
                machine = self._fly_core_machine(token, settings["app"])
                try:
                    digest, image = self._build_image(stage, candidate, tree, settings, token)
                except ImageBuildFailed as exc:
                    deferral = self._image_build_deferral(candidate, exc)
                    if deferral is None:
                        raise DeployError(
                            f"{exc} (parked after {IMAGE_BUILD_PARK_AFTER} failed builds)") from None
                    return deferral
                self._clear_image_build_failures()
                with self._timed_phase("image_smoke"):
                    # The release binds the digest the registry resolved for the
                    # smoke run: the bytes that passed are the bytes that ship.
                    digest, image = self._smoke_image(token, candidate, image, digest)
                # Wait for a running merge gate before publishing the release, so its
                # merge can finish first; hold the gate lock through the hand-off so
                # no new gate starts on a Machine about to restart.
                # The merge hand-off lock comes first: a merge holds it from its
                # gate through its push, so the restart never falls in between.
                held = contextlib.ExitStack()
                try:
                    with self._timed_phase("merge_gate_wait"):
                        held.enter_context(deploy_mod.merge_handoff(
                            self.config.state_root, exclusive=True,
                            wait_seconds=MERGE_GATE_RELEASE_WAIT_SECONDS))
                        held.enter_context(deploy_mod.deployment_transaction(
                            self.config, gate=True, wait_seconds=MERGE_GATE_RELEASE_WAIT_SECONDS))
                except deploy_mod.FlyGateUnavailable:
                    held.close()
                    return {"status": "deferred", "reason": "merge_gate_running", "commit": candidate}
                with held:
                    return self._hand_off(candidate, tree, image, digest, machine, settings, token,
                                          released, previous, gate_receipt, fast_path)
        except DeployError as exc:
            # Park the candidate: a build or hand-off that failed once would
            # otherwise be rebuilt every tick.
            self._record_candidate_failure(candidate, exc)
            raise
        finally:
            self._reclaim_worktree(stage, added=True)

    def _hand_off(self, candidate, tree, image, digest, machine, settings, token,
                  released, previous, gate_receipt, fast_path):
        """Publish the release, check deliveries, and start the watcher."""
        from . import worker_release
        try:
            moved = self._moved_env(candidate)
        except Exception as exc:
            return worker_release.check_image_deferral(candidate, exc)
        gate = gate_receipt.get("result") if isinstance(gate_receipt, dict) else None
        pending = {
            "schema": "agentos.core-release-pending.v1", "app": settings["app"],
            "machine_id": machine["id"], "volume": machine["volume"],
            "candidate": candidate, "tree": tree, "image": image, "image_digest": digest,
            "previous_commit": released.get("deployed_commit") or previous,
            "previous_digest": machine["digest"], "timeout_seconds": WATCH_TIMEOUT_SECONDS,
            "issued_at": time.time(), "watcher_app": self.gate_app,
            "watcher_machine_id": None, "gate": gate, "fast_path": fast_path, "guest": settings.get("guest", {}),
            **({"env": moved} if moved else {})}
        # Publish the release before the last delivery check: a delivery
        # that starts after the check waits on this marker
        # (deploy.await_core_release) instead of being cut off.
        self._write_pending(pending)
        with self._timed_phase("drain_wait"):
            deferred = deploy_mod.delivery_deferral(self.config.state_root, candidate)
        if deferred is not None:
            self.pending_file.unlink(missing_ok=True)
            return deferred
        # Recheck work once the marker is up: a planning job or Build that
        # started during the image build would otherwise be cut by the restart.
        deferred = self._planning_deferral(previous, candidate, True, "hand_off")
        if deferred is not None:
            self.pending_file.unlink(missing_ok=True)
            return deferred
        # The candidate's serve refuses any schema but its own, and the
        # update restarts the core on it: apply its pending versions first,
        # as the local deploy does (2026-11-03: a new version crash-looped
        # the core until the watcher restored the previous image).
        migration = self.migrate_candidate_schema(candidate)
        if migration is not None:
            self.pending_file.unlink(missing_ok=True)
            return migration
        from .storage.schema import expected_versions
        running_versions = {version for version, _digest in expected_versions()}
        pending["applied_schema_versions"] = sorted(
            set(self._migrated_schema_versions) - running_versions)
        self._write_pending(pending)
        try:
            with self._timed_phase("serve_startup_proof"):
                self._prove_candidate_serve(candidate, token)
            with self._timed_phase("activation"):
                pending["watcher_machine_id"] = self._launch_watcher(token, machine, pending)
        except DeployError:
            # Nothing was handed off: no release is pending.
            self.pending_file.unlink(missing_ok=True)
            raise
        self._write_pending(pending)
        return {"status": "releasing", "target": FLY_CORE_TARGET, "commit": candidate,
                "image_digest": digest, "machine_id": machine["id"],
                "watcher_app": self.gate_app,
                "watcher_machine_id": pending["watcher_machine_id"]}

    def _prove_candidate_serve(self, candidate, token):
        """Bind the migrated candidate's listener before handing off the core."""
        parent = self.config.state_root / "deploy-candidates"
        parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=f"{candidate[:12]}-serve-", dir=parent))
        stage.rmdir()
        added = False
        output, reason = "", "missing proof line"
        try:
            self.git("worktree", "add", "--quiet", "--detach", str(stage), candidate)
            added = True
            env = core_supervisor.child_environment(
                core_supervisor.make_plan(self.config.state_root), "serve")
            process = self._popen(
                [str(self.config.python), "-B", "-m", "agentos", "serve",
                 "--startup-proof", "--port", "0"], cwd=str(stage), env=env,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True)
            try:
                output, _ = process.communicate(timeout=core_supervisor.SERVE_READINESS_TIMEOUT_SECONDS)
                reason = f"exited {process.returncode}"
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                output, _ = process.communicate()
                reason = f"timed out after {core_supervisor.SERVE_READINESS_TIMEOUT_SECONDS:g}s"
            else:
                proof = _serve_proof_line(output)
                if process.returncode == 0 and proof is not None:
                    return proof
                if process.returncode == 0:
                    reason = "missing proof line"
        except (OSError, subprocess.SubprocessError, DeployError) as exc:
            reason = str(exc)
        finally:
            self._reclaim_worktree(stage, added=added)
        tail = _output_tail(subprocess.CompletedProcess([], 1, output, reason), token)
        raise DeployError("core serve refused: serve_startup_failed " + tail)

    def _check_worker_images(self, stage, *, candidate=None, deployed=None, token=None):
        """Refuse a candidate whose Fly worker programs need names the pinned
        worker images lack: a release rebuilds only the core (2026-10-30).
        With deploy.core_release_worker_images on, rebuild and repin the
        workers instead (agentos/worker_release.py); a deferral waits."""
        from .runner.remote import HostConfigError, load_hosts
        from .runner.worker_contract import worker_findings
        from . import worker_release
        try:
            hosts = load_hosts(self.config.state_root)
        except HostConfigError as exc:
            raise DeployError(f"worker images unchecked: hosts.json invalid ({exc.code})") from None
        findings = worker_findings(stage, hosts, self._source_at)
        if candidate is not None and worker_release.enabled(self.config.state_root):
            return worker_release.refresh(self, stage, hosts, findings, candidate=candidate,
                                          deployed=deployed, token=token)
        if findings:
            raise DeployError("worker image refused: " + "; ".join(findings)[:800]
                              + "; rebuild the worker image and repin hosts.json"
                              " (docs/OPERATIONS.md, Fly engine workers)")

    def _moved_env(self, candidate):
        from . import worker_release
        return worker_release.check_cell_env(self, candidate)

    def _source_at(self, commit, path):
        """A file's text at ``commit`` in the deploy checkout; None when absent."""
        if self.git("cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode != 0:
            raise LookupError(commit)
        shown = self.git("show", f"{commit}:{path}", check=False)
        return shown.stdout if shown.returncode == 0 else None

    def _flyctl_env(self, token):
        """flyctl's environment: the token and a private HOME, no AGENTOS_ name."""
        home = self.config.state_root / "fly-home"
        home.mkdir(mode=0o700, exist_ok=True)
        env = {name: value for name, value in os.environ.items()
               if not name.startswith("AGENTOS_") and name != "FLY_API_TOKEN"}
        env.update(FLY_API_TOKEN=token, FLY_NO_UPDATE_CHECK="1", HOME=str(home))
        return env

    def _build_image(self, stage, candidate, tree, settings, token):
        """Remote builder image of the snapshot, bound to its pushed digest."""
        env = self._flyctl_env(token)
        argv = ["flyctl", "deploy", "--app", settings["app"], "--config", FLY_CORE_CONFIG,
                "--build-only", "--push", "--yes", "--image-label", f"deploy-{candidate[:12]}",
                "--build-arg", f"AGENTOS_BUILD_COMMIT={candidate}",
                "--build-arg", f"AGENTOS_BUILD_TREE={tree}"]
        try:
            with self._timed_phase("image_build_push"):
                built = self._run(argv, cwd=str(stage), text=True, capture_output=True,
                                  check=False, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeployError(
                f"fly-core image build could not run: {type(exc).__name__}") from None
        if built.returncode != 0:
            raise ImageBuildFailed(f"fly-core image build exited {built.returncode}: "
                                   + _output_tail(built, token))
        self._require_clean_snapshot(stage, candidate)
        match = _BUILT_IMAGE.search((built.stdout or "") + (built.stderr or ""))
        if match is None:
            raise DeployError("fly-core image digest is unavailable")
        digest = match.group(1)
        return digest, f"registry.fly.io/{settings['app']}@{digest}"

    def _image_build_deferral(self, candidate: str, error: ImageBuildFailed) -> dict | None:
        """Count the failed build; the deferral that retries it next tick, or
        None once IMAGE_BUILD_PARK_AFTER ticks failed in a row."""
        data = self._attestation()
        prior = data.get(IMAGE_BUILD_FAILURES_KEY)
        count = 1 + (int(prior.get("count") or 0)
                     if isinstance(prior, dict) and prior.get("commit") == candidate else 0)
        if count >= IMAGE_BUILD_PARK_AFTER:
            data.pop(IMAGE_BUILD_FAILURES_KEY, None)
            self._write_attestation(data)
            return None
        data[IMAGE_BUILD_FAILURES_KEY] = {"commit": candidate, "count": count,
                                          "detail": str(error), "failed_at": time.time()}
        self._write_attestation(data)
        return {"status": "deferred", "reason": "image_build_failed", "commit": candidate,
                "detail": str(error), "failed_builds": count,
                "park_after": IMAGE_BUILD_PARK_AFTER, "retry": "next_tick"}

    def _clear_image_build_failures(self) -> None:
        data = self._attestation()
        if IMAGE_BUILD_FAILURES_KEY in data:
            data.pop(IMAGE_BUILD_FAILURES_KEY)
            self._write_attestation(data)

    def _create_smoke_machine(self, api: MachinesApi, candidate: str, image: str,
                              spec: SmokeSpec = CORE_SMOKE) -> dict:
        """Create the smoke Machine, waiting bounded for the registry to serve the image.

        Only a manifest the registry does not know yet is retried; any other
        refusal parks the candidate at once.
        """
        config = {"image": image, "init": {"cmd": list(spec.cmd)},
                  "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 512},
                  "auto_destroy": False, "restart": {"policy": "no"},
                  "metadata": {"agentos_core_release_smoke": candidate},
                  **({"env": dict(spec.env)} if spec.env else {})}
        deadline = self._monotonic() + spec.resolve_seconds
        attempts = 0
        while True:
            attempts += 1
            try:
                created = api.call("POST", "/machines", {
                    "name": f"core-smoke-{candidate[:12]}-{int(time.time())}",
                    "region": self.gate_region, "config": config})
            except RuntimeError as exc:
                if not image_unresolvable(str(exc)):
                    raise DeployError(f"{spec.label} image smoke could not start: {exc}") from None
                if self._monotonic() >= deadline:
                    raise ImageUnresolvable(
                        f"{spec.label} image unresolvable: {spec.code}_unresolvable (the registry "
                        f"did not serve {image} within {spec.resolve_seconds:.0f}s "
                        f"over {attempts} attempts): {exc}") from None
                self._sleep(IMAGE_RESOLVE_POLL_SECONDS)
                continue
            return created if isinstance(created, dict) else {}

    def _smoke_image(self, token: str, candidate: str, image: str,
                     digest: str, spec: SmokeSpec = CORE_SMOKE) -> tuple[str, str]:
        """Run the built image once in the gate app; refuse it unless it imports.

        Returns the digest and image reference the registry resolved for the
        run, so the release binds exactly the bytes that passed; the built
        digest when the Machine reports none.
        """
        api = self._machines_api(self.gate_app, token)
        created = self._create_smoke_machine(api, candidate, image, spec)
        machine_id = created.get("id")
        if not isinstance(machine_id, str) or not _MACHINE_ID.fullmatch(machine_id):
            raise DeployError(f"{spec.label} image smoke Machine id is unknown")
        resolved = Deployer._fly_core_facts(created)
        if resolved["digest"] is not None:
            digest, image = str(resolved["digest"]), str(resolved["image"])
        try:
            deadline = self._monotonic() + SMOKE_TIMEOUT_SECONDS
            while True:
                try:
                    observed = api.call("GET", f"/machines/{machine_id}")
                except RuntimeError:
                    observed = None
                if isinstance(observed, dict) and observed.get("state") in ("stopped", "destroyed"):
                    code = exit_code(observed)
                    break
                if self._monotonic() >= deadline:
                    raise DeployError(f"{spec.label} image refused: {spec.code}_smoke_timeout")
                self._sleep(WATCH_POLL_SECONDS)
            if code != 0:
                raise DeployError(
                    f"{spec.label} image refused: {spec.code}_import_failed (the agentos user "
                    f"could not import {spec.imports}; exit {code})")
        finally:
            try:
                api.call("DELETE", f"/machines/{machine_id}?force=true",
                         allowed_statuses=frozenset({404}))
            except RuntimeError:
                pass  # the sweep of the gate app reclaims it later
        return digest, image

    def _launch_watcher(self, token: str, machine: dict, pending: dict) -> str:
        """One watcher Machine in the gate app, running the deployed image."""
        instruction = {key: pending[key] for key in (
            "app", "machine_id", "candidate", "image", "image_digest", "previous_digest",
            "timeout_seconds", "applied_schema_versions", "guest")}
        # The check-cell pin moves with the core image; without it here the
        # watcher kept the 2026-10-19 cell image through every release.
        if pending.get("env"):
            instruction["env"] = pending["env"]
        config = {
            "image": machine["image"],
            "init": {"entrypoint": ["python3"], "cmd": ["-m", "agentos.core_release", "watch"]},
            "env": {"FLY_API_TOKEN": token,
                    INSTRUCTION_VAR: json.dumps(instruction, sort_keys=True)},
            "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 512},
            "auto_destroy": False, "restart": {"policy": "no"},
            "metadata": {"agentos_core_release": pending["candidate"]},
        }
        try:
            created = self._machines_api(self.gate_app, token).call(
                "POST", "/machines",
                {"name": f"core-release-{pending['candidate'][:12]}-{int(pending['issued_at'])}",
                 "region": self.gate_region, "config": config})
        except RuntimeError as exc:
            raise DeployError(f"fly-core release watcher could not start: {exc}") from None
        machine_id = created.get("id") if isinstance(created, dict) else None
        if not isinstance(machine_id, str) or not _MACHINE_ID.fullmatch(machine_id):
            raise DeployError("fly-core release watcher id is unknown")
        return machine_id

    # -- finalization after the restart ------------------------------------

    def _pending(self) -> dict | None:
        try:
            pending = json.loads(self.pending_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise DeployError(f"pending core release record is unreadable: {exc}") from exc
        if (not isinstance(pending, dict)
                or pending.get("schema") != "agentos.core-release-pending.v1"
                or not _COMMIT.fullmatch(str(pending.get("candidate")))
                or not _IMAGE_DIGEST.fullmatch(str(pending.get("image_digest")))
                or not isinstance(pending.get("issued_at"), (int, float))):
            raise DeployError("pending core release record is invalid")
        return pending

    def _write_pending(self, pending: dict) -> None:
        temporary = self.pending_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(pending, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, self.pending_file)

    def _watcher_report(self, token: str, pending: dict) -> dict[str, object]:
        """The watcher's verdict: metadata first, its exit code second."""
        watcher = pending.get("watcher_machine_id")
        report: dict[str, object] = {"watcher_machine_id": watcher, "state": None, "verdict": None}
        if not isinstance(watcher, str):
            report["state"] = "never_started"
            return report
        try:
            machine = self._machines_api(str(pending["watcher_app"]), token).call(
                "GET", f"/machines/{watcher}")
        except RuntimeError as exc:
            report["state"], report["detail"] = "unobservable", str(exc)
            return report
        report["state"] = machine.get("state")
        config = machine.get("config") if isinstance(machine.get("config"), dict) else {}
        metadata = config.get("metadata") if isinstance(config.get("metadata"), dict) else {}
        try:
            verdict = json.loads(metadata[VERDICT_KEY])
        except (KeyError, TypeError, ValueError):
            verdict = None
        if isinstance(verdict, dict) and verdict.get("outcome") in EXIT_CODES:
            report["verdict"] = verdict
            return report
        code = exit_code(machine)
        if code in _OUTCOMES:
            report["verdict"] = {"outcome": _OUTCOMES[code], "source": "exit_code"}
        return report

    def _finalize(self, pending: dict, stamp: dict[str, str]) -> dict[str, object]:
        candidate, digest = str(pending["candidate"]), str(pending["image_digest"])
        token = self._fly_core_token()
        report = self._watcher_report(token, pending)
        expiry = float(pending["issued_at"]) + 2 * float(
            pending.get("timeout_seconds") or WATCH_TIMEOUT_SECONDS) + WATCH_GRACE_SECONDS
        if (report["verdict"] is None and report["state"] in RUNNING_STATES
                and time.time() < expiry):
            return {"status": "releasing", "target": FLY_CORE_TARGET, "commit": candidate,
                    "image_digest": digest, "watcher_machine_id": report["watcher_machine_id"],
                    "watcher_state": report["state"]}
        try:
            core = machine_facts(self._machines_api(str(pending["app"]), token).call(
                "GET", f"/machines/{pending['machine_id']}"))
        except RuntimeError as exc:
            raise DeployError(f"fly-core Machine is unobservable while finalizing: {exc}") from None
        verdict = report["verdict"] or {"outcome": "unobserved", "watcher_state": report["state"],
                                        "detail": report.get("detail")}
        if verdict["outcome"] == "held":
            verdict = {**verdict, "rollback": {"taken": False},
                       "detail": verdict.get("detail") or _held_detail(
                           digest, pending.get("applied_schema_versions") or [], core)}
        if verdict["outcome"] == "restored" and not (
                core["state"] == "started" and core["digest"] == pending.get("previous_digest")):
            # A restore that left the Machine stopped is no rollback: page it as failed.
            verdict = {**verdict, "outcome": "rollback_failed", "watcher_outcome": "restored",
                       "detail": f"restored but the core Machine is {core['state']} "
                                 f"on {str(core['digest'])[:19]}"}
        runs_candidate = (core["digest"] == digest and core["state"] == "started"
                          and stamp["commit"] == candidate and _guest_matches(core, pending.get("guest")))
        healthy = verdict["outcome"] == "healthy" or (
            verdict["outcome"] == "unobserved" and runs_candidate)
        evidence = {
            "schema": "agentos.core-release.v1", "commit": candidate, "tree": pending.get("tree"),
            "image_digest": digest, "previous_commit": pending.get("previous_commit"),
            "previous_digest": pending.get("previous_digest"), "machine_id": core["id"],
            "issued_at": pending["issued_at"], "watcher": report, "verdict": verdict,
            # The gate result carries ``gate_scope.declarations_commit``: whose
            # release-check declarations judged this candidate.
            "gate": pending.get("gate"),
            "applied_schema_versions": pending.get("applied_schema_versions") or [],
            "observed": {"digest": core["digest"], "state": core["state"],
                         "checks": core["checks"], "build_stamp": stamp, "guest": core["config"].get("guest")},
            "rollback": verdict.get("rollback") or {"taken": False},
            "recorded_at": time.time()}
        if healthy and runs_candidate:
            evidence["status"] = "deployed"
            self._write_evidence(candidate, evidence)
            return self._record_release(pending, core, stamp, evidence, token)
        evidence["status"] = "failed"
        self._write_evidence(candidate, evidence)
        detail = (f"core release of {candidate[:12]} {verdict['outcome']}: "
                  f"{verdict.get('detail') or 'the core image or VM configuration does not match the candidate'}")
        if verdict["outcome"] == "held":
            detail = verdict["detail"]
        self._record_candidate_failure(candidate, DeployError(detail))
        if verdict["outcome"] in ("restored", "healthy", "aborted"):
            self._destroy_watcher(token, pending)
        self.pending_file.unlink(missing_ok=True)
        self.discard_candidate_stage(candidate)
        return {"status": "deferred", "reason": "core_release_failed", "commit": candidate,
                "outcome": verdict["outcome"], "detail": detail,
                "rollback": evidence["rollback"], "retry": "new_commit"}

    def _record_release(self, pending, core, stamp, evidence, token) -> dict[str, object]:
        candidate = str(pending["candidate"])
        self.git("fetch", "--quiet", self.config.remote, self.config.branch)
        self.git("reset", "--hard", candidate)
        if self._output("rev-parse", "HEAD") != candidate:
            raise DeployError("deploy checkout did not follow the released commit")
        self.record(candidate)
        self._record_fly_core({
            "deployed_commit": candidate, "image_digest": core["digest"], "image": core["image"],
            "machine_id": core["id"], "volume": core["volume"], "proved_at": time.time(),
            "watcher_machine_id": pending.get("watcher_machine_id")})
        self.pending_file.unlink(missing_ok=True)
        self._destroy_watcher(token, pending)
        self.discard_candidate_stage(candidate)
        health = {"status": "ready", "commit": stamp["commit"], "tree": stamp["tree"],
                  "source": "fly_checks", "checks": core["checks"], "observed_at": time.time(),
                  "target": FLY_CORE_TARGET, "image_digest": core["digest"],
                  "machine_id": core["id"]}
        deploy_receipts = self.record_deploy_receipts(
            str(pending.get("previous_commit") or candidate), candidate, health)
        remote_checkouts = self.sync_remote_checkouts(candidate)
        return self._deployed_result(
            {"target": FLY_CORE_TARGET, "commit": candidate, "image_digest": core["digest"],
             "machine_id": core["id"], "volume": core["volume"],
             "evidence": str(self._evidence_path(candidate))},
            {"result": pending.get("gate") or {"passed": True}}, bool(pending.get("fast_path")),
            {"drained": True}, deploy_receipts, remote_checkouts)

    def _destroy_watcher(self, token: str, pending: dict) -> None:
        watcher = pending.get("watcher_machine_id")
        if not isinstance(watcher, str):
            return
        try:
            self._machines_api(str(pending["watcher_app"]), token).call(
                "DELETE", f"/machines/{watcher}?force=true", allowed_statuses=frozenset({404}))
        except RuntimeError:
            pass  # the sweep of the gate app reclaims it later

    def _evidence_path(self, candidate: str) -> Path:
        return (self.config.state_root / "verification-evidence" / "deploy"
                / f"{candidate}.release.json")

    def _write_evidence(self, candidate: str, evidence: dict) -> None:
        _write_json(self._evidence_path(candidate), evidence)


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


if __name__ == "__main__":  # pragma: no cover - the watcher Machine's entrypoint
    sys.exit(main())
