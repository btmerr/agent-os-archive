"""Library Knowledge product projection and browser API contracts."""

import json
from copy import deepcopy
import re
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from agentos.ids import ulid
from agentos.library_agent_review import SCHEMA, validate
from agentos.library_draft_http import draft_route
from agentos.library_drafts import FIELDS
from agentos.library_materials import MaterialError
from agentos.library_product import (
    LibraryProduct, LibraryProductError, project_knowledge, project_visual,
)
from agentos.oracle.jobs import Jobs
from agentos.server import TS_LOGIN_HEADER, make_handler
from agentos.storage.runtime import http_authority
from tests.factories import NativeGraphCase


class LibraryFixture:
    def record(self, statement, *, repo_root="/repos/one",
               kind="constraint", **kwargs):
        return self.service.record_memory(
            statement=statement, repo_root=repo_root, kind=kind,
            actor="test", **kwargs)

    def accepted_visual(self, *, superseded=False):
        work = self.graph.put_node("Idea", {
            "title": "Launch page", "summary": "Refine the launch experience",
        }, {"creator": "test"})
        conversation = self.graph.put_node("Conversation", {
            "kind": "planning",
        }, {"creator": "test"})
        mission = self.mission(ulid(), goal="Design the launch page",
                               payload={"source_work_id": work.id})
        run = self.graph.put_node("Run", {
            "engine": "codex",
        }, {"creator": "test"})
        visual = self.graph.put_node("Evidence", {
            "kind": "visual", "title": "Quiet launch direction",
            "description": "A restrained editorial landing page.",
            "digest": "sha256:visual",
        }, {"creator": "test"})
        verification = self.graph.put_node("Evidence", {
            "kind": "verification", "passed": True,
        }, {"creator": "test"})
        accepted = self.graph.put_node("Event", {
            "kind": "visual.accepted", "visual_id": visual.id,
            "source_build_id": mission.id,
            "accepted_at": "2026-07-29T18:30:00Z",
        }, {"creator": "owner"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.graph.put_edge(conversation.id, work.id, "derived_from")
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(run.id, visual.id, "produced")
        self.graph.put_edge(run.id, verification.id, "produced")
        self.graph.put_edge(accepted.id, visual.id, "receipt_of")
        merged = self.graph.put_node("Receipt", {
            "effect": "merge", "run": run.id,
        }, {"creator": "test"})
        # Merged-ness is canonical MERGED state alone (#418 retired the
        # legacy merge-Receipt scan) — the workflow state is what proves
        # it, the Receipt above is now vestigial evidence context.
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                     ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"),
                     run_id=run.id)
        if superseded:
            replacement = self.graph.put_node("Event", {
                "kind": "visual.rejected",
            }, {"creator": "owner"})
            self.graph.put_edge(replacement.id, accepted.id, "supersedes")
        return work, mission, visual, accepted, merged


class LibraryProductTest(LibraryFixture, NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.product = LibraryProduct(self.service)

    def test_current_knowledge_is_bounded_filtered_and_truthful(self):
        stale = self.record("The cap is two.")
        replacement = self.record(
            "The cap is four.", supersedes=stale["id"], tags=["capacity"])
        self.record("Other repository fact.", repo_root="/repos/two")
        mission = self.mission(ulid(), goal="Ship safely", payload={
            "repository": {"root": "/repos/one", "slug": "acme/one"}})
        failure = self.record(
            "A failed release needs investigation.", kind="failure",
            slug="acme/one", source_node_id=mission.id,
            mission_id=mission.id)

        page = self.product.list_knowledge(
            repo_root="/repos/one", limit=10)
        self.assertEqual(page["pagination"], {
            "limit": 10, "returned": 2, "truncated": False})
        self.assertEqual(
            [item["id"] for item in page["knowledge"]],
            [failure["id"], replacement["id"]])
        self.assertEqual(page["knowledge"][0]["category"],
                         "What we learned")
        self.assertEqual(page["knowledge"][0]["repository"], {
            "root": "/repos/one", "slug": "acme/one"})
        self.assertEqual(page["knowledge"][0]["provenance"], {
            "creator": "test",
            "source_id": mission.id,
            "source_type": "Mission",
            "source_build_id": mission.id,
        })
        self.assertEqual(page["knowledge"][1]["repository"]["slug"], "one")
        self.assertNotIn(stale["id"],
                         [item["id"] for item in page["knowledge"]])

    def test_limit_probe_and_validation(self):
        self.record("First")
        self.record("Second", kind="decision")
        page = self.product.list_knowledge(limit=1)
        self.assertEqual(page["pagination"], {
            "limit": 1, "returned": 1, "truncated": True})
        self.assertEqual(page["knowledge"][0]["category"], "Decision")
        for value in (0, 101, "not-a-number"):
            with self.subTest(value=value):
                with self.assertRaises(LibraryProductError) as raised:
                    self.product.list_knowledge(limit=value)
                self.assertEqual(
                    raised.exception.code, "library.limit_invalid")

    def test_projection_does_not_invent_provenance(self):
        projected = project_knowledge({
            "memory_id": "memory-1",
            "kind": "legacy",
            "statement": "A durable statement",
            "scope": {},
            "source": {},
        })
        self.assertEqual(projected["category"], "Knowledge")
        self.assertEqual(projected["repository"], {
            "root": None, "slug": None})
        self.assertEqual(projected["provenance"], {
            "creator": None,
            "source_id": None,
            "source_type": None,
            "source_build_id": None,
        })

    def test_knowledge_uses_a_concise_title_and_retains_the_full_record(self):
        mission_id = "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        statement = (
            'Mission "K3v2 — verification process lifecycle '
            f'(supersedes mission {mission_id})" ended in RECOVERY_REQUIRED: '
            "verification failed."
        )
        projected = project_knowledge({
            "memory_id": "memory-1", "kind": "failure",
            "statement": statement, "scope": {}, "source": {},
        })
        self.assertEqual(
            projected["statement"], "K3v2 — verification process lifecycle")
        self.assertEqual(projected["source_statement"], statement)

    def test_accepted_visual_has_sources_and_independent_proof_levels(self):
        work, mission, visual, accepted, _ = self.accepted_visual()

        item = project_visual(self.graph, accepted)

        self.assertEqual(item["id"], visual.id)
        self.assertEqual(item["title"], "Quiet launch direction")
        self.assertEqual(item["accepted_at"], "2026-07-29T18:30:00Z")
        self.assertEqual(item["source_work"], {
            "id": work.id, "title": "Launch page"})
        self.assertEqual(item["source_build"], {
            "id": mission.id, "title": "Design the launch page"})
        self.assertEqual(
            {level["key"]: level["status"]
            for level in item["proof"]["levels"]},
            {
                "merged": "confirmed",
                "deployed": "not_recorded",
                "verified": "confirmed",
            })
        self.assertEqual(item["proof"]["reached"], ["Merged", "Verified"])

    def test_visuals_never_ask_the_store_for_an_unbounded_page(self):
        """The native store refuses a page above 1000 nodes; the Library
        returned 500 storage.invalid_page_size to the app on 2026-09-16."""
        _, _, visual, _, _ = self.accepted_visual()

        def refuse(*args, **kwargs):
            raise ValueError("storage.invalid_page_size")

        with mock.patch.object(self.graph, "nodes_of_type", refuse):
            page = LibraryProduct(self.service).list_knowledge()
        self.assertEqual([item["id"] for item in page["visuals"]], [visual.id])

    def test_visuals_require_acceptance_and_exclude_superseded_acceptance(self):
        _, _, stale_visual, _, _ = self.accepted_visual(superseded=True)
        unaccepted = self.graph.put_node("Evidence", {
            "kind": "visual", "title": "Unaccepted direction",
        }, {"creator": "test"})

        page = self.product.list_knowledge()

        self.assertEqual(page["visuals"], [])
        self.assertNotEqual(stale_visual.id, unaccepted.id)


class LibraryAgentDraftValidationTest(unittest.TestCase):
    def setUp(self):
        self.bundle = dict(evidence=[dict(id='source', kind='source')], related_work=[])
        self.proposal = dict(disposition='worth_pursuing', reason='The source requests this outcome.',
            claims=[dict(text='The source describes the requested change.', evidence_ids=['source'])],
            remaining_work='Implement the requested change.', uncertainties=[], related_ids=[],
            draft=dict(fields={name:'Proposed '+name for name in FIELDS},
                sources=[dict(field=name, evidence_ids=['source']) for name in FIELDS],
                unknowns=['Which implementation constraints apply?']))

    def test_cited_draft_and_legacy_result_validate(self):
        self.assertEqual(validate(self.proposal, self.bundle), self.proposal)
        self.assertEqual(set(SCHEMA['properties']['draft']['properties']['fields']['properties']), set(FIELDS))
        legacy = {key:value for key,value in self.proposal.items() if key!='draft'}
        self.assertEqual(validate(legacy, self.bundle), legacy)

    def test_unknown_or_missing_field_citations_are_refused(self):
        for sources in ([dict(field='title', evidence_ids=['invented'])],
                        self.proposal['draft']['sources'][1:]):
            with self.subTest(sources=sources):
                value = deepcopy(self.proposal)
                value['draft']['sources'] = sources
                with self.assertRaises(MaterialError) as caught:
                    validate(value, self.bundle)
                self.assertEqual(caught.exception.code, 'library.agent_citations_invalid')

    def test_worth_pursuing_requires_core_fields(self):
        for name in ('title', 'outcome', 'success_criteria'):
            with self.subTest(field=name):
                value = deepcopy(self.proposal)
                value['draft']['fields'][name] = ' '
                with self.assertRaisesRegex(MaterialError, 'library.agent_result_invalid'):
                    validate(value, self.bundle)

    def test_draft_shape_lengths_and_unknowns_are_bounded(self):
        invalid = [None, {**self.proposal['draft'], 'fields':{}},
                   {**self.proposal['draft'], 'unknowns':['Unresolved']*13}]
        invalid.extend({**self.proposal['draft'], 'fields':{
            **self.proposal['draft']['fields'], name:'x'*(limit+1)}} for name,limit in FIELDS.items())
        for draft in invalid:
            with self.subTest(draft=draft):
                with self.assertRaisesRegex(MaterialError, 'library.agent_result_invalid'):
                    validate({**self.proposal, 'draft':draft}, self.bundle)
        value = deepcopy(self.proposal)
        value['disposition'] = 'deferred'
        value['draft'] = dict(fields=dict.fromkeys(FIELDS, ''), sources=[], unknowns=['Evidence is insufficient.'])
        self.assertEqual(validate(value, self.bundle), value)


class DraftRouteRequest:
    route_deps = SimpleNamespace(canonical_repo_root=lambda root:root, ts_identity=None)

    def __init__(self, body):
        self.command = 'GET' if body is None else 'POST'
        self._post_ctx = SimpleNamespace(body=body, bearer_actor=None)

    def _send_json(self, value, status=200):
        self.response = status, json.loads(json.dumps(value))


class LibraryDraftRouteTest(NativeGraphCase):
    """Exercise HTTP response payloads without a server."""
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.root = Path(self.service.state_root)
        self.root.mkdir(parents=True, exist_ok=True)
        folder = self.root / 'materials'
        folder.mkdir()
        (folder / 'plan.md').write_text('# Proposed change\n\nPreserve review evidence and revisions.\n')
        config = self.root / 'library-sources.json'
        config.write_text(json.dumps({'version':1, 'projects':{f'{self.scope.workspace}/{self.project}':[
            dict(id='plans', name='Plans', mode='folder', root=str(folder))]}}))
        config.chmod(0o600)
        from agentos.library_source_http import catalog_for
        from agentos.library_reviews import ReviewStore
        self.document = catalog_for(self.service).scan()[0][0]
        review = ReviewStore(self.graph).save(self.document, dict(request_id=str(uuid4()),
            source_key=self.document['source_key'], source_digest=self.document['digest'], scope_id='document',
            base_review_id=None, disposition='worth_pursuing', note='Prepare the requested outcome.', links=[]),
            actor=str(self.scope.principal), owner=True)['review']
        self.body = dict(request_id=str(uuid4()), source_key=self.document['source_key'], scope_id='document',
            review_id=review['id'], base_draft_id=None, project_id=str(self.project),
            fields={name:'Proposed '+name for name in FIELDS})
        self.route = f"/api/v1/library/materials/{self.document['id']}/idea-draft"

    def request(self, body=None, query=''):
        request = DraftRouteRequest(body)
        parsed = urllib.parse.urlparse(self.route+query)
        match = re.fullmatch(r'/api/v1/library/materials/([^/]+)/idea-draft', parsed.path)
        draft_route(request, self.service, parsed, match)
        return request.response

    def test_agent_proposal_corrections_and_retained_revisions(self):
        proposed = deepcopy(self.body['fields'])
        proposal = dict(job_id='review-job', author='agent', engine='claude',
            source_digest=self.document['digest'], reconciled=False,
            evidence_binding=dict(repository_root=None, evidence=[]), proposed_fields=proposed,
            sources=[dict(field=name, evidence_ids=['source']) for name in FIELDS],
            unknowns=['Which repository constraints apply?'])
        body = {**self.body, 'proposal_job_id':'review-job', 'proposal_reconciled':False,
                'fields':{**proposed, 'title':'Owner title', 'dependencies':''}}
        with mock.patch('agentos.library_agent_review_jobs.proposal_for_save', return_value=deepcopy(proposal)) as bind:
            status, first = self.request(body)
            self.assertEqual(status, 200)
            args, kwargs = bind.call_args
            self.assertIs(args[0], self.graph)
            self.assertEqual(args[2]['source_digest'], self.document['digest'])
            self.assertEqual(args[2]['proposal_job_id'], 'review-job')
            self.assertIs(args[2]['proposal_reconciled'], False)
            self.assertTrue(kwargs['include_draft'])
            self.assertIs(kwargs['service'], self.service)
            self.assertIs(kwargs['canonical'], DraftRouteRequest.route_deps.canonical_repo_root)
        saved = first['draft']
        self.assertEqual(saved['agent_proposal'], {**proposal, 'corrected_fields':['title', 'dependencies']})
        self.assertEqual(saved['unknowns'], proposal['unknowns'])
        self.assertEqual(saved['saved_by'], str(self.scope.principal))
        self.assertEqual(saved['evidence_freshness']['status'], 'current')
        revision = dict(id=saved['id'], saved_at=saved['saved_at'], saved_by=str(self.scope.principal), job_id='review-job')
        self.assertEqual(saved['revisions'], [revision])
        second_body = {**self.body, 'request_id':str(uuid4()), 'base_draft_id':saved['id'],
                       'fields':{**body['fields'], 'outcome':'Owner revised outcome'}}
        status, second = self.request(second_body)
        self.assertEqual(status, 200)
        current = self.request()[1]['draft']
        self.assertEqual(current['id'], second['draft']['id'])
        self.assertEqual(current['draft_id'], saved['draft_id'])
        self.assertIsNone(current['agent_proposal'])
        self.assertEqual(current['unknowns'], [])
        self.assertEqual(current['revisions'], [revision, dict(id=current['id'], saved_at=current['saved_at'],
            saved_by=str(self.scope.principal), job_id=None)])
        self.assertEqual(self.graph.head_of(saved['id']).id, current['id'])
        status, earlier = self.request(query='?scope=document&revision='+saved['id'])
        self.assertEqual(status, 200)
        self.assertEqual(earlier['draft']['fields'], body['fields'])
        self.assertEqual(earlier['draft']['agent_proposal'], saved['agent_proposal'])
        self.assertEqual(earlier['draft']['revisions'], current['revisions'])
        self.assertEqual(self.request(query='?scope=other&revision='+saved['id'])[0], 404)
        self.assertEqual(self.request(body)[1]['draft']['id'], saved['id'])
        self.assertTrue(self.request(second_body)[1]['already_saved'])
        self.assertEqual(self.request({**second_body, 'request_id':str(uuid4())}),
                         (409, {'error':'library.draft_changed'}))
        self.assertEqual(self.graph.nodes_of_type('Idea'), [])
        self.assertEqual(self.graph.nodes_of_type('Mission'), [])

    def test_proposal_requires_native_ledger_and_owner_draft_has_no_proposal(self):
        self.assertEqual(self.request({**self.body, 'proposal_job_id':'missing-job'}),
                         (409, {'error':'library.review_proposal_invalid'}))
        self.assertIsNone(self.request()[1]['draft'])
        status, saved = self.request(self.body)
        self.assertEqual(status, 200)
        self.assertIsNone(saved['draft']['agent_proposal'])
        self.assertIsNone(self.request()[1]['draft']['agent_proposal'])
        self.assertEqual(self.graph.nodes_of_type('Idea'), [])
        self.assertEqual(self.graph.nodes_of_type('Mission'), [])


BROWSER_LOGIN = "owner@library.test"


class LibraryHTTPTest(LibraryFixture, NativeGraphCase):
    def setUp(self):
        # The native graph is per test, so each test serves its own handler.
        # The cockpit reaches the project as the host's one linked browser login.
        super().setUp()
        self.service = self.make_service()
        self.root = Path(self.service.state_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.project_key = f"{self.scope.workspace}/{self.project}"
        self.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        self.jobs = Jobs()
        self.addCleanup(self.jobs.close)
        with mock.patch("agentos.server._served_build", return_value={
                "commit": "a" * 40, "tree": "b" * 40, "exact": True,
                "expected_match": True, "reason": None}):
            handler = make_handler(self.service, self.jobs, ts_identity=BROWSER_LOGIN,
                                   **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def bind_checkout(self, root):
        """Enroll a checkout of this project on the service's host."""
        host = self.service._native_reconcile.__self__.registry.host
        self.identities.bind_checkout(self.scope.workspace, host, root, self.project)

    def request(self, path):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            headers={TS_LOGIN_HEADER: BROWSER_LOGIN})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_loopback_list_filter_invalid_limit_and_read_only(self):
        self.bind_checkout("/repos/http")
        self.record("Visible fact.", repo_root="/repos/http")
        self.record("Hidden fact.", repo_root="/repos/elsewhere")
        before = self.graph.mutation_token()
        query = urllib.parse.urlencode({
            "repo_root": "/repos/http", "limit": 1})
        status, page = self.request(
            f"/api/v1/library/knowledge?{query}")
        after = self.graph.mutation_token()
        self.assertEqual(status, 200)
        self.assertEqual(
            [item["statement"] for item in page["knowledge"]],
            ["Visible fact."])
        self.assertEqual(page["pagination"], {
            "limit": 1, "returned": 1, "truncated": False})
        self.assertEqual(after, before)

        status, error = self.request(
            "/api/v1/library/knowledge?limit=0")
        self.assertEqual((status, error), (400, {
            "error": "library.limit_invalid",
            "detail": "limit must be 1..100",
        }))

    def test_material_routes_read_exact_source_without_graph_effects(self):
        folder = self.root / 'approved-materials'
        folder.mkdir()
        document = folder / 'plan.md'
        document.write_text('# Real plan\n\nFind the remaining work.\n')
        config = self.root / 'library-sources.json'
        config.write_text(json.dumps({'version': 1, 'projects': {self.project_key: [
            {'id': 'plans', 'name': 'Plans', 'mode': 'folder', 'root': str(folder)},
        ]}}))
        config.chmod(0o600)
        self.addCleanup(config.unlink, missing_ok=True)
        before = self.graph.mutation_token()
        status, page = self.request('/api/v1/library/materials?q=remaining')
        self.assertEqual(status, 200)
        item = page['materials'][0]
        url = f"/api/v1/library/materials/{item['id']}?digest={item['digest']}"
        status, detail = self.request(url)
        self.assertEqual((status, detail['title']), (200, 'Real plan'))
        self.assertIn('remaining work', detail['text'])
        document.write_text('# Changed plan\n')
        self.assertEqual(self.request(url), (409, {'error': 'library.source_changed'}))
        config.write_text(json.dumps({'version': 1, 'projects': {}}))
        self.assertEqual(self.request(url)[0], 404)
        self.assertEqual(self.graph.mutation_token(), before)

    def test_review_http_csrf_identity_and_repeat_save(self):
        from uuid import uuid4
        folder = self.root / 'review-source'
        folder.mkdir()
        (folder / 'plan.md').write_text('# Reviewable plan\n\n## One section\nUseful scope.\n')
        config = self.root / 'library-sources.json'
        config.write_text(json.dumps({'version': 1, 'projects': {self.project_key: [
            {'id': 'review', 'name': 'Review', 'mode': 'folder', 'root': str(folder)},
        ]}}))
        config.chmod(0o600)
        self.addCleanup(config.unlink, missing_ok=True)
        # The promotion offers the one enrolled checkout. It sits outside the
        # temporary directories, which the server treats as managed state.
        self.bind_checkout("/repos/library")
        self.enterContext(mock.patch.object(self.service, '_canonical_repository_identity',
                                            return_value='fixture:library'))
        _, page = self.request('/api/v1/library/materials')
        material = page['materials'][0]
        route = f"/api/v1/library/materials/{material['id']}/reviews"
        status, initial = self.request(route)
        self.assertEqual(status, 200)
        self.assertIsNone(initial['current'])
        self.assertEqual(len(initial['scopes']), 2)
        body = dict(request_id=str(uuid4()), source_key=material['source_key'], source_digest=material['digest'], scope_id='document',
                    base_review_id=None, disposition='worth_pursuing', note='Test owner assessment.',
                    links=[], actor='spoofed-person')
        def post(cookie='', token=''):
            req = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}{route}',
                data=json.dumps(body).encode(), headers={'Content-Type':'application/json',
                    'Cookie':cookie, 'X-Agentos-Csrf':token, TS_LOGIN_HEADER: BROWSER_LOGIN}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.load(error)
        self.assertEqual(post()[0], 403)
        with urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}/work',
                headers={TS_LOGIN_HEADER: BROWSER_LOGIN})) as response:
            cookie = response.headers['Set-Cookie'].split(';')[0]
        status, saved = post(cookie, cookie.split('=',1)[1])
        self.assertEqual(status, 200)
        # The reviewer is the native browser principal, never the body's actor.
        self.assertEqual(saved['review']['reviewer'], str(self.scope.principal))
        self.assertTrue(post(cookie, cookie.split('=',1)[1])[1]['already_saved'])
        self.assertEqual(self.request(route)[1]['current']['id'], saved['review']['id'])
        self.assertEqual(self.request('/api/v1/library/materials?review=1')[1]['total'], 0)
        from agentos.library_drafts import FIELDS
        route = route.replace('/reviews', '/idea-draft')
        self.assertIsNone(self.request(route)[1]['draft'])
        body = dict(request_id=str(uuid4()), source_key=material['source_key'], scope_id='document',
                    review_id=saved['review']['id'], base_draft_id=None, project_id=str(self.project),
                    fields={key:'Draft title' if key=='title' else '' for key in FIELDS})
        self.assertEqual(post()[0], 403)
        status, prepared = post(cookie, cookie.split('=',1)[1])
        self.assertEqual(status, 200)
        self.assertEqual(prepared['draft']['saved_by'], str(self.scope.principal))
        self.assertTrue(post(cookie, cookie.split('=',1)[1])[1]['already_saved'])
        self.assertEqual(self.request(route)[1]['draft']['id'], prepared['draft']['id'])
        idea = self.graph.put_node('Idea',{'text':'Existing scheduling scope','status':'queued'},{'creator':'fixture'})
        match_route = route+'/matches?scope=document&draft_revision='+prepared['draft']['id']
        self.assertEqual(self.request(match_route+'&q=Existing')[1]['items'][0]['id'],idea.id)
        detail = self.request(match_route+'&record_id='+idea.id)[1]['record']
        self.assertEqual(detail['title'],'Existing scheduling scope')
        route += '/link-existing'
        body = dict(request_id=str(uuid4()),source_key=material['source_key'],scope_id='document',
            review_id=saved['review']['id'],base_draft_id=prepared['draft']['id'],
            target=dict(id=idea.id,project_id=str(self.project),digest=idea.digest,relation='same_scope'),note='Use this existing Idea.')
        self.assertEqual(post()[0],403)
        status, linked = post(cookie,cookie.split('=',1)[1])
        self.assertEqual(status,200)
        self.assertEqual(post(cookie,cookie.split('=',1)[1])[1]['link_id'],linked['link_id'])
        review_route = route.replace('/idea-draft/link-existing','/reviews')
        self.assertEqual(self.request(review_route)[1]['linked_ideas'][0]['target']['id'],idea.id)
        self.assertEqual(self.graph.get(idea.id).payload['status'],'queued')
        route=route.replace('/link-existing','')
        body=dict(request_id=str(uuid4()),source_key=material['source_key'],scope_id='document',
            review_id=saved['review']['id'],base_draft_id=prepared['draft']['id'],project_id=str(self.project),
            fields={key:'New prepared Idea' if key=='title' else 'Observable requested outcome.' if key=='outcome'
                    else 'The expected result is visible.' if key=='success_criteria' else '' for key in FIELDS})
        status,updated=post(cookie,cookie.split('=',1)[1]);self.assertEqual(status,200)
        route+='/promotion'
        status,preview=self.request(route+'?scope=document&draft_revision='+updated['draft']['id'])
        self.assertEqual(status,200,preview);self.assertTrue(preview['ready'],preview)
        body=dict(request_id=str(uuid4()),source_key=material['source_key'],scope_id='document',
            draft_revision=updated['draft']['id'],checkout=preview['repository']['id'],preview_digest=preview['preview_digest'])
        self.assertEqual(post()[0],403)
        status,promoted=post(cookie,cookie.split('=',1)[1]);self.assertEqual(status,200)
        self.assertEqual(self.graph.require(promoted['result']['idea_id']).provenance['creator'],str(self.scope.principal))
        self.assertEqual(post(cookie,cookie.split('=',1)[1])[1]['result']['idea_id'],promoted['result']['idea_id'])
        config.write_text(json.dumps({'version':1, 'projects':{}}))
        self.assertEqual(self.request(review_route)[0], 404)
        self.assertEqual(post(cookie,cookie.split('=',1)[1])[0],404)


if __name__ == "__main__":
    unittest.main()
