"""Real native HTTP Library capture/import flows without provider calls."""
import base64
import hashlib
from http.client import HTTPConnection
import json
import unittest
from uuid import uuid4

from agentos.library_imports import CHUNK_BYTES
from tools.library_agent_review_fixture import fixture


class LibrarySourceHTTPTest(unittest.TestCase):
    def setUp(self):
        manager = fixture()
        self.active = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)

    def request(self, path, body=None, *, agent=False, role='owner', csrf=True, key=None, raw=False):
        client = HTTPConnection('127.0.0.1', self.active['server'].server_port, timeout=20)
        headers = {'Authorization':f'Bearer fixture-{role}-private-token'}
        if csrf: headers.update({'Cookie':'agentos_csrf=fixture', 'X-Agentos-Csrf':'fixture'})
        if body is not None:
            headers.update({'Idempotency-Key':key or str(uuid4()), 'Content-Type':'application/json'})
        client.request('POST' if body is not None else 'GET',
            ('/api/agent/v1' if agent else '/api/v1') + path,
            json.dumps(body) if body is not None else None, headers)
        response = client.getresponse()
        status, response_headers, content = response.status, dict(response.getheaders()), response.read()
        client.close()
        return status, content if raw else json.loads(content), response_headers

    def test_capture_deleted_source_review_history_and_read_only_gets(self):
        status, page, _ = self.request('/library/materials')
        self.assertEqual(status, 200, page)
        item = page['materials'][0]
        route = '/library/materials/' + item['id']
        status, doc, _ = self.request(route+'?digest='+item['digest'])
        self.assertEqual(status, 200, doc)
        review = dict(request_id=str(uuid4()), source_key=doc['source_key'], source_digest=doc['digest'],
            scope_id='document', base_review_id=None, disposition='worth_pursuing', note='Keep this plan.', links=[])
        status, saved, _ = self.request(route+'/reviews', review)
        self.assertEqual(status, 200, saved)
        path=self.active['root']/'sources/plan.md';original_text=path.read_text()
        path.write_text(original_text+'\nChanged after the saved response.\n')
        status,replayed,_=self.request(route+'/reviews',review)
        self.assertEqual(status,200,replayed)
        self.assertTrue(replayed['already_saved'])
        self.assertEqual(replayed['review']['id'],saved['review']['id'])
        path.write_text(original_text)
        self.assertEqual(self.request('/library/sources/refresh', {}, csrf=False)[0], 403)
        self.assertEqual(self.request('/library/sources/refresh', {}, agent=True, role='reader')[0], 403)
        status, captured, _ = self.request('/library/sources/refresh', {})
        self.assertEqual(status, 200, captured)
        self.assertEqual(captured['captured'], 0)  # Owner review already retained its exact source.
        self.assertEqual(captured['unchanged'], 1)
        (self.active['root']/'sources/plan.md').unlink()
        before = len(self.active['graph'].nodes_of_type('Evidence'))
        status, retained, _ = self.request(route+'?digest='+doc['digest'])
        self.assertEqual(status, 200, retained)
        self.assertEqual(retained['original_status'], 'unavailable')
        status, reviews, _ = self.request(route+'/reviews')
        self.assertEqual(status, 200, reviews)
        self.assertEqual(reviews['current']['id'], saved['review']['id'])
        status, history, _ = self.request(route+'/history')
        self.assertEqual(status, 200, history)
        self.assertEqual(history['versions'][0]['digest'], doc['digest'])
        self.assertEqual(history['reviews'][0]['source_snapshot'], doc['text'])
        self.assertEqual(self.request('/library/sources')[0], 200)
        self.assertEqual(self.request(route+'/original?digest='+doc['digest'], raw=True)[0], 200)
        self.assertEqual(len(self.active['graph'].nodes_of_type('Evidence')), before)
        self.assertIn(self.request('/library/materials?project_id='+str(uuid4()), agent=True)[0], (403, 404))

    def test_agent_import_exact_replay_and_large_original_attachment(self):
        data = b'\x89PNG' + b'private original\0'*70000
        body = dict(request_id=str(uuid4()), name='phone-reference.png', size=len(data),
                    digest=hashlib.sha256(data).hexdigest())
        key = str(uuid4())
        status, started, _ = self.request('/library/imports/begin', body, agent=True, key=key)
        self.assertEqual(status, 200, started)
        repeated = self.request('/library/imports/begin', body, agent=True, key=key)
        self.assertEqual(repeated[:2], (status, started))
        self.assertIn(self.request('/library/imports/begin', {**body, 'name':'changed.png'},
                                   agent=True, key=key)[0], (400, 409))
        self.assertEqual(self.request('/library/imports/'+started['upload_id'], agent=True, role='reader')[0], 403)
        for index, offset in enumerate(range(0, len(data), CHUNK_BYTES)):
            status, result, _ = self.request('/library/imports/chunk', dict(upload_id=started['upload_id'],
                index=index, data_base64=base64.b64encode(data[offset:offset+CHUNK_BYTES]).decode()), agent=True)
            self.assertEqual(status, 200, result)
        complete_key = str(uuid4())
        finish = dict(upload_id=started['upload_id'])
        status, completed, _ = self.request('/library/imports/complete', finish, agent=True, key=complete_key)
        self.assertEqual(status, 200, completed)
        self.assertEqual(self.request('/library/imports/complete', finish, agent=True, key=complete_key)[:2],
                         (status, completed))
        item = completed['material']; route = '/library/materials/'+item['id']
        status, original, headers = self.request(route+'/original?digest='+item['digest'], agent=True, raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(original, data)
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(headers['Content-Type'], 'application/octet-stream')
        self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        status, retained, _ = self.request(route+'?digest='+item['digest'], agent=True)
        self.assertEqual(status, 200, retained)
        self.assertFalse(retained['reviewable'])
        self.assertNotIn('original_bytes', retained)
        self.assertEqual(self.request(route+'?digest='+item['digest']+'&raw=1',agent=True)[0],409)

    def test_pinned_snapshot_routes_and_changed_live_download(self):
        status, setup, _ = self.request('/library/sources')
        self.assertEqual(status, 200, setup)
        body = dict(request_id=str(uuid4()), checkout=setup['repositories'][0]['id'], ref='HEAD', name='Pinned fixture')
        status, snapshot, _ = self.request('/library/sources/snapshot', body, agent=True)
        self.assertEqual(status, 200, snapshot)
        source_id = snapshot['source']['id']
        self.assertEqual(self.request('/library/sources/'+source_id+'/remove', {}, role='reader', agent=True)[0], 403)
        self.assertEqual(self.request('/library/sources/'+source_id+'/remove', {})[0], 200)
        self.assertFalse(any(s['id']==source_id for s in self.request('/library/sources')[1]['sources']))
        self.assertEqual(self.request('/library/sources/refresh', {})[0], 200)
        path = self.active['root']/'sources/plan.md'
        changed = b'# Changed live file\n\nNew bytes not captured yet.'
        path.write_bytes(changed)
        item = next(d for d in self.request('/library/materials')[1]['materials'] if d['path']=='plan.md')
        status, downloaded, _ = self.request('/library/materials/'+item['id']+'/original?digest='+item['digest'], raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(downloaded, changed)
