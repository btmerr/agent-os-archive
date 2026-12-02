"""Move a sealed checkpoint as a delta against a seed checkpoint the target already holds.

A cutover stops every writer before the final checkpoint is exported, so
the time to move that checkpoint is downtime. A seed is an earlier sealed
checkpoint already unpacked on the target volume. ``pack`` writes a tar
of one file per sha256 the seed does not already hold, plus the new
``manifest.json``. With a local copy of the seed, a large changed file
travels as a binary delta against the seed file at the same path
(``binary_delta``). ``assemble`` rebuilds the full checkpoint on the
target by hard-linking every other file from the seed or from a file it
just unpacked, recreates the host directories the inventory records, and
runs ``recovery_restore.preflight`` (the checkpoint ``verify`` plus every
other check restore makes before it writes) before it moves the result
into place.

The files a checkpoint seals are its manifest members plus the file
records in ``host-inventory.json`` and ``repositories.json``: export
leaves nested files named ``manifest.json`` out of the flat member list,
and restore checks them against those records instead. Both sides use the
same sealed digest map, so a file is reused only when its digest is
already known on both sides, by any path.

``assemble`` builds in a private staging directory beside the seed and
renames it to the target only after every digest matched. Any missing
seed file, digest mismatch, unexpected tar member or unsafe path raises
and removes the staging directory, so the target never holds a partial
checkpoint.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path

from .database import StorageError

SCHEMA = 'agentos.checkpoint-delta.v1'
HEADER = 'checkpoint-delta.json'
MANIFEST = 'manifest.json'
PATCH_MINIMUM_BYTES = 1024 * 1024
RESERVE_BYTES = 1024**3
_RECORD_FILES = ('host-inventory.json', 'repositories.json')
_CHUNK = 1024 * 1024


def _name(name):
    """A sealed name is relative, normalized and inside the checkpoint."""
    path = Path(name) if isinstance(name, str) else None
    if (path is None or not name or path.is_absolute() or '..' in path.parts
            or path.as_posix() != name or name in ('.', MANIFEST, HEADER)):
        raise StorageError('storage.checkpoint_delta_path_invalid')
    return path


def _digest(value):
    if not isinstance(value, str) or len(value) != 64 or value.strip('0123456789abcdef'):
        raise StorageError('storage.checkpoint_delta_manifest_invalid')
    return value


def _read_json(path):
    try:
        return json.loads(Path(path).read_bytes())
    except (OSError, ValueError) as exc:
        raise StorageError('storage.checkpoint_delta_manifest_unavailable') from exc


def _manifest_digests(manifest):
    from .recovery_checkpoint import SCHEMA as CHECKPOINT_SCHEMA

    members = manifest.get('members') if isinstance(manifest, dict) else None
    if not isinstance(members, dict) or manifest.get('schema') != CHECKPOINT_SCHEMA or not members:
        raise StorageError('storage.checkpoint_delta_manifest_invalid')
    digests = {}
    for name, reference in members.items():
        _name(name)
        digests[name] = _digest(reference.get('sha256') if isinstance(reference, dict) else None)
    return digests


def _record_digests(digests, records):
    """Add file records to a member map; a record may not contradict a member."""
    for name, record in records.items():
        _name(name)
        digest = _digest(record.get('sha256') if isinstance(record, dict) else None)
        if digests.setdefault(name, digest) != digest:
            raise StorageError('storage.checkpoint_delta_record_conflict')
    return digests


def _records(inventory, repositories):
    records = {'host/' + name: record for name, record in (inventory.get('files') or {}).items()}
    records.update(repositories.get('files') or {})
    return records


def sealed_digests(directory):
    """Every file a checkpoint seals, by name, with its sha256.

    Reads only ``manifest.json``, ``host-inventory.json`` and
    ``repositories.json``, so a seed index fetched from the target (those
    three files) is enough to plan a delta.
    """
    directory = Path(directory)
    digests = _manifest_digests(_read_json(directory / MANIFEST))
    present = [name for name in _RECORD_FILES if name in digests]
    loaded = {name: _read_json(directory / name) for name in present}
    records = _records(loaded.get('host-inventory.json', {}), loaded.get('repositories.json', {}))
    return _record_digests(digests, records)


def _file_sha256(path):
    digest = hashlib.sha256()
    try:
        with open(path, 'rb') as stream:
            while chunk := stream.read(_CHUNK):
                digest.update(chunk)
    except OSError as exc:
        raise StorageError(f'storage.checkpoint_delta_member_missing:{Path(path).name}') from exc
    return digest.hexdigest()


def plan(checkpoint, seed):
    """Classify every sealed file of ``checkpoint`` against ``seed`` and size the transfer.

    ``send`` names one file per digest the seed does not hold; every other
    file is linked at assembly, from the seed or from a sent file.
    """
    checkpoint = Path(checkpoint)
    new, old = sealed_digests(checkpoint), sealed_digests(seed)
    held, first = set(old.values()), {}
    for name, digest in sorted(new.items()):
        if digest not in held:
            first.setdefault(digest, name)
    send = sorted(first.values())
    sizes = {name: (checkpoint / name).stat().st_size for name in new}
    manifest_bytes = (checkpoint / MANIFEST).stat().st_size
    changed = [name for name in send if name in old]
    moved = [name for name, digest in new.items() if digest in held and old.get(name) != digest]
    duplicates = sum(1 for digest in new.values() if digest not in held) - len(send)
    return {
        'schema': SCHEMA,
        'seed_manifest_sha256': _file_sha256(Path(seed) / MANIFEST),
        'files': len(new),
        'unchanged': len(new) - len(send) - len(moved) - duplicates,
        'reused_from_other_path': len(moved),
        'duplicates_of_sent_files': duplicates,
        'changed': len(changed),
        'new': len(send) - len(changed),
        'removed': len(set(old) - set(new)),
        'full_bytes': sum(sizes.values()) + manifest_bytes,
        'delta_bytes': sum(sizes[name] for name in send) + manifest_bytes,
        'send': send,
    }


def _tar_info(name, size):
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime, info.type = size, 0o600, 0, tarfile.REGTYPE
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    return info


class _HashingReader:
    """Hash bytes as tarfile reads them, so the packed bytes are the checked bytes."""

    def __init__(self, stream):
        self.stream, self.hash = stream, hashlib.sha256()

    def read(self, size=-1):
        chunk = self.stream.read(size)
        self.hash.update(chunk)
        return chunk


class _Discard:
    def write(self, chunk):
        return len(chunk)


def _add_file(archive, source, name, expected):
    with open(source, 'rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        reader = _HashingReader(stream)
        archive.addfile(_tar_info(name, size), reader)
    if reader.hash.hexdigest() != expected:
        raise StorageError(f'storage.checkpoint_delta_source_mismatch:{name}')


def _patch(basis, new, basis_digest, new_digest):
    """A checked binary delta from the local copy of the seed file, or None to send it whole.

    The local basis must still match the seed's digest, and the delta must
    rebuild exactly the sealed new file here before it is allowed to travel.
    """
    from . import binary_delta

    if not _regular(basis) or _file_sha256(basis) != basis_digest:
        return None
    compressed = binary_delta.create(basis, new)
    if compressed is None or len(compressed) >= new.stat().st_size:
        return None
    if binary_delta.apply(basis, compressed, _Discard()) != new_digest:
        return None
    return compressed


def _patches(checkpoint, basis, send, new, old, workers):
    from concurrent.futures import ThreadPoolExecutor

    candidates = [name for name in send if name in old
                  and (checkpoint / name).stat().st_size >= PATCH_MINIMUM_BYTES]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        made = list(pool.map(lambda name: _patch(_inside(basis, name), checkpoint / name, old[name], new[name]),
                             candidates))
    return {name: body for name, body in zip(candidates, made) if body is not None}


def pack(checkpoint, seed, output, *, basis=None, workers=8):
    """Write a delta tar: a header, the new manifest, then every file the seed lacks.

    With ``basis`` (a local, byte-identical copy of the seed checkpoint), a
    changed file of at least PATCH_MINIMUM_BYTES travels as a binary delta
    against the seed file at the same path when that is smaller.
    """
    checkpoint, output = Path(checkpoint), Path(output)
    summary = plan(checkpoint, seed)
    digests, old = sealed_digests(checkpoint), sealed_digests(seed)
    patches = _patches(checkpoint, Path(basis).resolve(), summary['send'], digests, old, workers) if basis else {}
    manifest_bytes = (checkpoint / MANIFEST).read_bytes()
    header = {key: summary[key] for key in ('schema', 'seed_manifest_sha256', 'files', 'delta_bytes')}
    header.update(manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(), send=summary['send'],
                  patched={name: {'basis': name, 'basis_sha256': old[name]} for name in sorted(patches)})
    encoded = json.dumps(header, sort_keys=True).encode()
    try:
        with open(output, 'xb') as raw, tarfile.open(fileobj=raw, mode='w', format=tarfile.PAX_FORMAT) as archive:
            for name, body in ((HEADER, encoded), (MANIFEST, manifest_bytes)):
                archive.addfile(_tar_info(name, len(body)), io.BytesIO(body))
            for name in summary['send']:
                if name in patches:
                    archive.addfile(_tar_info(name, len(patches[name])), io.BytesIO(patches[name]))
                else:
                    _add_file(archive, checkpoint / name, name, digests[name])
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    summary['patched'] = len(patches)
    summary['tar_bytes'] = output.stat().st_size
    return summary


def _regular(path):
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(metadata.st_mode)


def _inside(root, name):
    """The file ``name`` names under ``root``, refusing any symlinked directory on the way."""
    path = root / _name(name)
    if path.parent.resolve() != path.parent.absolute() or not path.parent.resolve().is_relative_to(root):
        raise StorageError('storage.checkpoint_delta_path_invalid')
    return path


def _mkdirs(path):
    """Create ``path`` and any missing parents private (0700); mkdir's ``parents`` would use 0777."""
    missing = []
    while not path.is_dir():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)


def _parent(path):
    _mkdirs(path.parent)


def _write_member(path, writer):
    """Create ``path`` exclusively, let ``writer`` fill it, and return the sha256 it wrote."""
    _parent(path)
    with open(path, 'xb') as outgoing:
        os.chmod(path, 0o600)
        digest = writer(outgoing)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    return digest


def _copy_out(source):
    def writer(outgoing):
        digest = hashlib.sha256()
        while chunk := source.read(_CHUNK):
            digest.update(chunk)
            outgoing.write(chunk)
        return digest.hexdigest()
    return writer


def _extract(archive, member, path, expected, basis=None):
    from . import binary_delta

    if not member.isreg():
        raise StorageError(f'storage.checkpoint_delta_member_not_regular:{member.name}')
    source = archive.extractfile(member)
    if basis is None:
        observed = _write_member(path, _copy_out(source))
    else:
        body = source.read()
        observed = _write_member(path, lambda outgoing: binary_delta.apply(basis, body, outgoing))
    if expected is not None and observed != expected:
        raise StorageError(f'storage.checkpoint_delta_member_mismatch:{member.name}')
    return observed


def _link(source, destination, name):
    if not _regular(source):
        raise StorageError(f'storage.checkpoint_delta_seed_member_missing:{name}')
    _parent(destination)
    os.link(source, destination, follow_symlinks=False)


def _header(archive):
    first = archive.next()
    if first is None or first.name != HEADER or not first.isreg():
        raise StorageError('storage.checkpoint_delta_header_missing')
    try:
        header = json.loads(archive.extractfile(first).read())
    except ValueError as exc:
        raise StorageError('storage.checkpoint_delta_header_invalid') from exc
    if (not isinstance(header, dict) or header.get('schema') != SCHEMA or not isinstance(header.get('send'), list)
            or not isinstance(header.setdefault('patched', {}), dict)):
        raise StorageError('storage.checkpoint_delta_header_invalid')
    _digest(header.get('manifest_sha256'))
    for name, patch in header['patched'].items():
        if name not in header['send'] or not isinstance(patch, dict):
            raise StorageError('storage.checkpoint_delta_header_invalid')
        _name(patch.get('basis'))
        _digest(patch.get('basis_sha256'))
    return header


def _basis(seed, seed_digests, patch):
    """The seed file a patched member is rebuilt from; it must be the one the delta was made against."""
    if patch is None:
        return None
    path = _inside(seed, patch['basis'])
    if seed_digests.get(patch['basis']) != patch['basis_sha256'] or not _regular(path):
        raise StorageError(f"storage.checkpoint_delta_seed_member_missing:{patch['basis']}")
    return path


def _unpack(archive, staging, header, seed, seed_digests):
    """Write the new manifest and every packed file; return the manifest digests and what was written."""
    manifest = archive.next()
    if manifest is None or manifest.name != MANIFEST:
        raise StorageError('storage.checkpoint_delta_manifest_missing')
    _extract(archive, manifest, staging / MANIFEST, header['manifest_sha256'])
    members = _manifest_digests(_read_json(staging / MANIFEST))
    expected, written = set(header['send']), {}
    while (member := archive.next()) is not None:
        path = _inside(staging, member.name)
        if member.name not in expected or path.exists() or path.is_symlink():
            raise StorageError(f'storage.checkpoint_delta_member_unexpected:{member.name}')
        basis = _basis(seed, seed_digests, header['patched'].get(member.name))
        written[member.name] = _extract(archive, member, path, members.get(member.name), basis)
        expected.discard(member.name)
    if expected:
        raise StorageError('storage.checkpoint_delta_truncated')
    return members, written


def _fill(staging, wanted, sources):
    """Link every wanted file not yet in staging from a file that holds its digest."""
    for name, digest in sorted(wanted.items()):
        destination = _inside(staging, name)
        if destination.exists() or destination.is_symlink():
            continue
        if digest not in sources:
            raise StorageError(f'storage.checkpoint_delta_seed_member_missing:{name}')
        _link(sources[digest], destination, name)


def _sources(seed, seed_digests, staging, written):
    """For each digest, one file to link from: a file the delta wrote, else the seed's first by name."""
    sources = {}
    for name, digest in sorted(seed_digests.items()):
        sources.setdefault(digest, _inside(seed, name))
    sources.update({digest: staging / name for name, digest in written.items()})
    return sources


def _check_seed(seed, header):
    if _file_sha256(seed / MANIFEST) != header.get('seed_manifest_sha256'):
        raise StorageError('storage.checkpoint_delta_seed_mismatch')
    expanded = header.get('delta_bytes')
    if not isinstance(expanded, int) or shutil.disk_usage(seed.parent).free < expanded + RESERVE_BYTES:
        raise StorageError('storage.checkpoint_delta_disk_reserve_required')


def _directories(staging, members):
    """Recreate the host directories the inventory records; restore checks each one, empty or not."""
    if 'host-inventory.json' not in members:
        return
    for name in _read_json(staging / 'host-inventory.json').get('directories') or ():
        path = _inside(staging, f'host/{name}')
        try:
            _mkdirs(path)
        except OSError as exc:
            raise StorageError(f'storage.checkpoint_delta_directory_invalid:{name}') from exc


def _device(path):
    while not path.exists():
        path = path.parent
    return path.stat().st_dev


def _build(seed, delta, staging):
    from .native_backup import sync_directories
    from .recovery_restore import preflight

    try:
        with tarfile.open(delta, mode='r:') as archive:
            header = _header(archive)
            _check_seed(seed, header)
            seed_digests = sealed_digests(seed)
            members, written = _unpack(archive, staging, header, seed, seed_digests)
    except tarfile.TarError as exc:
        raise StorageError('storage.checkpoint_delta_unreadable') from exc
    sources = _sources(seed, seed_digests, staging, written)
    _fill(staging, members, sources)
    sealed = sealed_digests(staging)
    for name, digest in written.items():
        if sealed.get(name) != digest:
            raise StorageError(f'storage.checkpoint_delta_member_mismatch:{name}')
    _fill(staging, sealed, sources)
    for name in set(sealed) - set(members):
        if _file_sha256(staging / name) != sealed[name]:
            raise StorageError(f'storage.checkpoint_delta_member_mismatch:{name}')
    _directories(staging, members)
    manifest = preflight(staging)
    sync_directories(staging)
    return {'journal_head': manifest['journal_head'], 'members': len(manifest['members']),
            'sealed_files': len(sealed), 'unpacked': len(written), 'rebuilt_from_patch': len(header['patched']),
            'linked': len(sealed) - len(written)}


def assemble(seed, delta, target):
    """Rebuild a sealed checkpoint at ``target`` from ``seed`` plus ``delta``; all or nothing.

    The staging directory sits beside the seed on the same volume, so links
    are free and the final rename is atomic. ``target`` must not exist.
    """
    seed, delta, target = Path(seed).resolve(), Path(delta).resolve(), Path(os.path.abspath(target))
    if target.exists() or target.is_symlink():
        raise StorageError('storage.checkpoint_delta_target_occupied')
    if target.is_relative_to(seed) or seed.is_relative_to(target):
        raise StorageError('storage.checkpoint_delta_overlapping_paths')
    if not seed.is_dir() or len({_device(target.parent), seed.stat().st_dev, seed.parent.stat().st_dev}) != 1:
        raise StorageError('storage.checkpoint_delta_cross_device')
    staging = Path(tempfile.mkdtemp(prefix='.checkpoint-assemble-', dir=seed.parent))
    try:
        result = _build(seed, delta, staging)
        if target.exists() or target.is_symlink():
            raise StorageError('storage.checkpoint_delta_target_occupied')
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {'target': str(target), **result}
