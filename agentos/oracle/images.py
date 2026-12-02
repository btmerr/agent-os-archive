"""Bounded immutable image inputs from trusted observation artifacts.

This module never resolves a model-supplied path or URL. The caller owns
artifact authorization; transport validation proves the bytes and digest it
received and keeps image bodies out of its diagnostic records.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import zlib


MAX_IMAGES = 8
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_777_216
_EXTENSIONS = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}


class OracleImageError(ValueError):
    def __init__(self, reason):
        self.code = 'oracle.input_image_invalid'
        self.detail = {'reason': reason}
        super().__init__(self.code + ': ' + reason)


def _invalid(reason='malformed_image'):
    raise OracleImageError(reason)


def _dimensions(width, height):
    if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
        _invalid('pixel_bound_exceeded')
    return width, height


def _png_pixels(chunks, dimensions, depth, color, interlace):
    width, height = dimensions
    bits = depth * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
              (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)) if interlace else ((0, 0, 1, 1),)
    expected = 0
    for x, y, dx, dy in passes:
        columns, rows = max(0, (width - x + dx - 1) // dx), max(0, (height - y + dy - 1) // dy)
        if columns:
            expected += rows * (1 + (columns * bits + 7) // 8)
    decoder, count = zlib.decompressobj(), 0
    try:
        for pending in chunks:
            while pending:
                count += len(decoder.decompress(pending, min(65536, expected - count + 1)))
                if count > expected or decoder.unused_data:
                    _invalid('png_pixel_data_invalid')
                pending = decoder.unconsumed_tail
    except zlib.error:
        _invalid('png_pixel_data_invalid')
    if not decoder.eof or count != expected:
        _invalid('png_pixel_data_invalid')


@dataclass(frozen=True)
class OracleImageInput:
    data: bytes = field(repr=False)
    mime_type: str
    sha256: str
    source_id: str

    def __post_init__(self):
        if type(self.data) is not bytes:
            _invalid('immutable_bytes_required')

    def as_record(self):
        """Audit metadata only; never inline pixels or a temporary file path."""
        return {'source_id': self.source_id, 'mime_type': self.mime_type,
                'sha256': self.sha256, 'bytes': len(self.data)}


def _png_dimensions(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        _invalid('mime_mismatch')
    offset, dimensions, pixels = 8, None, []
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], 'big')
        kind, end = data[offset + 4:offset + 8], offset + 12 + length
        if end > len(data):
            _invalid()
        body = data[offset + 8:end - 4]
        if zlib.crc32(data[offset + 4:end - 4]) != int.from_bytes(data[end - 4:end], 'big'):
            _invalid('png_checksum_mismatch')
        if offset == 8 and kind != b'IHDR':
            _invalid()
        if kind == b'IHDR':
            if dimensions is not None or length != 13:
                _invalid()
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', body)
            depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if depth not in depths.get(color, ()) or compression or filtering or interlace not in (0, 1):
                _invalid()
            dimensions = _dimensions(width, height)
        elif kind == b'IDAT':
            pixels.append(body)
        elif kind == b'IEND':
            if length or end != len(data) or not pixels:
                _invalid()
            _png_pixels(pixels, dimensions, depth, color, interlace)
            return dimensions
        offset = end
    _invalid()


def _jpeg_dimensions(data):
    if not data.startswith(b'\xff\xd8'):
        _invalid('mime_mismatch')
    if not data.endswith(b'\xff\xd9'):
        _invalid()
    offset, dimensions = 2, None
    while offset < len(data) - 2:
        if data[offset] != 255:
            _invalid()
        while offset < len(data) and data[offset] == 255:
            offset += 1
        if offset + 3 > len(data):
            _invalid()
        marker = data[offset]
        offset += 1
        length = int.from_bytes(data[offset:offset + 2], 'big')
        if length < 2 or offset + length > len(data):
            _invalid()
        if marker in (192, 193, 194, 195, 197, 198, 199, 201, 202, 203, 205, 206, 207):
            if length < 8 or length != 8 + 3 * data[offset + 7]:
                _invalid()
            dimensions = _dimensions(int.from_bytes(data[offset + 5:offset + 7], 'big'),
                                     int.from_bytes(data[offset + 3:offset + 5], 'big'))
        if marker == 218:
            if (dimensions is None or length < 8 or length != 6 + 2 * data[offset + 2]
                    or offset + length >= len(data) - 2):
                _invalid()
            return dimensions
        offset += length
    _invalid()


def _webp_dimensions(data):
    if data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        _invalid('mime_mismatch')
    if int.from_bytes(data[4:8], 'little') + 8 != len(data):
        _invalid()
    offset, dimensions, canvas = 12, None, None
    while offset + 8 <= len(data):
        kind = data[offset:offset + 4]
        length = int.from_bytes(data[offset + 4:offset + 8], 'little')
        end = offset + 8 + length
        if end > len(data):
            _invalid()
        body = data[offset + 8:end]
        if kind == b'VP8 ' and len(body) >= 10 and body[3:6] == b'\x9d\x01\x2a':
            dimensions = _dimensions(int.from_bytes(body[6:8], 'little') & 0x3fff,
                                     int.from_bytes(body[8:10], 'little') & 0x3fff)
        elif kind == b'VP8L' and len(body) >= 5 and body[0] == 47:
            bits = int.from_bytes(body[1:5], 'little')
            dimensions = _dimensions((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1)
        elif kind == b'VP8X':
            if length != 10 or body[0] & 2:
                _invalid('webp_extended_header_invalid')
            canvas = _dimensions(int.from_bytes(body[4:7], 'little') + 1,
                                 int.from_bytes(body[7:10], 'little') + 1)
        elif kind in (b'ANIM', b'ANMF'):
            _invalid('animated_image_unsupported')
        offset = end + length % 2
    if offset != len(data) or dimensions is None or (canvas is not None and canvas != dimensions):
        _invalid()
    return dimensions


def validated_images(values):
    if not isinstance(values, (tuple, list)) or len(values) > MAX_IMAGES:
        _invalid('image_count_or_collection_invalid')
    if any(not isinstance(image, OracleImageInput) for image in values):
        _invalid('artifact_image_required')
    if sum(len(image.data) for image in values) > MAX_TOTAL_IMAGE_BYTES:
        _invalid('total_image_bytes_exceeded')
    for image in values:
        if type(image.data) is not bytes or not 0 < len(image.data) <= MAX_IMAGE_BYTES:
            _invalid('image_bytes_exceeded')
        if (not isinstance(image.source_id, str) or not 0 < len(image.source_id) <= 256
                or any(ord(char) < 32 for char in image.source_id)):
            _invalid('source_id_invalid')
        if not isinstance(image.sha256, str) or not re.fullmatch('[0-9a-f]{64}', image.sha256):
            _invalid('sha256_invalid')
        if hashlib.sha256(image.data).hexdigest() != image.sha256:
            _invalid('digest_mismatch')
        if not isinstance(image.mime_type, str):
            _invalid('mime_unsupported')
        parser = {'image/png': _png_dimensions, 'image/jpeg': _jpeg_dimensions,
                  'image/webp': _webp_dimensions}.get(image.mime_type)
        if parser is None:
            _invalid('mime_unsupported')
        _dimensions(*parser(image.data))
    return tuple(values)


def image_files(images, directory):
    paths = []
    for index, image in enumerate(images):
        path = Path(directory) / f'image-{index}.{_EXTENSIONS[image.mime_type]}'
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as target:
            target.write(image.data)
        paths.append(path)
    return paths


def claude_input(prompt, images, thread_id):
    """Installed Claude stream-json user envelope; subscription auth is unchanged."""
    content = [{'type': 'text', 'text': prompt}]
    content.extend({'type': 'image', 'source': {'type': 'base64',
        'media_type': image.mime_type, 'data': base64.b64encode(image.data).decode('ascii')}} for image in images)
    return json.dumps({'type': 'user', 'session_id': thread_id or '',
        'parent_tool_use_id': None, 'message': {'role': 'user', 'content': content}}) + '\n'


def communicate_images(process, prompt, redact, stream_path):
    """Drain image-capable JSONL output without persisting echoed image bodies.

    Input and stderr drain concurrently with stdout, as communicate() does;
    the existing transport owns launch, watchdog, cancellation and process wait.
    """
    def feed():
        try:
            process.stdin.write(prompt.encode('utf-8'))
            process.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            process.stdin.close()
    chunks = []
    target = stream_path.open('ab', buffering=0) if stream_path is not None else nullcontext(None)
    with target as output, ThreadPoolExecutor(max_workers=2) as pipes:
        sent, errors = pipes.submit(feed), pipes.submit(process.stderr.read)
        try:
            for line in process.stdout:
                text = redact(line.decode('utf-8', errors='replace'))
                chunks.append(text)
                if output is not None:
                    output.write(text.encode('utf-8'))
            sent.result()
            stderr = errors.result()
            process.wait()
        finally:
            process.stdout.close()
            process.stderr.close()
    return ''.join(chunks), stderr


@contextmanager
def image_diagnostics(images, *, paths=(), stream_path=None):
    if not images:
        yield lambda value: value
        return
    replacements = [(base64.b64encode(image.data).decode('ascii'), '<image:' + image.sha256 + '>')
                    for image in images]
    replacements.extend((str(path), '<image:' + image.sha256 + '>') for path, image in zip(paths, images))
    def redact(value):
        for old, new in replacements:
            value = value.replace(old, new)
        return value
    before = stream_path.stat().st_size if stream_path is not None and stream_path.is_file() else 0
    try:
        yield redact
    finally:
        if replacements and stream_path is not None and stream_path.is_file():
            with stream_path.open('r+b') as stream:
                stream.seek(before)
                data = stream.read().decode('utf-8', errors='replace')
                stream.seek(before)
                stream.write(redact(data).encode('utf-8'))
                stream.truncate()
