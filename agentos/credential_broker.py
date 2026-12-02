"""Inactive local broker foundation; no service registration or live adapter.

The trusted launcher supplies the authority reader, provider and one private
fence root shared by every broker for that authority. Only Linux Unix peer
credentials authenticate requests. Distinct authority roots or distributed
placements are not qualified by this implementation.
"""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import socket
import stat
import struct
import sys

from .access_broker import AccessReceipt, Observation
from . import broker_protocol as wire


def _private(path, *, directory=False):
    path = Path(path)
    wire.require(path.is_absolute() and path == path.resolve())
    metadata = path.stat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    wire.require(kind(metadata.st_mode) and metadata.st_uid == os.getuid()
                 and stat.S_IMODE(metadata.st_mode) == (0o700 if directory else 0o600))
    if not directory:
        wire.require(metadata.st_nlink == 1)
    return path


def load_credential(path):
    """Read only a trusted launch path, never a path supplied by a request."""
    path = _private(path)
    _private(path.parent, directory=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        wire.require(stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid()
                     and stat.S_IMODE(metadata.st_mode) == 0o600
                     and metadata.st_nlink == 1 and metadata.st_size <= 4096)
        value = stream.read(4097)
    wire.require(0 < len(value) <= 4096 and b"\0" not in value)
    try:
        return value.decode("utf-8")
    except UnicodeError:
        raise wire.BrokerRefusal("broker.invalid_request") from None


def peer_uid(connection):
    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        raise wire.BrokerRefusal("broker.peer_refused")
    return struct.unpack("3i", connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]


def _restricted_process(pid, uid):
    try:
        status = dict(line.split(":", 1) for line in Path(
            f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
        uids = status["Uid"].split()
        return (len(uids) == 4 and all(int(value) == uid for value in uids)
                and status["NoNewPrivs"].strip() == "1"
                and all(int(status[key].strip(), 16) == 0
                        for key in ("CapEff", "CapPrm", "CapAmb")))
    except (OSError, ValueError, KeyError):
        return False


def _qualified_runtime():
    """Only the measured local, no-network cgroup-v2 profile is supported."""
    try:
        memory = int(Path("/sys/fs/cgroup/memory.max").read_text())
        pids = int(Path("/sys/fs/cgroup/pids.max").read_text())
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        return (0 < memory <= 512 * 1024**2 and 0 < pids <= 64
                and 0 < int(quota) <= int(period)
                and {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
                and _restricted_process(os.getpid(), os.getuid()))
    except (OSError, ValueError):
        return False


def _qualified_peer(connection, uid):
    try:
        pid, observed, _ = struct.unpack("3i", connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        cgroup = Path(f"/proc/{pid}/cgroup").read_text()
        return (pid > 0 and observed == uid and _restricted_process(pid, uid)
                and cgroup.startswith("0::/") and cgroup == Path("/proc/self/cgroup").read_text())
    except (OSError, ValueError):
        return False


def listener(path):
    """Create a fresh channel in a launcher-owned, non-peer-writable directory."""
    path = Path(path)
    wire.require(path.is_absolute() and path.parent == path.parent.resolve())
    parent = path.parent.stat()
    wire.require(parent.st_uid == os.getuid() and not parent.st_mode & 0o027
                 and not path.exists() and not path.is_symlink())
    result = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        result.bind(str(path))
        os.chmod(path, 0o660)
        result.listen(8)
        result.settimeout(0.2)
        return result
    except BaseException:
        result.close()
        raise


@contextmanager
def effect_fence(root, effect_id):
    root = _private(root, directory=True)
    wire.validate_effect_id(effect_id)
    name = effect_id.replace(":", "-") + ".lock"
    descriptor = os.open(root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        metadata = os.fstat(descriptor)
        wire.require(stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid()
                     and stat.S_IMODE(metadata.st_mode) == 0o600 and metadata.st_nlink == 1)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


class ProviderFailure(Exception):
    code = "access.provider_failure"


class CredentialBroker:
    """Trusted local adapter over AccessBroker; credentials never cross IPC."""

    def __init__(self, *, access, resolve_grant, approval_check, provider,
                 allowed_uid, principal, grant_id, fence_root):
        wire.require(type(allowed_uid) is int and allowed_uid > 0)
        self.access, self.resolve_grant = access, resolve_grant
        self.approval_check, self.provider = approval_check, provider
        self.allowed_uid, self.principal = allowed_uid, principal
        self.grant_id = grant_id
        self.fence_root = Path(fence_root)

    def _authority(self, grant):
        try:
            if self.resolve_grant(grant.id) != grant:
                return "broker.authority_unavailable"
            code = self.approval_check(grant)
            return code if code is None or code in wire.CODES else "broker.authority_unavailable"
        except Exception:
            return "broker.authority_unavailable"

    def _observe(self, grant):
        try:
            signal, result = self.provider.observe(grant)
            if Observation(signal) is Observation.FOUND:
                return Observation.FOUND, wire.safe_result(result, grant)
        except Exception:
            pass
        # An absent object may still be an in-flight request. No mutation
        # follows an earlier durable intent on this new boundary.
        return Observation.INCONCLUSIVE, None

    def _mutate(self, grant):
        try:
            return wire.safe_result(self.provider.mutate(grant), grant)
        except TimeoutError:
            raise TimeoutError() from None
        except Exception:
            raise ProviderFailure() from None

    @staticmethod
    def refused(code):
        return {"schema": wire.SCHEMA, "status": "refused", "code": code,
                "grant_id": None, "effect_id": None, "run_id": None, "result": None}

    def dispatch(self, value, *, uid):
        """The socket handler supplies uid from the kernel, never the body."""
        if uid != self.allowed_uid:
            return self.refused("broker.peer_refused")
        entered = False
        def failed(code):
            response = self.refused(code)
            if entered:
                response.update(status="unresolved", grant_id=grant.id,
                                effect_id=wire.effect_id(grant), run_id=grant.run_id)
            return response
        try:
            wire.validate_request(value)
            if value["grant_id"] != self.grant_id:
                return self.refused("broker.scope_refused")
            grant = self.resolve_grant(value["grant_id"])
            wire.canonical_grant(grant)
            wire.require(value["effect_id"] == wire.effect_id(grant))
            request = wire.access_request(value, self.principal)
            with effect_fence(self.fence_root, value["effect_id"]):
                prior = self.access.prior_grant(self.access._binding(grant))
                if prior is not None and prior.id != grant.id:
                    # A fresh expiry cannot reset the same external effect.
                    # Renewal/rebinding is deliberately not implemented here.
                    return self.refused("broker.effect_already_bound")
                refusal = (self.access._validate_binding(grant, request)
                           or self.access._validate_authority(grant, self._authority))
                if refusal:
                    receipt = AccessReceipt("refused", refusal, grant.id, grant.run_id)
                elif value["action"] == "observe":
                    entered = True
                    receipt = self.access.observe_only(
                        grant=grant, request=request, approval_check=self._authority,
                        observe=lambda: self._observe(grant))
                else:
                    entered = True
                    receipt = self.access.execute(
                        grant=grant, request=request, approval_check=self._authority,
                        mutate=lambda: self._mutate(grant), observe=lambda: self._observe(grant))
            result = wire.safe_result(receipt.result, grant) if (
                receipt.status == "success" and receipt.result is not None) else None
            response = {"schema": wire.SCHEMA, "status": receipt.status,
                        "code": receipt.code if receipt.code in wire.CODES else "broker.unavailable",
                        "grant_id": grant.id, "effect_id": wire.effect_id(grant),
                        "run_id": grant.run_id, "result": result}
            return wire.validate_response(response)
        except BlockingIOError:
            return failed("broker.unavailable" if entered else "broker.busy")
        except wire.BrokerRefusal:
            return failed("broker.result_invalid" if entered else "broker.invalid_request")
        except Exception:
            return failed("broker.unavailable")

    def serve(self, channel, *, stopped=lambda: False):
        wire.require(sys.platform == "linux" and hasattr(socket, "SO_PEERCRED")
                     and os.getuid() > 0 and os.getuid() != self.allowed_uid
                     and _qualified_runtime())
        _private(self.fence_root, directory=True)
        while not stopped():
            try:
                connection, _ = channel.accept()
            except socket.timeout:
                continue
            with connection:
                connection.settimeout(2)
                try:
                    uid = peer_uid(connection)
                    if uid != self.allowed_uid or not _qualified_peer(connection, self.allowed_uid):
                        response = self.refused("broker.peer_refused")
                    else:
                        response = self.dispatch(wire.receive(connection), uid=uid)
                    wire.send(connection, response)
                except (OSError, ValueError, TypeError, RecursionError):
                    # No exception text, request, provider object or credential
                    # is logged. Malformed/abandoned channels cannot call a provider.
                    continue
