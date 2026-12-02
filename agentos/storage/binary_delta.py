"""Byte-level delta of one file against an older version, made by git and applied in Python.

A checkpoint's git bundles and database dump are rewritten whole when a
few commits or rows change, yet most of their bytes survive. ``create``
asks ``git diff --no-index --binary`` for its forward binary hunk (git's
own copy/insert delta, zlib-compressed) and returns the compressed bytes.
``apply`` rebuilds the new file from the old one with no git at all, and
returns the sha256 of what it wrote so the caller can check it against a
sealed digest. A malformed delta raises; it never writes past its
declared size.
"""

from __future__ import annotations

import base64
import hashlib
import mmap
import os
import subprocess
import tempfile
import zlib
from pathlib import Path

from .database import StorageError

_LENGTHS = {**{chr(ord('A') + i): i + 1 for i in range(26)}, **{chr(ord('a') + i): i + 27 for i in range(26)}}


def _hunk(lines):
    """The forward hunk of a git binary patch: ('delta'|'literal', compressed bytes)."""
    lines = iter(lines)
    for line in lines:
        if line == b'GIT binary patch\n':
            break
    else:
        return None
    kind = next(lines, b'').split(b' ')[0].decode('ascii', 'replace')
    chunks = []
    for line in lines:
        line = line.rstrip(b'\n')
        if not line:
            break
        size = _LENGTHS.get(chr(line[0]))
        if size is None:
            raise StorageError('storage.binary_delta_patch_invalid')
        chunks.append(base64.b85decode(line[1:])[:size])
    return kind, b''.join(chunks)


def create(old, new, *, git='git'):
    """Compressed git delta that turns ``old`` into ``new``, or None when git sends a literal."""
    with tempfile.TemporaryDirectory(prefix='aos-delta-') as scratch:
        attributes = Path(scratch) / 'attributes'
        # Bundles start with a text ref list, so git would otherwise diff them as text.
        attributes.write_text('* binary\n', encoding='utf-8')
        environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, HOME=scratch)
        command = [git, '-c', f'core.attributesFile={attributes}', '-c', 'core.bigFileThreshold=8g',
                   'diff', '--no-index', '--binary', '--no-ext-diff', '--no-textconv', '--no-color',
                   '--', str(old), str(new)]
        patch = Path(scratch) / 'patch'
        with patch.open('wb') as output:
            result = subprocess.run(command, stdout=output, stderr=subprocess.PIPE, cwd=scratch,
                                    env=environment, timeout=1800)
        if result.returncode not in (0, 1):
            raise StorageError('storage.binary_delta_git_failed')
        with patch.open('rb') as lines:
            hunk = _hunk(lines)
    if hunk is None or hunk[0] != 'delta':
        return None
    return hunk[1]


def _varint(data, offset):
    value = shift = 0
    while True:
        if offset >= len(data):
            raise StorageError('storage.binary_delta_invalid')
        byte = data[offset]
        value |= (byte & 0x7f) << shift
        offset, shift = offset + 1, shift + 7
        if not byte & 0x80:
            return value, offset


def _copy_span(delta, offset, command):
    start = size = 0
    for bit in range(4):
        if command & (1 << bit):
            start |= delta[offset] << (8 * bit)
            offset += 1
    for bit in range(3):
        if command & (0x10 << bit):
            size |= delta[offset] << (8 * bit)
            offset += 1
    return start, size or 0x10000, offset


def _write(source, delta, output, expected_size):
    """Run git's copy/insert instructions (patch-delta.c) against ``source``."""
    offset, written, digest = 0, 0, hashlib.sha256()
    source_size, offset = _varint(delta, offset)
    target_size, offset = _varint(delta, offset)
    if source_size != len(source) or (expected_size is not None and target_size != expected_size):
        raise StorageError('storage.binary_delta_size_mismatch')
    while offset < len(delta):
        command = delta[offset]
        offset += 1
        if command & 0x80:
            start, size, offset = _copy_span(delta, offset, command)
            if start + size > len(source):
                raise StorageError('storage.binary_delta_invalid')
            piece = source[start:start + size]
        elif command:
            piece, offset = delta[offset:offset + command], offset + command
            if len(piece) != command:
                raise StorageError('storage.binary_delta_invalid')
        else:
            raise StorageError('storage.binary_delta_invalid')
        written += len(piece)
        if written > target_size:
            raise StorageError('storage.binary_delta_invalid')
        digest.update(piece)
        output.write(piece)
    if written != target_size:
        raise StorageError('storage.binary_delta_invalid')
    return digest.hexdigest()


def apply(basis, compressed, output, *, expected_size=None):
    """Write the file ``compressed`` describes, from ``basis``, to the open stream ``output``."""
    try:
        delta = memoryview(zlib.decompress(compressed))
    except zlib.error as exc:
        raise StorageError('storage.binary_delta_invalid') from exc
    with open(basis, 'rb') as stream:
        try:
            if os.fstat(stream.fileno()).st_size == 0:
                return _write(b'', delta, output, expected_size)
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as source:
                return _write(source, delta, output, expected_size)
        except IndexError as exc:
            raise StorageError('storage.binary_delta_invalid') from exc
