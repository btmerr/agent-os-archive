"""Real image payloads at disposable CLI boundaries; no provider calls."""

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
from pathlib import Path
import stat
import struct
import sys
import tempfile
import threading
import time

from tests.support import wait_until
import unittest
from unittest import mock
import zlib

from agentos.oracle import images
from agentos.oracle.images import OracleImageInput, OracleImageError
from agentos.oracle.transport import ClaudeOracleTransport, CodexOracleTransport, OracleError
from tests.test_oracle_transport_schema_conformance import TRANSPORTS, SCHEMA, _codex_stream, _claude_stream

JPEG = base64.b64decode(
    '/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcp'
    'LDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIy'
    'MjIyMjIyMjIyMjIyMjL/wAARCAABAAIDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAA'
    'AgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6'
    'Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG'
    'x8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREA'
    'AgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5'
    'OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPE'
    'xcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDmqKKK+ZP0w//Z')
WEBP = base64.b64decode('UklGRjwAAABXRUJQVlA4IDAAAADQAQCdASoCAAEAAUAmJaACdLoB+AADsAD+8Bvf/zYFc1z7/f/vYL7jP9xn/0+AAAA=')


def png(width=1, height=1):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + b'\xff\0\0\xff' * min(width, 32)) * min(height, 32)))
            + chunk(b'IEND', b''))


def image(data=None, source='observation-1/screenshot'):
    data = png() if data is None else data
    return OracleImageInput(data, 'image/png', hashlib.sha256(data).hexdigest(), source)


class ImageInputTest(unittest.TestCase):
    def test_real_static_formats_are_accepted_and_truncation_or_canvas_expansion_refuses(self):
        for mime, data in (('image/png', png()), ('image/jpeg', JPEG), ('image/webp', WEBP)):
            with self.subTest(mime=mime):
                value = replace(image(data), mime_type=mime)
                self.assertEqual(images.validated_images((value,)), (value,))
                with self.assertRaises(OracleImageError):
                    images.validated_images((replace(image(data[:-1]), mime_type=mime),))
        # Extended WebP canvas dimensions cannot hide behind a tiny VP8 frame.
        extended = b'VP8X' + struct.pack('<I', 10) + b'\0' * 4 + b'\xff' * 6
        huge = WEBP[:4] + struct.pack('<I', len(WEBP) + len(extended) - 8) + WEBP[8:12] + extended + WEBP[12:]
        with self.assertRaisesRegex(OracleImageError, 'pixel_bound_exceeded'):
            images.validated_images((replace(image(huge), mime_type='image/webp'),))
        original = png()
        header = original[12:16] + struct.pack('>I', 2) + original[20:29]
        truncated_pixels = original[:12] + header + struct.pack('>I', zlib.crc32(header)) + original[33:]
        with self.assertRaisesRegex(OracleImageError, 'png_pixel_data_invalid'):
            images.validated_images((image(truncated_pixels),))

    def test_immutable_input_and_metadata_never_expose_pixels(self):
        value = image()
        with self.assertRaises(FrozenInstanceError):
            value.data = b'changed'
        with self.assertRaises(OracleImageError):
            OracleImageInput(bytearray(value.data), value.mime_type, value.sha256, value.source_id)
        self.assertEqual(value.as_record(), {'source_id': value.source_id, 'mime_type': 'image/png',
            'sha256': value.sha256, 'bytes': len(value.data)})
        self.assertNotIn(repr(value.data), repr(value))
        self.assertEqual(images.validated_images([value]), (value,))

    def test_malformed_mismatched_or_oversized_images_refuse_before_auth_or_launch(self):
        valid = image()
        broken = valid.data[:-3]
        cases = [replace(valid, sha256='0' * 64), replace(valid, sha256='sha256:' + valid.sha256),
                 replace(valid, mime_type='image/jpeg'), replace(valid, mime_type='image/svg+xml'),
                 replace(valid, mime_type={}), replace(valid, source_id=''),
                 replace(valid, source_id='bad\nsource'), image(b'not an image'), image(broken),
                 image(png(100000, 100000)), image(valid.data[:-1] + b'X')]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for value in cases:
                for cls in (CodexOracleTransport, ClaudeOracleTransport):
                    with self.subTest(value=value, transport=cls.__name__), \
                            mock.patch('agentos.oracle.transport._run_streaming') as run, \
                            mock.patch('agentos.oracle.transport._claude_oauth_token') as auth:
                        with self.assertRaises(OracleError) as caught:
                            cls(executable=root / 'absent').run_turn(prompt='Inspect', workdir=root, input_images=(value,))
                        self.assertEqual(caught.exception.code, 'oracle.input_image_invalid')
                        run.assert_not_called(); auth.assert_not_called()
            for values in ((valid,) * 9, 'a path is not an image', None, ({'path': '/private/image.png'},)):
                with self.subTest(values=type(values).__name__), self.assertRaises(OracleImageError):
                    images.validated_images(values)
            for name in ('MAX_IMAGE_BYTES', 'MAX_TOTAL_IMAGE_BYTES'):
                with mock.patch.object(images, name, 1), self.assertRaises(OracleImageError):
                    images.validated_images((valid,))

    def test_unsupported_providers_refuse_before_launch_without_downgrading(self):
        with tempfile.TemporaryDirectory() as temporary:
            for name, (factory, _) in TRANSPORTS.items():
                if name in {'codex', 'claude'}:
                    continue
                launched = mock.Mock()
                with self.subTest(engine=name), mock.patch('agentos.oracle.transport._run_streaming') as run:
                    with self.assertRaises(OracleError) as caught:
                        factory(Path(temporary)).run_turn(prompt='Inspect', workdir=Path(temporary),
                            input_images=(image(),), on_launch=launched)
                    self.assertEqual(caught.exception.code, 'oracle.input_images_unsupported')
                    self.assertEqual(caught.exception.detail, {'engine': name})
                    run.assert_not_called(); launched.assert_not_called()


class ImageTransportTest(unittest.TestCase):
    def test_codex_fresh_and_resume_receive_exact_private_bytes_and_clean_them(self):
        original, second = image(), image(png(2, 1), 'observation-2/screenshot')
        for thread_id, values in ((None, (original,)), ('thread-old', (second,))):
            paths = []
            def run(argv, **kwargs):
                paths.extend(Path(argv[index + 1]) for index, word in enumerate(argv) if word == '--image')
                self.assertEqual(len(paths), len(values))
                for path, value in zip(paths, values):
                    self.assertEqual(path.read_bytes(), value.data)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                    self.assertNotIn(str(path), kwargs['prompt'])
                self.assertEqual('--output-schema' in argv, True)
                self.assertEqual('resume' in argv, bool(thread_id))
                self.assertEqual(kwargs['prompt'], 'Inspect the current observation.')
                return _codex_stream('{"kind":"message"}'), 0, ''
            with self.subTest(thread=thread_id), mock.patch('agentos.oracle.transport._run_streaming', side_effect=run):
                turn = CodexOracleTransport(executable=Path('/fake/codex')).run_turn(
                    prompt='Inspect the current observation.', workdir=Path('/tmp'), thread_id=thread_id,
                    input_images=values, schema=SCHEMA)
            self.assertEqual(turn.message, '{"kind":"message"}')
            self.assertTrue(all(not path.exists() for path in paths))

    def test_claude_fresh_and_resume_use_image_blocks_with_original_schema_and_subscription(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            token = root / 'claude-oauth-token'; token.write_text('fixture-subscription'); token.chmod(0o600)
            for thread_id in (None, 'session-old'):
                value = image(source='current-' + str(thread_id))
                with self.subTest(thread=thread_id), mock.patch('agentos.oracle.transport._run_streaming',
                        return_value=(_claude_stream('{"kind":"message"}'), 0, '')) as run:
                    turn = ClaudeOracleTransport(executable=Path('/fake/claude'), state_root_path=root).run_turn(
                        prompt='Inspect this observation.', workdir=root, thread_id=thread_id,
                        model='claude-opus-5-5', reasoning_effort='high', schema=SCHEMA, input_images=(value,))
                argv = run.call_args.args[0]
                self.assertEqual(argv[argv.index('--input-format') + 1], 'stream-json')
                self.assertEqual(argv[argv.index('--permission-mode') + 1], 'plan')
                self.assertEqual(argv[argv.index('--model') + 1], 'claude-opus-5-5')
                self.assertEqual('--resume' in argv, bool(thread_id))
                frame = json.loads(run.call_args.kwargs['prompt'])
                self.assertEqual(frame['type'], 'user')
                self.assertEqual(frame['session_id'], thread_id or '')
                self.assertIsNone(frame['parent_tool_use_id'])
                content = frame['message']['content']
                self.assertIn(json.dumps(SCHEMA), content[0]['text'])
                self.assertEqual(content[1], {'type': 'image', 'source': {'type': 'base64',
                    'media_type': value.mime_type, 'data': base64.b64encode(value.data).decode()}})
                self.assertEqual(run.call_args.kwargs['extra_env']['CLAUDE_CODE_OAUTH_TOKEN'], 'fixture-subscription')
                self.assertNotIn('ANTHROPIC_API_KEY', run.call_args.kwargs['extra_env'])
                self.assertEqual(turn.message, '{"kind":"message"}')

    def test_input_only_mode_still_refuses_resume_with_images(self):
        with mock.patch('agentos.oracle.transport._run_streaming') as run:
            with self.assertRaisesRegex(OracleError, 'oracle.input_only_resume_refused'):
                ClaudeOracleTransport(executable=Path('/fake/claude'), input_only=True).run_turn(
                    prompt='Inspect', workdir=Path('/tmp'), thread_id='old', input_images=(image(),))
        run.assert_not_called()

    def fake_cli(self, root):
        path = root / 'fake-cli'
        path.write_text(f'#!{sys.executable}\n' + '''import base64, hashlib, json, os, pathlib, sys
args=sys.argv[1:]; prompt=sys.stdin.read(); mode='codex' if args[0]=='exec' else 'claude'
if mode=='codex':
    paths=[pathlib.Path(args[i+1]) for i,a in enumerate(args) if a=='--image']
    bodies=[p.read_bytes() for p in paths]
    assert bodies and all(p.stat().st_mode & 0o777 == 0o600 for p in paths)
    print(json.dumps({'type':'diagnostic','path':str(paths[0]),'echo':base64.b64encode(bodies[0]).decode()}))
    print(json.dumps({'type':'thread.started','thread_id':'image-session'}))
    print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'{"kind":"message"}'}}))
else:
    assert os.environ.get('CLAUDE_CODE_OAUTH_TOKEN')=='fixture-subscription'
    frame=json.loads(prompt); blocks=frame['message']['content']; assert blocks[0]['type']=='text'
    bodies=[base64.b64decode(b['source']['data'],validate=True) for b in blocks if b['type']=='image']
    assert bodies and '--input-format' in args and '--resume' in args
    print(json.dumps(frame))
    print(json.dumps({'type':'result','is_error':False,'result':'{"kind":"message"}','session_id':'image-session'}))
assert bodies[0].startswith(b'\\x89PNG\\r\\n\\x1a\\n')
if pathlib.Path('hold').exists():
    import time
    sys.stdout.flush()
    pathlib.Path('waiting').touch()
    deadline=time.monotonic()+5
    while pathlib.Path('hold').exists() and time.monotonic()<deadline:
        time.sleep(.01)
''')
        path.chmod(0o700)
        return path

    def test_real_disposable_cli_receives_images_and_stream_retains_only_redacted_echo(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = self.fake_cli(root)
            token = root / 'claude-oauth-token'; token.write_text('fixture-subscription'); token.chmod(0o600)
            value = image(); encoded = base64.b64encode(value.data).decode()
            for cls in (CodexOracleTransport, ClaudeOracleTransport):
                stream = root / (cls.__name__ + '.jsonl'); stream.write_text('prior history\n')
                kwargs = {'state_root_path':root} if cls is ClaudeOracleTransport else {}
                launched = mock.Mock()
                with self.subTest(transport=cls.__name__):
                    turn = cls(executable=executable, **kwargs).run_turn(prompt='Inspect', workdir=root,
                        thread_id='prior-session', input_images=(value,), schema=SCHEMA,
                        stream_path=stream, on_launch=launched)
                self.assertEqual(turn.thread_id, 'image-session')
                self.assertEqual(turn.message, '{"kind":"message"}')
                launched.assert_called_once()
                self.assertTrue(stream.read_text().startswith('prior history\n'))
                self.assertNotIn(encoded, stream.read_text())
                self.assertNotIn(encoded, turn.raw_stdout)
                self.assertIn('<image:' + value.sha256 + '>', stream.read_text())

    def test_active_stream_is_redacted_before_exit_and_cancellation_still_stops_provider(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary); value = image(); stopped = threading.Event()
                token = root / 'claude-oauth-token'; token.write_text('fixture-subscription'); token.chmod(0o600)
                hold = root / 'hold'; hold.touch()
                stream = root / 'stream.jsonl'
                transport = ClaudeOracleTransport(executable=self.fake_cli(root), state_root_path=root,
                                                   cancelled=stopped.is_set)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(transport.run_turn, prompt='Inspect', workdir=root,
                        thread_id='prior-session', input_images=(value,), stream_path=stream)
                    try:
                        marker = '<image:' + value.sha256 + '>'
                        wait_until(lambda: stream.exists() and marker in stream.read_text(),
                                   describe='image marker reached the stream file')
                        self.assertFalse(pending.done(), 'the observation must be checked while the CLI is alive')
                        self.assertIn(marker, stream.read_text())
                        self.assertNotIn(base64.b64encode(value.data).decode(), stream.read_text())
                        if cancel:
                            stopped.set()
                            with self.assertRaisesRegex(OracleError, 'oracle.cancelled'):
                                pending.result(timeout=3)
                        else:
                            hold.unlink()
                            self.assertEqual(pending.result(timeout=3).message, '{"kind":"message"}')
                    finally:
                        hold.unlink(missing_ok=True)

    def test_failure_redacts_payload_and_private_path_then_removes_codex_files(self):
        value = image(); encoded = base64.b64encode(value.data).decode(); paths = []
        def fail(argv, **kwargs):
            paths.append(Path(argv[argv.index('--image') + 1]))
            return '', 1, 'bad image ' + str(paths[-1]) + ' ' + encoded
        with mock.patch('agentos.oracle.transport._run_streaming', side_effect=fail):
            with self.assertRaises(OracleError) as caught:
                CodexOracleTransport(executable=Path('/fake/codex')).run_turn(
                    prompt='Inspect', workdir=Path('/tmp'), input_images=(value,))
        self.assertNotIn(encoded, str(caught.exception))
        self.assertNotIn(str(paths[0]), str(caught.exception))
        self.assertFalse(paths[0].exists())
