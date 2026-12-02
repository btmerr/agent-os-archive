"""Private durable host files for enrollment; no implicit key replacement."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from .ids import canonical_json


def directory(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('governance.unsafe_host_directory')
    path.mkdir(mode=0o700,exist_ok=True)
    info = path.stat()
    if info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)&0o077:
        raise ValueError('governance.unsafe_host_directory')
    sync(path.parent)
    return path.resolve()


def sync(path):
    descriptor = os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read(path):
    descriptor = os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(descriptor,'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
                or stat.S_IMODE(info.st_mode)&0o077 or info.st_size>131072):
            raise ValueError('governance.unsafe_host_file')
        return json.loads(stream.read())


def write_once(path, value):
    """Exclusive publication; callers resume existing bytes, never overwrite keys."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError('governance.unsafe_host_file')
    parent = path.parent
    if parent.is_symlink() or parent.stat().st_uid!=os.geteuid() or stat.S_IMODE(parent.stat().st_mode)&0o022:
        raise ValueError('governance.unsafe_host_directory')
    encoded = (canonical_json(value)+'\n').encode()
    descriptor, temporary = tempfile.mkstemp(prefix='.auth-',dir=parent)
    try:
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary,path,follow_symlinks=False)
        except FileExistsError:
            if read(path)!=value:
                raise ValueError('governance.host_file_mismatch') from None
        sync(parent)
    finally:
        os.unlink(temporary)


def fingerprint(value):
    return 'sha256:'+hashlib.sha256(canonical_json(value).encode()).hexdigest()


@contextmanager
def locked(root):
    root = directory(root)
    descriptor = os.open(root/'host.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    try:
        info = os.fstat(descriptor)
        if info.st_uid!=os.geteuid() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode)&0o077:
            raise ValueError('governance.unsafe_host_file')
        fcntl.flock(descriptor,fcntl.LOCK_EX)
        yield root
    finally:
        os.close(descriptor)
