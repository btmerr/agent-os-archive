"""Checkpoint delta transfer: pack only what the seed lacks, assemble all or nothing.

Hermetic: checkpoints are small directories built like export builds
them (host_inventory.capture of a fixture state root, then
recovery_checkpoint.build_manifest), and assembly ends with the real
restore preflight. No PostgreSQL, no network, no Fly.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zlib
from pathlib import Path

from agentos.storage import binary_delta as bd
from agentos.storage import checkpoint_delta as cd
from agentos.storage import recovery_checkpoint as rc
from agentos.storage.database import StorageError
from agentos.storage.host_inventory import capture
from agentos.storage.native_backup import write_json

ROOT = Path(__file__).resolve().parents[1]
HEAD = '7:' + 'a' * 64


def blob(body):
    return 'blobs/' + hashlib.sha256(body).hexdigest()


BX, BY, BZ = blob(b'blob-x'), blob(b'blob-y'), blob(b'blob-z')
WORK, MOVED, NESTED = 'host/worktrees/w/file.txt', 'host/runs/w/file.txt', 'host/runs/a/manifest.json'


def make_checkpoint(directory, files):
    """Seal ``files`` (name -> bytes) like export does; ``host/`` files are captured from a state root."""
    directory = Path(directory)
    directory.mkdir(parents=True, mode=0o700)
    state = directory.parent / (directory.name + '-state')
    (state / 'worktrees' / 'empty').mkdir(parents=True, mode=0o700)
    for name, body in files.items():
        path = state / name.removeprefix('host/') if name.startswith('host/') else directory / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(body)
    write_json(directory / 'host-inventory.json', capture(state, directory / 'host'))
    write_json(directory / 'repositories.json', {'items': [], 'unresolved': []})
    rc.build_manifest(directory, journal_head=HEAD, deployed_commit='b' * 40,
                      schema_version='29', exported_at='2026-10-08T00:00:00Z')
    return directory


SEED_FILES = {
    'database.dump': b'dump-one',
    'roles.sql': b'roles',
    BX: b'blob-x',
    BY: b'blob-y',
    WORK: b'work in progress',
    NESTED: b'{"nested": 1}',
}


def tar_entries(path, entries):
    """Write a hand-built delta tar: (name, bytes) regular files, or (name, TarInfo) as given."""
    with tarfile.open(path, 'w', format=tarfile.PAX_FORMAT) as archive:
        for name, body in entries:
            if isinstance(body, tarfile.TarInfo):
                archive.addfile(body)
                continue
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))


class DeltaCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.seed = make_checkpoint(self.root / 'seed' / 'checkpoint', SEED_FILES)
        self.target = self.root / 'restore' / 'checkpoint'
        self.delta = self.root / 'seed' / 'delta.tar'

    def new_checkpoint(self, changes, removed=()):
        files = {name: body for name, body in SEED_FILES.items() if name not in removed}
        files.update(changes)
        return make_checkpoint(self.root / 'jammy' / 'final', files)

    def tar_names(self):
        with tarfile.open(self.delta) as archive:
            return archive.getnames()

    def assert_nothing_left(self):
        self.assertFalse(self.target.exists())
        self.assertFalse(self.target.parent.exists())
        leftovers = [path.name for path in (self.root / 'seed').iterdir() if path.name.startswith('.checkpoint-assemble-')]
        self.assertEqual(leftovers, [])

    def header_and_manifest(self, final):
        manifest = (final / 'manifest.json').read_bytes()
        header = {'schema': cd.SCHEMA, 'delta_bytes': 0, 'manifest_sha256': hashlib.sha256(manifest).hexdigest(),
                  'seed_manifest_sha256': hashlib.sha256((self.seed / 'manifest.json').read_bytes()).hexdigest()}
        return header, manifest


class PackTest(DeltaCase):
    def test_unchanged_members_are_not_packed_and_changed_and_new_members_are(self):
        final = self.new_checkpoint({'database.dump': b'dump-two', BZ: b'blob-z'}, removed=(BY,))

        summary = cd.pack(final, self.seed, self.delta)

        # The inventory names its own source root, so it changes with every export.
        sent = [BZ, 'database.dump', 'host-inventory.json']
        self.assertEqual(self.tar_names(), [cd.HEADER, 'manifest.json', *sent])
        self.assertEqual((summary['changed'], summary['new'], summary['removed']), (2, 1, 1))
        self.assertEqual(summary['send'], sent)
        expected = sum((final / name).stat().st_size for name in [*sent, 'manifest.json'])
        self.assertEqual(summary['delta_bytes'], expected)
        self.assertGreater(summary['full_bytes'], summary['delta_bytes'])

    def test_a_file_moved_to_a_new_path_is_reused_by_digest_not_packed(self):
        final = self.new_checkpoint({MOVED: b'work in progress'}, removed=(WORK,))

        summary = cd.pack(final, self.seed, self.delta)

        self.assertNotIn(MOVED, self.tar_names())
        self.assertEqual(summary['reused_from_other_path'], 1)
        self.assertIn('host-inventory.json', summary['send'])

    def test_a_changed_nested_manifest_sealed_only_by_the_inventory_is_packed(self):
        final = self.new_checkpoint({NESTED: b'{"nested": 2}'})

        cd.pack(final, self.seed, self.delta)

        self.assertNotIn(NESTED, rc.verify(final)['members'])
        self.assertIn(NESTED, self.tar_names())

    def test_a_source_file_that_no_longer_matches_its_manifest_is_refused_and_no_tar_is_left(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        (final / 'database.dump').write_bytes(b'dump-tampered')

        with self.assertRaisesRegex(StorageError, 'source_mismatch:database.dump'):
            cd.pack(final, self.seed, self.delta)
        self.assertFalse(self.delta.exists())


class AssembleTest(DeltaCase):
    def test_assembly_into_a_fresh_directory_links_the_seed_and_passes_checkpoint_verify(self):
        final = self.new_checkpoint({'database.dump': b'dump-two', BZ: b'blob-z', NESTED: b'{"nested": 2}'},
                                    removed=(BY,))
        cd.pack(final, self.seed, self.delta)

        result = cd.assemble(self.seed, self.delta, self.target)

        self.assertEqual(rc.verify(self.target)['journal_head'], HEAD)
        self.assertEqual(result['target'], str(self.target))
        self.assertEqual((self.target / 'database.dump').read_bytes(), b'dump-two')
        self.assertEqual((self.target / NESTED).read_bytes(), b'{"nested": 2}')
        self.assertFalse((self.target / BY).exists())
        self.assertFalse((self.target / cd.HEADER).exists())
        self.assertTrue((self.target / 'host/worktrees/empty').is_dir())
        # host_inventory.verify refuses any group- or other-accessible directory.
        loose = [p for p in self.target.rglob('*') if p.is_dir() and p.stat().st_mode & 0o077]
        self.assertEqual(loose, [])
        self.assertEqual(os.stat(self.target / BX).st_ino, os.stat(self.seed / BX).st_ino)
        self.assertEqual(cd.sealed_digests(self.target), cd.sealed_digests(final))
        on_disk = sorted(p.relative_to(self.target).as_posix() for p in self.target.rglob('*') if p.is_file())
        self.assertEqual(on_disk, sorted([*cd.sealed_digests(final), 'manifest.json']))
        self.assertEqual(result['unpacked'], 4)
        self.assert_nothing_left_but_target()

    def assert_nothing_left_but_target(self):
        leftovers = [path.name for path in (self.root / 'seed').iterdir() if path.name.startswith('.checkpoint-assemble-')]
        self.assertEqual(leftovers, [])

    def test_assembly_reuses_a_moved_file_from_its_old_seed_path(self):
        final = self.new_checkpoint({MOVED: b'work in progress'}, removed=(WORK,))
        cd.pack(final, self.seed, self.delta)

        cd.assemble(self.seed, self.delta, self.target)

        rc.verify(self.target)
        self.assertEqual(os.stat(self.target / MOVED).st_ino, os.stat(self.seed / WORK).st_ino)

    def test_a_packed_member_whose_digest_does_not_match_the_new_manifest_is_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        header, manifest = self.header_and_manifest(final)
        header['send'] = ['database.dump']
        tar_entries(self.delta, [(cd.HEADER, json.dumps(header).encode()), ('manifest.json', manifest),
                                 ('database.dump', b'dump-forged')])

        with self.assertRaisesRegex(StorageError, 'member_mismatch:database.dump'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_a_forged_nested_manifest_is_refused_against_the_inventory_record(self):
        final = self.new_checkpoint({NESTED: b'{"nested": 2}'})
        header, manifest = self.header_and_manifest(final)
        header['send'] = ['host-inventory.json', NESTED]
        tar_entries(self.delta, [(cd.HEADER, json.dumps(header).encode()), ('manifest.json', manifest),
                                 ('host-inventory.json', (final / 'host-inventory.json').read_bytes()),
                                 (NESTED, b'{"nested": 666}')])

        with self.assertRaisesRegex(StorageError, f'member_mismatch:{NESTED}'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_a_seed_missing_a_member_the_delta_assumes_is_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        cd.pack(final, self.seed, self.delta)
        (self.seed / BX).unlink()

        with self.assertRaisesRegex(StorageError, f'seed_member_missing:{BX}'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_a_seed_file_that_rotted_since_its_manifest_fails_the_checkpoint_verify(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        cd.pack(final, self.seed, self.delta)
        (self.seed / BX).write_bytes(b'bit-rot')

        with self.assertRaises(rc.CheckpointVerificationError) as caught:
            cd.assemble(self.seed, self.delta, self.target)
        self.assertEqual([item['member'] for item in caught.exception.problems], [BX])
        self.assert_nothing_left()

    def test_a_delta_packed_against_a_different_seed_is_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        other = make_checkpoint(self.root / 'other', {**SEED_FILES, 'roles.sql': b'other-roles'})
        cd.pack(final, other, self.delta)

        with self.assertRaisesRegex(StorageError, 'seed_mismatch'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_paths_escaping_the_checkpoint_are_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        header, manifest = self.header_and_manifest(final)
        for name in ('../escaped', '/tmp/escaped', 'blobs/../../escaped'):
            with self.subTest(name=name):
                header['send'] = [name]
                tar_entries(self.delta, [(cd.HEADER, json.dumps(header).encode()), ('manifest.json', manifest),
                                         (name, b'payload')])
                with self.assertRaisesRegex(StorageError, 'path_invalid'):
                    cd.assemble(self.seed, self.delta, self.target)
                self.assert_nothing_left()
                self.assertFalse((self.root / 'seed' / 'escaped').exists())
                self.assertFalse((self.root / 'escaped').exists())
                self.delta.unlink()

    def test_a_link_member_in_the_delta_is_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        header, manifest = self.header_and_manifest(final)
        header['send'] = ['database.dump']
        link = tarfile.TarInfo('database.dump')
        link.type, link.linkname = tarfile.SYMTYPE, '/etc/passwd'
        tar_entries(self.delta, [(cd.HEADER, json.dumps(header).encode()), ('manifest.json', manifest),
                                 ('database.dump', link)])

        with self.assertRaisesRegex(StorageError, 'member_not_regular:database.dump'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_a_member_the_header_did_not_announce_is_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        header, manifest = self.header_and_manifest(final)
        header['send'] = ['database.dump']
        tar_entries(self.delta, [(cd.HEADER, json.dumps(header).encode()), ('manifest.json', manifest),
                                 ('database.dump', b'dump-two'), ('blobs/extra', b'extra')])

        with self.assertRaisesRegex(StorageError, 'member_unexpected:blobs/extra'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_a_manifest_member_path_outside_the_checkpoint_is_refused(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        manifest = json.loads((final / 'manifest.json').read_text())
        manifest['members']['../escaped'] = {'sha256': 'c' * 64}
        body = json.dumps(manifest).encode()
        header, _ = self.header_and_manifest(final)
        header.update(send=[], manifest_sha256=hashlib.sha256(body).hexdigest())
        tar_entries(self.delta, [(cd.HEADER, json.dumps(header).encode()), ('manifest.json', body)])

        with self.assertRaisesRegex(StorageError, 'path_invalid'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()

    def test_an_occupied_target_is_refused_and_left_untouched(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        cd.pack(final, self.seed, self.delta)
        self.target.mkdir(parents=True)

        with self.assertRaisesRegex(StorageError, 'target_occupied'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_identical_new_files_travel_once_and_are_linked_at_assembly(self):
        final = self.new_checkpoint({'host/runs/r1/bundle': b'same-bundle', 'host/runs/r2/bundle': b'same-bundle'})

        summary = cd.pack(final, self.seed, self.delta)
        cd.assemble(self.seed, self.delta, self.target)

        bundles = [name for name in self.tar_names() if name.endswith('bundle')]
        self.assertEqual(bundles, ['host/runs/r1/bundle'])
        self.assertEqual(summary['duplicates_of_sent_files'], 1)
        rc.verify(self.target)
        self.assertEqual(os.stat(self.target / 'host/runs/r1/bundle').st_ino,
                         os.stat(self.target / 'host/runs/r2/bundle').st_ino)

    def test_a_checkpoint_that_passes_verify_but_fails_the_restore_preflight_is_refused(self):
        # The manifest seals this blob, but restore also requires a blob's name to be its digest.
        final = self.new_checkpoint({'blobs/' + 'c' * 64: b'not the named digest'})
        cd.pack(final, self.seed, self.delta)
        rc.verify(final)

        with self.assertRaisesRegex(StorageError, 'checkpoint_blob_digest_mismatch'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()


def large_body(seed_byte):
    """A 1.5 MiB body that compresses badly, like a git pack."""
    blocks, state = [], hashlib.sha256(bytes([seed_byte])).digest()
    for _ in range(3 * cd.PATCH_MINIMUM_BYTES // 2 // len(state)):
        state = hashlib.sha256(state).digest()
        blocks.append(state)
    return b''.join(blocks)


class PatchTest(DeltaCase):
    def setUp(self):
        super().setUp()
        self.old_dump = large_body(1)
        self.seed = make_checkpoint(self.root / 'seed2' / 'checkpoint', {**SEED_FILES, 'database.dump': self.old_dump})
        self.delta = self.root / 'seed2' / 'delta.tar'
        self.new_dump = self.old_dump[:4096] + b'new rows appended in the middle' + self.old_dump[4096:]

    def assert_nothing_left(self):
        self.assertFalse(self.target.exists())
        leftovers = [path.name for path in (self.root / 'seed2').iterdir() if path.name.startswith('.checkpoint-')]
        self.assertEqual(leftovers, [])

    def test_a_large_changed_file_travels_as_a_binary_delta_and_is_rebuilt_exactly(self):
        final = self.new_checkpoint({'database.dump': self.new_dump})

        summary = cd.pack(final, self.seed, self.delta, basis=self.seed)
        cd.assemble(self.seed, self.delta, self.target)

        self.assertEqual(summary['patched'], 1)
        self.assertLess(summary['tar_bytes'], len(self.new_dump) // 10)
        self.assertEqual((self.target / 'database.dump').read_bytes(), self.new_dump)
        rc.verify(self.target)

    def test_a_local_basis_that_differs_from_the_seed_sends_the_whole_file(self):
        final = self.new_checkpoint({'database.dump': self.new_dump})
        basis = make_checkpoint(self.root / 'stale-basis', {**SEED_FILES, 'database.dump': large_body(2)})

        summary = cd.pack(final, self.seed, self.delta, basis=basis)
        cd.assemble(self.seed, self.delta, self.target)

        self.assertEqual(summary['patched'], 0)
        self.assertGreater(summary['tar_bytes'], len(self.new_dump))
        rc.verify(self.target)

    def test_a_seed_basis_that_rotted_rebuilds_the_wrong_bytes_and_is_refused(self):
        final = self.new_checkpoint({'database.dump': self.new_dump})
        cd.pack(final, self.seed, self.delta, basis=self.seed)
        rotted = bytearray(self.old_dump)
        rotted[100] ^= 0xff
        (self.seed / 'database.dump').write_bytes(bytes(rotted))

        with self.assertRaisesRegex(StorageError, 'member_mismatch:database.dump'):
            cd.assemble(self.seed, self.delta, self.target)
        self.assert_nothing_left()


class BinaryDeltaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, name, body):
        (self.root / name).write_bytes(body)
        return self.root / name

    def rebuild(self, old, compressed):
        output = io.BytesIO()
        digest = bd.apply(old, compressed, output)
        self.assertEqual(digest, hashlib.sha256(output.getvalue()).hexdigest())
        return output.getvalue()

    def test_a_file_that_starts_with_text_is_still_diffed_as_binary_and_round_trips(self):
        refs = b''.join(b'%040x refs/heads/branch-%d\n' % (n, n) for n in range(400))
        old = self.write('old', b'# v2 git bundle\n' + refs + b'\n' + large_body(3))
        new_body = b'# v2 git bundle\n' + refs + b'%040x refs/heads/new\n' % 7 + b'\n' + large_body(3) + b'tail'
        new = self.write('new', new_body)

        compressed = bd.create(old, new)

        self.assertIsNotNone(compressed)
        self.assertLess(len(compressed), 10_000)
        self.assertEqual(self.rebuild(old, compressed), new_body)

    def test_a_delta_against_a_basis_of_another_size_is_refused(self):
        old = self.write('old', large_body(4))
        new = self.write('new', large_body(4) + b'more')
        compressed = bd.create(old, new)
        self.write('old', large_body(4)[:-1])

        with self.assertRaisesRegex(StorageError, 'binary_delta_size_mismatch'):
            bd.apply(old, compressed, io.BytesIO())

    def test_a_truncated_or_corrupt_delta_is_refused(self):
        old = self.write('old', large_body(5))
        new = self.write('new', large_body(5)[:5000] + b'insert' + large_body(5)[5000:])
        compressed = bd.create(old, new)
        delta = zlib.decompress(compressed)

        for broken in (compressed[:-5], zlib.compress(delta[:-3]), zlib.compress(delta + b'\x00'), b'not zlib'):
            with self.subTest(size=len(broken)):
                with self.assertRaisesRegex(StorageError, 'binary_delta_invalid'):
                    bd.apply(old, broken, io.BytesIO())


class ToolTest(DeltaCase):
    def run_tool(self, *args):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'tools' / 'checkpoint_delta.py'), *map(str, args)],
                              capture_output=True, text=True, timeout=60)

    def test_plan_pack_and_assemble_round_trip_through_the_tool(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})

        planned = self.run_tool('plan', '--checkpoint', final, '--seed', self.seed)
        packed = self.run_tool('pack', '--checkpoint', final, '--seed', self.seed, '--output', self.delta)
        assembled = self.run_tool('assemble', '--seed', self.seed, '--delta', self.delta, '--target', self.target)

        self.assertEqual((planned.returncode, packed.returncode, assembled.returncode), (0, 0, 0), packed.stderr)
        self.assertEqual(json.loads(planned.stdout)['send_files'], 2)
        self.assertIn('delta_upload_seconds', json.loads(packed.stdout))
        self.assertTrue(json.loads(assembled.stdout)['ok'])
        rc.verify(self.target)

    def test_a_refused_assembly_exits_nonzero_with_the_error_code(self):
        final = self.new_checkpoint({'database.dump': b'dump-two'})
        cd.pack(final, self.seed, self.delta)
        (self.seed / 'roles.sql').unlink()

        result = self.run_tool('assemble', '--seed', self.seed, '--delta', self.delta, '--target', self.target)

        self.assertEqual(result.returncode, 1)
        self.assertIn('seed_member_missing:roles.sql', json.loads(result.stdout)['error'])
        self.assertFalse(self.target.exists())


if __name__ == '__main__':
    unittest.main()
