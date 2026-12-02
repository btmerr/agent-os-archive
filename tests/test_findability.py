"""Socket-free search contracts over three repositories and 444 product records."""
import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from agentos import findability, findability_http, library_sections, product_core, server
from agentos.ids import ulid
from agentos.library_materials import MaterialError, MaterialsCatalog
from agentos.library_source_adapters import document_from_bytes
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.work_product import WorkProduct
from agentos.workflow import ObservedEvent, WorkflowCommand
from tests.factories import make_service
from tests.native_case import NativeCase, refuse_sqlite_graph
from tools.postgres_rehearsal import scoped_identity


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


#: Workflow steps from SPEC_READY to each seeded Build state.
BUILD_STEPS = {'RUNNING': (('APPROVED', 'approve'), ('RUNNING', 'launch')),
               'CANCELLED': (('CANCELLED', 'cancel'),)}


class FindabilitySeed(NativeCase):
    """444 records seeded once per class on the class's own database.

    The check machines are much slower than a laptop, so each class seeds
    once and its tests share the seed. Tests that write to the graph live in
    classes of their own.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._seed_class()
        except BaseException:
            cls._close_seed()
            super().tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._close_seed()
        super().tearDownClass()

    @classmethod
    def _close_seed(cls):
        seed = cls.__dict__.get('_seed')
        if seed is not None:
            seed.close()

    @classmethod
    def _seed_class(cls):
        cls._seed = ExitStack()
        cls.scratch = cls._seed.enter_context(tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT')))
        cls.root = Path(cls.scratch)
        cls.scope, _reader, cls.project, _private = scoped_identity(cls.admin, cls.__qualname__)
        cls.class_database = Database(cls.runtime_dsn)
        cls._seed.callback(cls.class_database.close)
        cls.class_graph = ProjectGraph(cls.class_database, cls.scope, cls.project)
        cls.host = IdentityAdmin(cls.admin).host(cls.scope.workspace, 'findability fixture')
        graph = cls.class_graph
        service = cls.native_service(cls.root, cls._seed.callback)
        cls.workflow = WorkflowStore(cls.class_database)
        cls.sources = [dict(id=name, name=name, mode='worktree', root='/repos/' + name)
                       for name in ('one', 'two', 'three')]
        cls.documents, cls.work_ids, cls.build_ids, cls.memory_ids = [], [], [], []
        # The Builds are recorded first: they are older than the Work, as
        # their October mission rows were in the SQLite fixture.
        for index in range(111):
            source = cls.sources[index % 3]
            build_title = 'Known Build beyond page one' if index == 0 else 'Common title'
            cls.build_ids.append(cls._build(build_title, dict(root=source['root'], slug=source['id']),
                                            'RUNNING' if index % 2 else 'CANCELLED'))
        for index in range(111):
            cls._seed_record(graph, service, index)
        cls._seed_histories(graph, service)

    @classmethod
    def native_service(cls, state_root, cleanup):
        """A service on the class's seeded graph; ``cleanup`` closes it."""
        persistence = PostgresServicePersistence(
            cls.class_graph, blobs=BlobStore(cls.root / 'blobs'), host=cls.host, notification_channels=[])
        cleanup(persistence.notifier.close)
        return make_service(cls.class_graph, state_root, persistence=persistence)

    @classmethod
    def _build(cls, goal, repository, state):
        """A Build recorded through the workflow and moved to ``state``."""
        graph = cls.class_graph
        mission_id = ulid()
        cls.workflow.create(graph.scope, graph.project, mission_id=mission_id, goal=goal, key=mission_id,
                            mission_payload=dict(goal=goal, repository=repository))
        for version, (to_state, trigger) in enumerate(BUILD_STEPS[state]):
            request = WorkflowCommand if version == 0 else ObservedEvent
            cls.workflow.apply(graph.scope, graph.project, request(
                mission_id=mission_id, to_state=to_state, trigger=trigger, expected_version=version),
                key=f'{mission_id}:{version}')
        return mission_id

    @classmethod
    def _seed_record(cls, graph, service, index):
        source = cls.sources[index % 3]
        title = 'Common title'
        work_title = 'Known Work beyond page one' if index == 0 else title
        document = WorkProduct.creation_document(work_title)
        idea = service.queue_idea(work_title, source['root'], 'test', work_revision=document)
        cls.work_ids.append('idea-' + idea['id'])
        title = 'Known Library beyond page one' if index == 0 else title
        raw = f'---\ntitle: {title}\n---\n# {title}\n\n## Detail\nsectiononlyneedle {index}\n'
        doc = document_from_bytes(source, f'doc-{index}.md', raw.encode(), modified=index + 1)
        doc.update(retained=index == 0, original_status='available')
        cls.documents.append(doc)
        statement = 'Known Knowledge beyond page one' if index == 0 else 'Common knowledge'
        memory = service.record_memory(statement=statement, repo_root=source['root'], actor='test')
        cls.memory_ids.append(memory['id'])

    @classmethod
    def _seed_histories(cls, graph, service):
        current = graph.require(cls.work_ids[1].removeprefix('idea-'))
        memory = cls.memory_ids[1]
        for index in range(45):
            payload = copy.deepcopy(current.payload)
            payload['work_revision']['title'] = f'Obsolete history {index}'
            _, current = service.append_idea_revision(current.id, expected_digest=current.digest,
                payload=payload, actor='test')
            record = service.record_memory(statement=f'Obsolete fact {index}', repo_root='/repos/two',
                supersedes=memory, actor='test')
            memory = record['id']
        payload = copy.deepcopy(current.payload)
        payload['work_revision']['title'] = 'Current long history'
        service.append_idea_revision(current.id, expected_digest=current.digest, payload=payload, actor='test')
        service.record_memory(statement='Current durable fact', repo_root='/repos/two',
            supersedes=memory, actor='test')
        visual = graph.put_node('Evidence', dict(kind='visual', title='Accepted direction',
            raw='SECRET VISUAL BODY', description='SECRET VISUAL DESCRIPTION'), {'creator': 'test'})
        graph.put_node('Event', dict(kind='visual.accepted', visual_id=visual.id,
            source_build_id=cls.build_ids[2]), {'creator': 'owner'})
        graph.put_node('Event', dict(kind='owner.accepted', mission_id=cls.build_ids[3]), {'creator': 'owner'})
        cls.visual_id = visual.id

    def setUp(self):
        # The seeded graph is shared by the class; no per-test identity.
        self.temp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name)
        self.graph = self.class_graph
        self.service = self.native_service(path, self.addCleanup)
        self.docs = copy.deepcopy(self.documents)
        self.coverage = [dict(id=s['id'], status='connected') for s in self.sources]
        self.catalog = SimpleNamespace(sources=copy.deepcopy(self.sources),
            scan=lambda: (self.docs, self.coverage))

    def search(self, query='', **kwargs):
        return findability.search(self.service, self.catalog, query=query, **kwargs)

    def add_asset(self, name, **fields):
        source = self.sources[0]
        doc = document_from_bytes(source, name, b'ASSET BODY', modified=1)
        doc.update(original_status='available', **fields)
        self.docs.append(doc)
        return doc


class FindabilityTest(FindabilitySeed):
    """Read-only search contracts; they share one seed."""

    def test_known_titles_beyond_first_product_pages(self):
        self.assertGreater(len(self.work_ids) + len(self.build_ids) + len(self.documents), 300)
        cases = [('Known Work beyond page one', self.work_ids[0]),
                 ('Known Build beyond page one', self.build_ids[0]),
                 ('Known Library beyond page one', self.documents[0]['id']),
                 ('Known Knowledge beyond page one', self.memory_ids[0])]
        for query, ident in cases:
            with self.subTest(query=query):
                page = self.search(query, limit=5)
                self.assertIn(ident, [r['id'] for r in page['rows']])
                self.assertEqual(page['status'], 'ok')

    def test_duplicates_have_required_metadata_and_facets(self):
        page = self.search('Common title', limit=100)
        self.assertGreater(page['total'], 300)
        self.assertEqual(set(page['counts']['repository']), {'/repos/one', '/repos/two', '/repos/three'})
        self.assertEqual(set(page['groups']), {'Work', 'Builds', 'Library'})
        for row in page['rows']:
            with self.subTest(ident=row['id']):
                self.assertTrue(row['short_id'])
                self.assertLessEqual(len(row['short_id']), 8)
                self.assertTrue(row['recorded_at'])
                self.assertTrue(row['repository']['root'])
                self.assertTrue(row['state'])
                self.assertTrue(row['type'])
                if row['group'] != 'Library':
                    self.assertEqual(row['sections'], [])
        self.assertEqual(len({r['short_id'] for r in page['rows']}), len(page['rows']))

    def test_filters_and_restorable_view(self):
        all_rows = self.search('Common title')['total']
        filters = [dict(repository='/repos/one'), dict(state='candidate'), dict(type='build')]
        for filters_applied in filters:
            with self.subTest(filters=filters_applied):
                page = self.search('Common title', **filters_applied)
                self.assertGreater(page['total'], 0)
                self.assertLess(page['total'], all_rows)
        page = self.search('Common title', repository='one', state='candidate', type='document',
            offset=2, limit=7, selected=self.documents[3]['id'])
        self.assertEqual(page['view_state'], dict(q='Common title', repository='one', state='candidate',
            type='document', offset=2, limit=7, selected=self.documents[3]['id']))
        self.assertEqual(page['counts']['state'], {'candidate': page['total']})
        self.assertEqual(page['counts']['type'], {'document': page['total']})
        self.assertTrue(all(r['repository']['slug'] == 'one' for r in page['rows']))

    def test_retained_and_accepted_rank_before_new_candidates(self):
        retained = self.docs[0]
        retained.update(title='Common title', modified_at='2000-01-01T00:00:00Z')
        candidate = self.docs[3]
        candidate.update(title='Common title', modified_at='2099-01-01T00:00:00Z')
        page = self.search('Common title', limit=100)
        self.assertEqual({r['id'] for r in page['rows'][:3]},
            {retained['id'], self.build_ids[2], self.build_ids[3]})
        self.assertLess([r['id'] for r in page['rows']].index(retained['id']),
            [r['id'] for r in page['rows']].index(candidate['id']))

    def test_exact_title_then_recency_within_retention_tier(self):
        self.docs[3].update(title='Common title extended', modified_at='2099-01-01T00:00:00Z')
        self.docs[6].update(title='Common title', modified_at='2098-01-01T00:00:00Z')
        page = self.search('Common title', type='document', repository='one', limit=100)
        ids = [r['id'] for r in page['rows']]
        self.assertLess(ids.index(self.docs[6]['id']), ids.index(self.docs[3]['id']))
        self.assertEqual(page['rows'][0]['id'], self.docs[6]['id'])

    def test_supporting_assets_nested_under_document_or_build(self):
        image = self.add_asset('diagram.png')
        attachment = self.add_asset('details.pdf')
        build_attachment = self.add_asset('build.txt', parent_build_id=self.build_ids[0])
        self.docs[0]['raw'] += '\n![Diagram](diagram.png)\n[Attachment](details.pdf)\n'
        page = self.search('Known Library beyond page one')
        parent = next(r for r in page['rows'] if r['id'] == self.docs[0]['id'])
        self.assertEqual({a['id'] for a in parent['assets']}, {image['id'], attachment['id']})
        build = self.search('Known Build beyond page one', type='build')['rows'][0]
        self.assertEqual(build['assets'][0]['id'], build_attachment['id'])
        visual = self.search('Accepted direction')['rows'][0]
        self.assertEqual(visual['id'], self.build_ids[2])
        self.assertEqual(visual['assets'][0]['id'], self.visual_id)
        self.assertEqual(self.search('diagram')['rows'][0]['id'], parent['id'])
        self.assertEqual(self.search('diagram', type='image')['rows'][0]['id'], parent['id'])

    def test_orphan_images_are_grouped_and_cycles_do_not_drop_material(self):
        orphan = self.add_asset('orphan.png')
        self.docs[3]['parent_id'] = self.docs[6]['id']
        self.docs[6]['parent_id'] = self.docs[3]['id']
        page = self.search('orphan')
        self.assertEqual(page['rows'][0]['type'], 'assets')
        self.assertEqual(page['rows'][0]['assets'][0]['id'], orphan['id'])
        ids = [r['id'] for r in self.search('Common title', type='document', repository='one', limit=100)['rows']]
        self.assertIn(self.docs[3]['id'], ids)
        self.assertIn(self.docs[6]['id'], ids)

    def test_long_histories_resolve_to_current_heads(self):
        self.assertEqual(self.search('Current long history')['rows'][0]['id'], self.work_ids[1])
        self.assertEqual(self.search('Current durable fact')['total'], 1)
        self.assertEqual(self.search('Obsolete history')['total'], 0)
        self.assertEqual(self.search('Obsolete fact')['total'], 0)

    def test_section_search_pages_and_never_returns_excerpts(self):
        page = self.search('sectiononlyneedle', type='document', limit=100)
        self.assertEqual(page['total'], 111)
        self.assertEqual(len(page['rows']), 100)
        self.assertNotIn('excerpt', json.dumps(page))
        later = self.search('sectiononlyneedle', offset=100)
        self.assertEqual(later['total'], 111)
        self.assertEqual(len(later['rows']), 11)
        for row in page['rows'] + later['rows']:
            self.assertEqual(row['freshness'], 'fresh')
            self.assertEqual(len(row['sections']), 1)
            self.assertEqual(set(row['sections'][0]), {'id', 'heading', 'path', 'digest'})
        self.assertTrue(all(row['sections'] == [] for row in self.search()['rows']))

    def test_empty_and_unavailable_are_distinct(self):
        empty = self.search('nothingmatches987')
        self.assertEqual(empty['status'], 'empty')
        missing = MaterialsCatalog([dict(id='lost', name='Lost checkout', mode='folder',
            root=str(Path(self.temp.name) / 'missing'))])
        unavailable = findability.search(self.service, missing, query='nothingmatches987')
        self.assertEqual(unavailable['status'], 'source_unavailable')
        self.assertNotEqual(empty['next_action'], unavailable['next_action'])
        self.assertTrue(empty['next_action'])
        self.assertEqual(self.search('nothingmatches987', repository='/repos/one')['status'], 'empty')

    def test_payload_is_metadata_even_for_available_sources(self):
        self.docs[0].update(raw=self.docs[0]['raw'] + '\nSECRET BODY\n',
            description='SECRET DESCRIPTION', original_bytes=b'SECRET BYTES', saved_text='SECRET SAVED')
        page = self.search('Known Library beyond page one')
        encoded = json.dumps(page)
        self.assertNotIn('SECRET', encoded)
        self.assertNotIn('sectiononlyneedle', encoded)
        for key in ('raw', 'text', 'body', 'original_bytes', 'original_ref', 'source_statement'):
            self.assertNotIn('"' + key + '"', encoded)

    def test_limits_offsets_and_validation(self):
        page = self.search(limit=product_core.MAX_LIMIT + 1000)
        self.assertEqual(page['view_state']['limit'], product_core.MAX_LIMIT)
        self.assertEqual(len(page['rows']), product_core.MAX_LIMIT)
        later = self.search(offset=page['total'] + 100, selected='saved-selection')
        self.assertEqual(later['rows'], [])
        self.assertEqual(later['status'], 'empty')
        self.assertEqual(later['view_state']['selected'], 'saved-selection')
        for kwargs in (dict(offset=-1), dict(offset='bad'), dict(limit=0), dict(limit='bad')):
            with self.subTest(kwargs=kwargs), self.assertRaises(MaterialError):
                self.search(**kwargs)
        with self.assertRaises(MaterialError):
            self.search('x' * 301)

    def test_http_routes_auth_parameters_and_json_without_sockets(self):
        routes = findability_http.routes('GET')
        self.assertEqual(findability_http.routes('POST'), [])
        self.assertEqual(len(routes), 2)
        for method, pattern, handler, auth in routes:
            with self.subTest(path=pattern.pattern):
                self.assertIn((method, pattern, handler, auth), server._GET_ROUTES)
                expected = server._AUTH_AGENT if '/agent/' in pattern.pattern else server._AUTH_BROWSER
                self.assertEqual(auth, expected)
                parsed = urlsplit(pattern.pattern + '?q=Common+title&repository=one&state=candidate&type=document&offset=1&limit=999&selected=chosen')
                request = SimpleNamespace(_send_json=lambda payload, status=200: captured.append((status, payload)))
                captured = []
                with patch.object(findability_http, 'catalog_for', return_value=self.catalog):
                    handler(request, self.service, parsed, pattern.fullmatch(parsed.path))
                status, payload = captured[0]
                self.assertEqual(status, 200)
                self.assertEqual(payload['view_state'], dict(q='Common title', repository='one',
                    state='candidate', type='document', offset=1, limit=100, selected='chosen'))
                json.dumps(payload)

    def test_http_invalid_parameters_and_unavailable_catalog(self):
        captured = []
        request = SimpleNamespace(_send_json=lambda payload, status=200: captured.append((status, payload)))
        with patch.object(findability_http, 'catalog_for', return_value=self.catalog):
            findability_http.search_route(request, self.service, urlsplit('/api/v1/search?offset=-1'), None)
        self.assertEqual(captured[0][0], 400)
        captured.clear()
        with patch.object(findability_http, 'catalog_for', side_effect=MaterialError('library.sources_unavailable', 503)):
            findability_http.search_route(request, self.service, urlsplit('/api/v1/search?q=notfound'), None)
        self.assertEqual(captured[0][1]['status'], 'source_unavailable')

    def test_search_stays_inside_library_navigation(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / 'agentos/web/work.html').read_text()
        for nav in re.findall(r'<nav class="(?:wide|compact)-nav"[^>]*>(.*?)</nav>', html, re.S):
            self.assertEqual(re.findall(r'data-product-nav="([^"]+)"', nav), ['work', 'builds', 'library'])
        materials = (root / 'agentos/web/work-materials.js').read_text()
        self.assertIn('import("./work-search.js")).loadSearch(main, isCurrent)', materials)

    def test_registry_and_canonical_lane_declarations(self):
        root = Path(__file__).resolve().parents[1]
        entries = json.loads((root / 'agentos/architecture_modules.json').read_text())['modules']
        by_path = {entry['path']: entry for entry in entries}
        for path in ('agentos/findability.py', 'agentos/findability_http.py'):
            self.assertIn('test_findability', by_path[path]['focused_test_modules'])
        lanes = json.loads((root / 'tests/gate_manifest.json').read_text())['canonical_lanes']
        self.assertEqual(sum(lane.count('test_findability') for lane in lanes), 1)


class RevokedSourceSearchTest(FindabilitySeed):
    """Records a source revocation, so it has a seed of its own."""

    def test_revoked_stale_and_missing_rows_never_expose_bodies(self):
        self.graph.put_node('Evidence', dict(kind='library.source_registration', active=False,
            source=self.sources[0]), {'creator': 'owner'})
        self.docs[1].update(original_status='changed', raw='SECRET STALE BODY', text='SECRET STALE BODY')
        self.docs[2].update(original_status='unavailable', raw='SECRET MISSING BODY')
        page = self.search('Common title', type='document', limit=100)
        later = self.search('Common title', type='document', offset=100, limit=100)
        by_id = {r['id']: r for r in page['rows'] + later['rows']}
        self.assertEqual(by_id[self.docs[3]['id']]['freshness'], 'revoked')
        self.assertEqual(by_id[self.docs[1]['id']]['freshness'], 'stale')
        self.assertEqual(by_id[self.docs[2]['id']]['freshness'], 'unavailable')
        self.assertTrue(all(row['sections'] == [] for row in by_id.values()
                            if row['freshness'] != 'fresh'))
        self.assertEqual(page['status'], 'source_unavailable')
        self.assertEqual(self.search('SECRET STALE BODY')['total'], 0)
        matches = self.search('sectiononlyneedle', limit=100)['rows']
        self.assertTrue({doc['id'] for doc in self.docs[1:4]}.isdisjoint(r['id'] for r in matches))
        self.assertNotIn('SECRET', json.dumps(page))
        self.assertNotIn('SECRET', json.dumps(self.search('Accepted direction')))
        self.assertTrue(self.search('nothingmatches987')['next_action'])
        self.assertEqual(self.search('nothingmatches987')['status'], 'source_unavailable')
        self.assertEqual(self.search('nothingmatches987', repository='/repos/two')['status'], 'empty')


class BrowserSearchViewTest(FindabilitySeed):
    """Attaches a section and revokes a source, so it has a seed of its own."""

    def test_browser_search_view_renders_fixture_payloads(self):
        missing = MaterialsCatalog([dict(id='lost', name='Lost checkout', mode='folder',
            root=str(Path(self.temp.name) / 'missing'))])
        payloads = dict(known=self.search('Known Work beyond page one'),
            common=self.search('Common title', limit=100),
            filtered=self.search('Common title', repository='/repos/one', state='note', type='work'),
            empty=self.search('nothingmatches987'),
            unavailable=findability.search(self.service, missing, query='nothingmatches987'))
        query = 'attachneedle & topic'
        raw = '\n\n'.join(f'## Evidence <& "detail"> {index}\nattachneedle topic exact body {index}'
                            for index in range(5))
        doc = document_from_bytes(self.sources[0], 'attachment & "notes".md', raw.encode(), modified=1)
        self.docs.append(doc)
        payloads['sections'] = self.search(query)
        self.assertEqual(payloads['sections']['total'], 1)
        row = payloads['sections']['rows'][0]
        self.assertEqual(row['id'], doc['id'])
        self.assertEqual(len(row['sections']), 3)
        self.assertEqual(len({s['id'] for s in row['sections']}), 3)
        for section in row['sections']:
            current = library_sections.read(self.catalog, section['id'])
            self.assertEqual(section, {key: current[key] for key in ('id', 'heading', 'path', 'digest')})
        self.assertNotIn('exact body', json.dumps(payloads['sections']))
        section = row['sections'][0]
        target = self.work_ids[0].removeprefix('idea-')
        result = library_sections.attach(self.service, self.catalog,
            dict(request_id=str(uuid4()), section_id=section['id'], digest=section['digest'],
                 target=target, note='Search evidence <& "notes">'), 'owner')
        references = library_sections.attached(self.service, self.catalog, target)
        self.assertEqual(len(references), 1)
        self.assertEqual((references[0]['id'], references[0]['section_id'], references[0]['digest'],
                          references[0]['status']),
                         (result['attachment_id'], section['id'], section['digest'], 'current'))
        payloads['work_references'] = dict(target=target, work_id=self.work_ids[0], references=references)
        journey = 'Return journey & notes'
        for index in range(135):
            self.add_asset(f'return-{index}.md', title=f'{journey} {index:03d}')
        filters = dict(repository='/repos/one', state='candidate', type='document')
        payloads['initial'] = self.search('')
        payloads['journey_query'] = self.search(journey)
        payloads['journey_pages'] = [self.search(journey, **filters, offset=offset, limit=limit)
            for offset, limit in ((0, 50), (50, 50), (100, 50), (0, 100),
                                  (100, 35), (100, 23), (100, 100))]
        payloads['unknown_filter'] = self.search(journey,
            **dict(filters, state='unknown state'), limit=100)
        self.assertEqual(payloads['journey_pages'][0]['total'], 135)
        self.graph.put_node('Evidence', dict(kind='library.source_registration', active=False,
            source=self.sources[0]), {'creator': 'owner'})
        self.docs[1].update(original_status='changed')
        self.docs[2].update(original_status='unavailable')
        pages = [self.search('Common title', type='document', offset=offset, limit=100) for offset in (0, 100)]
        by_id = {r['id']: r for page in pages for r in page['rows']}
        rows = [by_id[self.docs[index]['id']] for index in (1, 2, 3, 6)]
        payloads['freshness'] = dict(pages[0], rows=rows, groups=dict(Work=[], Builds=[],
            Library=[r['id'] for r in rows]))
        self.assertEqual([r['freshness'] for r in rows], ['stale', 'unavailable', 'revoked', 'revoked'])
        # The keyboard walk pages through stale, unavailable and revoked rows near the top.
        self.docs[97].update(original_status='changed')
        self.docs[100].update(original_status='unavailable')
        payloads['keyboard_query'] = self.search('Common title', limit=50)
        payloads['keyboard_pages'] = [self.search('Common title', type='document', offset=offset, limit=limit)
            for offset, limit in ((0, 50), (50, 50), (0, 100))]
        self.assertEqual({r['freshness'] for r in payloads['keyboard_pages'][0]['rows']},
            {'fresh', 'stale', 'unavailable', 'revoked'})
        self.assertEqual((payloads['empty']['status'], payloads['unavailable']['status']),
            ('empty', 'source_unavailable'))
        fixture = Path(self.temp.name) / 'search-payloads.json'
        fixture.write_text(json.dumps(dict(payloads, known_id=self.work_ids[0])))
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Node.js is required for the Library search renderer proof')
        result = subprocess.run([node, '--test', str(Path(__file__).with_suffix('.mjs'))],
            capture_output=True, text=True, timeout=60, env=dict(os.environ, FINDABILITY_PAYLOADS=str(fixture)))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


WEB = Path(__file__).resolve().parents[1] / 'agentos/web'
SEARCH_SELECTOR = re.compile(r'\.material-(?:search|tools|filter|row|results|list|more|count|clear|reload)')


def css_rules(css):
    """(media query, selector, declarations) for each rule; top level is ''."""
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    rules, media, selector = [], [], None
    for head, brace in re.findall(r'([^{}]*)([{}])', css):
        head = ' '.join(head.split())
        if brace == '{' and head.startswith('@'):
            media.append(head)
        elif brace == '{':
            selector = head
        elif selector is not None:
            declarations = dict(part.split(':', 1) for part in head.split(';') if ':' in part)
            rules.append((media[-1] if media else '', selector,
                {k.strip(): v.strip() for k, v in declarations.items()}))
            selector = None
        else:
            media.pop()
    return rules


class SearchStylesTest(unittest.TestCase):
    """Search fits 320px and 390px screens and uses the shared focus ring."""

    def setUp(self):
        self.rules = css_rules((WEB / 'work-materials.css').read_text())
        self.narrow = [(s, d) for m, s, d in self.rules if re.search(r'max-width:\s*420px', m)]

    def declared(self, rules, part, prop, value):
        return any(part in [p.strip() for p in s.split(',')] and d.get(prop) == value for s, d in rules)

    def test_narrow_rows_stack_details_under_the_title(self):
        self.assertTrue(self.narrow, 'work-materials.css needs a max-width: 420px block')
        row = '.material-search-results .material-row'
        self.assertTrue(self.declared(self.narrow, row, 'flex-direction', 'column'))
        self.assertTrue(self.declared(self.narrow, row, 'align-items', 'stretch'))
        meta = '.material-search-results .material-row-meta'
        self.assertTrue(self.declared(self.narrow, meta, 'flex-direction', 'row'))
        self.assertTrue(self.declared(self.narrow, meta, 'flex-wrap', 'wrap'))
        self.assertTrue(self.declared(self.narrow, '.material-filter-controls > label', 'flex-basis', '100%'))
        self.assertTrue(self.declared(self.narrow, '.material-results-heading', 'flex-wrap', 'wrap'))

    def test_narrow_titles_short_ids_and_paths_wrap(self):
        for part in ('.material-search-results .material-row-copy strong',
                     '.material-search-results .material-row-meta code',
                     '.material-search-facts', '.material-search-group .material-list > li > p'):
            with self.subTest(selector=part):
                self.assertTrue(self.declared(self.narrow, part, 'overflow-wrap', 'anywhere'))

    def test_search_widths_fit_a_320px_screen(self):
        checked = [(s, d) for m, s, d in self.rules
                   if re.search(r'max-width:\s*420px', m) or SEARCH_SELECTOR.search(s)]
        self.assertGreater(len(checked), 10)
        for selector, declarations in checked:
            for prop in ('width', 'min-width'):
                for pixels in re.findall(r'(\d+(?:\.\d+)?)px', declarations.get(prop, '')):
                    with self.subTest(selector=selector, prop=prop):
                        self.assertLessEqual(float(pixels), 280)
        self.assertTrue(self.declared(self.narrow, '.material-search', 'min-width', '0'))

    def test_search_group_and_facts_are_styled(self):
        selectors = ' '.join(s for _, s, _ in self.rules)
        for name in ('material-search-group', 'material-search-facts', 'material-count',
                     'material-list-state', 'material-search-results', 'material-clear', 'material-reload'):
            self.assertRegex(selectors, r'\.' + name + r'(?![\w-])')

    def test_search_focus_uses_the_shared_indigo_ring(self):
        focus = [d for _, s, d in self.rules if '.materials-shell :focus-visible' in s]
        self.assertEqual(len(focus), 1)
        self.assertIn('var(--indigo)', focus[0]['outline'])
        self.assertIn('--indigo:', (WEB / 'work.css').read_text())
        for _, selector, declarations in self.rules:
            if ':focus' in selector and SEARCH_SELECTOR.search(selector) and 'outline' in declarations:
                self.assertIn('var(--indigo)', declarations['outline'], selector)


if __name__ == '__main__':
    unittest.main()
