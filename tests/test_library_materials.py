"""Read-only catalog behavior and filesystem rejection paths; disposable roots."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from agentos.library_materials import (
    MAX_BYTES, MaterialError, MaterialsCatalog, configured_sources,
)


class MaterialsTest(unittest.TestCase):
    def test_browser_markdown_renderer(self):
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Node.js is required for the Library renderer proof')
        result = subprocess.run([node, '--test', str(Path(__file__).with_suffix('.mjs'))],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / 'notes'
        self.source.mkdir()
        self.catalog = MaterialsCatalog([dict(id='notes', name='Local notes',
                                             root=str(self.source), mode='folder')])

    def write(self, path, text):
        target = self.source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        return target

    def test_search_full_content_preview_and_version(self):
        path = self.write('plans/2026-09-21-plan.md', '# Clear title\n\nA plan.\n\nNeedle beyond the summary.')
        listing = self.catalog.list(query='needle summary')
        self.assertEqual(listing['total'], 1)
        row = listing['materials'][0]
        self.assertEqual((row['title'], row['category']), ('Clear title', 'Plan'))
        self.assertNotIn('text', row)
        self.assertIn('Needle', row['description'])
        self.assertIn('Needle', self.catalog.get(row['id'], row['digest'])['text'])
        path.write_text('# New source\n')
        with self.assertRaises(MaterialError) as caught:
            self.catalog.get(row['id'], row['digest'])
        self.assertEqual(caught.exception.status, 409)
        path.unlink()
        with self.assertRaises(MaterialError) as caught:
            self.catalog.get(row['id'], row['digest'])
        self.assertEqual(caught.exception.status, 404)

    def test_tracked_source_never_runs_repository_hooks(self):
        repo = self.root / 'tracked'
        subprocess.run(['/usr/bin/git', 'init', '--quiet', str(repo)], check=True)
        (repo / 'docs').mkdir()
        (repo / 'docs/approved.md').write_text('# Approved\n')
        (repo / 'docs/untracked.md').write_text('# Not registered\n')
        subprocess.run(['/usr/bin/git', '-C', str(repo), 'add', 'docs/approved.md'], check=True)
        marker = self.root / 'hook-ran'
        hook = self.root / 'fsmonitor-hook'
        hook.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
        hook.chmod(0o700)
        subprocess.run(['/usr/bin/git', '-C', str(repo), 'config', 'core.fsmonitor', str(hook)], check=True)
        catalog = MaterialsCatalog([dict(id='tracked', name='Tracked', root=str(repo), mode='tracked')])
        self.assertEqual([d['title'] for d in catalog.list()['materials']], ['Approved'])
        self.assertFalse(marker.exists())

    def test_explicit_membership_symlinks_and_non_markdown(self):
        outside = self.root / 'private.md'
        outside.write_text('private')
        self.write('valid.md', '# Visible\n')
        self.write('.hidden.md', 'hidden')
        self.write('credentials.json', '{"secret":true}')
        (self.source / 'escape.md').symlink_to(outside)
        (self.source / 'nested').symlink_to(self.root, target_is_directory=True)
        listing = self.catalog.list()
        self.assertEqual(listing['total'], 1)
        self.assertEqual(listing['sources'][0]['skipped'], 2)
        self.assertEqual({x['path'] for x in listing['sources'][0]['exclusions']},
                         {'credentials.json', 'escape.md'})
        with self.assertRaises(MaterialError):
            self.catalog.get('../private.md', 'anything')
        self.assertEqual(MaterialsCatalog([]).list()['materials'], [])

    def test_pagination_filter_and_oversized_coverage(self):
        for number in range(43):
            self.write(f'notes/{number:02}.md', f'# Note {number}\n')
        self.write('oversized.md', 'x' * (MAX_BYTES + 1))
        first = self.catalog.list(category='Note')
        second = self.catalog.list(category='Note', offset=first['next_offset'])
        self.assertEqual((len(first['materials']), len(second['materials'])), (40, 3))
        self.assertFalse({x['id'] for x in first['materials']} & {x['id'] for x in second['materials']})
        self.assertEqual(first['sources'][0]['skipped'], 0)
        self.assertEqual(first['sources'][0]['unsupported'], 1)
        partial = next(d for d in self.catalog.scan()[0] if d['path'] == 'oversized.md')
        self.assertEqual(partial['extraction_status'], 'partial')
        self.assertFalse(partial['reviewable'])
        self.assertEqual(self.catalog.list(query='" OR *') ['total'], 0)

    def test_project_scope_and_revocation(self):
        config = self.root / 'library-sources.json'
        config.write_text(json.dumps(dict(version=1, projects={'w/p': self.catalog.sources})))
        config.chmod(0o600)
        service = SimpleNamespace(state_root=self.root, graph=SimpleNamespace(
            project='p', scope=SimpleNamespace(workspace='w')))
        self.assertEqual(len(configured_sources(service)), 1)
        service.graph.project = 'other'
        self.assertEqual(configured_sources(service), [])
        service.graph.project = 'p'
        config.write_text(json.dumps(dict(version=1, projects={})))
        self.assertEqual(configured_sources(service), [])
        config.chmod(0o644)
        with self.assertRaises(MaterialError):
            configured_sources(service)

    def test_unavailable_source_does_not_hide_other_sources(self):
        self.write('ok.md', '# Available\n')
        self.catalog.sources.append(dict(id='missing',name='Missing',mode='folder',root=str(self.root/'absent')))
        payload = self.catalog.list()
        self.assertEqual(payload['total'], 1)
        self.assertTrue(payload['sources'][1]['error'])
