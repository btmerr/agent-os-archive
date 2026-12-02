"""Native Library section search, exact read, and Attach to Work."""
import unittest
from uuid import uuid4

from tests import test_library_source_http as source_http

RESEARCH = """---
title: Retry research
fetched: 2026-09-01
reverify: 30
---
# Retry research

## Backoff
Use capped exponential backoff for provider retries.

## Progress
Preserve completed steps after an interruption.
"""


class LibrarySectionsTest(unittest.TestCase):
    setUp = source_http.LibrarySourceHTTPTest.setUp
    request = source_http.LibrarySourceHTTPTest.request

    def write_sources(self):
        folder = self.active['root'] / 'sources'
        (folder / 'research.md').write_text(RESEARCH)
        (folder / 'old.md').write_text('---\ncorpus_status: superseded\n---\n# Old retry note\n\n## Backoff\nRetry immediately forever.\n')
        (folder / 'legacy.md').write_text('# Legacy retry plan\n\n## Backoff\nRetry backoff was never capped.\n')
        (folder / 'current.md').write_text('---\nsupersedes: legacy.md\n---\n# Current retry plan\n\n## Backoff\nFollow the capped backoff research.\n')
        return folder

    def search(self, query, include='', **kwargs):
        status, page, _ = self.request('/library/sections?q=' + query + ('&include=' + include if include else ''), **kwargs)
        self.assertEqual(status, 200, page)
        return page

    def test_search_shows_provenance_and_hides_superseded_by_default(self):
        self.write_sources()
        page = self.search('backoff')
        paths = [s['path'] for s in page['sections']]
        self.assertEqual(set(paths), {'research.md', 'current.md'})
        hit = next(s for s in page['sections'] if s['path'] == 'research.md')
        self.assertEqual(hit['heading'], 'Retry research › Backoff')
        self.assertEqual(hit['fetched'], '2026-09-01')
        self.assertEqual(hit['reverify_due'], '2026-10-01')
        self.assertEqual(hit['corpus_status'], 'current')
        self.assertFalse(hit['superseded'])
        self.assertTrue(hit['modified_at'])
        self.assertTrue(hit['digest'].startswith('sha256:'))
        self.assertIn('capped exponential backoff', hit['excerpt'])
        self.assertNotIn('text', hit)
        self.assertEqual(page['hidden_by_default'], 2)
        hidden = self.search('backoff', 'superseded')['sections']
        self.assertEqual({s['path'] for s in hidden}, {'old.md', 'legacy.md'})
        self.assertTrue(all(s['superseded'] for s in hidden))
        self.assertEqual(len(self.search('backoff', 'all')['sections']), 4)
        self.assertEqual(self.request('/library/sections?include=everything')[0], 400)
        self.assertEqual({s['path'] for s in self.search('backoff', agent=True)['sections']}, {'research.md', 'current.md'})

    def test_exact_section_read(self):
        self.write_sources()
        hit = next(s for s in self.search('interruption')['sections'] if s['path'] == 'research.md')
        status, section, _ = self.request('/library/sections/' + hit['id'])
        self.assertEqual(status, 200, section)
        self.assertEqual(section['text'], 'Preserve completed steps after an interruption.')
        self.assertEqual((section['heading'], section['digest']), ('Retry research › Progress', hit['digest']))
        self.assertEqual(self.request('/library/sections/' + '0' * 32)[0], 404)
        self.assertEqual(self.request('/library/sections/not-a-section')[0], 400)

    def test_attach_records_digest_and_detects_a_changed_section(self):
        folder = self.write_sources()
        graph = self.active['graph']
        work = graph.put_node('Conversation', dict(title='Retry exploration', turns=[]), {'creator': str(graph.scope.principal)})
        hit = next(s for s in self.search('backoff')['sections'] if s['path'] == 'research.md')
        body = dict(request_id=str(uuid4()), section_id=hit['id'], digest=hit['digest'], target=work.id, note='Use this retry limit.')
        self.assertEqual(self.request('/library/sections/attach', {**body, 'digest': 'sha256:' + '0' * 64})[0], 409)
        status, saved, _ = self.request('/library/sections/attach', body)
        self.assertEqual(status, 200, saved)
        self.assertFalse(saved['already_attached'])
        self.assertEqual(self.request('/library/sections/attach', body)[1], {**saved, 'already_attached': True})
        self.assertEqual(self.request('/library/sections/attach', {**body, 'note': 'Different'})[0], 409)
        self.assertEqual(self.request('/library/sections/attach', {**body, 'target': str(uuid4())})[0], 409)
        self.assertEqual(graph.head_of(work.id).id, work.id)
        refs = self.request('/library/work-references?target=' + work.id)[1]['references']
        self.assertEqual(len(refs), 1)
        self.assertEqual((refs[0]['status'], refs[0]['digest'], refs[0]['path']), ('current', hit['digest'], 'research.md'))
        (folder / 'research.md').write_text(RESEARCH.replace('capped exponential', 'uncapped'))
        ref = self.request('/library/work-references?target=' + work.id)[1]['references'][0]
        self.assertEqual(ref['status'], 'changed')
        self.assertEqual(ref['digest'], hit['digest'])
        self.assertNotEqual(ref['current_digest'], hit['digest'])
        self.assertIn('capped exponential backoff', ref['attached_text'])
        self.assertEqual(self.request('/library/sections/attach', {**body, 'request_id': str(uuid4())})[0], 409)

    def test_other_principals_are_refused(self):
        self.write_sources()
        graph = self.active['graph']
        work = graph.put_node('Conversation', dict(title='Retry exploration', turns=[]), {'creator': str(graph.scope.principal)})
        hit = self.search('backoff')['sections'][0]
        body = dict(request_id=str(uuid4()), section_id=hit['id'], digest=hit['digest'], target=work.id)
        for agent in (False, True):
            self.assertIn(self.request('/library/sections?q=backoff', agent=agent, role='outsider')[0], (401, 403))
            self.assertIn(self.request('/library/sections/' + hit['id'], agent=agent, role='outsider')[0], (401, 403))
            self.assertIn(self.request('/library/sections/attach', body, agent=agent, role='outsider')[0], (401, 403))
            self.assertIn(self.request('/library/work-references?target=' + work.id, agent=agent, role='outsider')[0], (401, 403))
        self.assertEqual(self.request('/library/sections/attach', body, agent=True, role='reader')[0], 403)
        self.assertEqual(self.request('/library/sections/attach', body, role='writer')[0], 403)
        self.assertEqual(self.request('/library/sections/attach', body, csrf=False)[0], 403)
        attached = lambda: [n for n in graph.nodes_of_type('Evidence', limit=1000) if n.payload.get('kind') == 'library.section_attachment']
        self.assertEqual(attached(), [])
        status, saved, _ = self.request('/library/sections/attach', body, agent=True)
        self.assertEqual(status, 200, saved)
        self.assertEqual([n.id for n in attached()], [saved['attachment_id']])


if __name__ == '__main__':
    unittest.main()
