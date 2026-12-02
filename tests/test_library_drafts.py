"""Preparation persists across clients without backlog or authority effects."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from types import SimpleNamespace
from unittest import mock

from agentos.library_drafts import DraftStore, FIELDS, destinations
from agentos.library_materials import MaterialError, MaterialsCatalog
from agentos.library_reviews import ReviewStore, sections
from agentos.library_comparison import link_instead, record, review_links, selected_views
from agentos.library_links import search
from agentos.storage.database import Database
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import NativeCase
from agentos.library_promotion import PromotionStore


class LibraryDraftsTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'plan.md'
        self.path.write_text('# Workspace plan\n\n## Schedule\nPause future runs.\n\n## Other\nOther scope.\n')
        self.catalog = MaterialsCatalog([dict(id='plans', name='Plans', root=directory.name, mode='folder')])
        self.document = self.catalog.scan()[0][0]
        self.scope_id = sections(self.document)[1]['id']
        self.review_body = dict(request_id=str(uuid4()), source_key=self.document['source_key'],
            source_digest=self.document['digest'], scope_id=self.scope_id, base_review_id=None,
            disposition='worth_pursuing', note='Add pause and resume controls.', links=[])
        self.actor = str(self.scope.principal)
        self.review = ReviewStore(self.graph).save(self.document, self.review_body,
            actor=self.actor, owner=True)['review']
        self.store = DraftStore(self.graph)

    def body(self, **overrides):
        return dict(request_id=str(uuid4()), source_key=self.document['source_key'], scope_id=self.scope_id,
            review_id=self.review['id'], base_draft_id=None, project_id=str(self.project),
            fields={key:'Pause scheduled Work' if key=='title' else '' for key in FIELDS}, **overrides)

    def save(self, body, graph=None):
        return DraftStore(graph or self.graph).save(self.document, body, actor=self.actor, owner=True)

    def test_cold_reopen_exact_snapshot_and_no_backlog(self):
        body = self.body()
        body['project_id'] = str(self.private)
        saved = self.save(body)['draft']
        self.assertEqual(saved['review_id'], self.review['id'])
        self.assertIn('Pause future runs.', saved['source_snapshot'])
        self.assertNotIn('Other scope.', saved['source_snapshot'])
        cold = Database(self.runtime_dsn)
        try:
            graph = ProjectGraph(cold, self.scope, self.project)
            found = DraftStore(graph).latest(self.document, self.scope_id)
            self.assertEqual(found.id, saved['id'])
            self.assertEqual(found.payload['fields'], body['fields'])
        finally:
            cold.close()
        self.assertEqual(self.graph.nodes_of_type('Idea'), [])
        self.assertEqual(self.graph.nodes_of_type('Mission'), [])
        self.assertIsNone(DraftStore(ProjectGraph(self.database, self.scope, self.private)).latest(self.document, self.scope_id))
        self.assertEqual(ReviewStore(self.graph).latest(self.document['id'], self.scope_id).id, self.review['id'])

    def test_two_clients_retry_and_compare_and_swap(self):
        body = self.body()
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(self.save, [body, body]))
        first = receipts[0]['draft']
        self.assertEqual(first['id'], receipts[1]['draft']['id'])
        self.assertEqual(sum(r['already_saved'] for r in receipts), 1)
        def edit(title):
            update = {**body, 'request_id':str(uuid4()), 'base_draft_id':first['id'],
                      'fields':{**body['fields'], 'title':title}}
            try:
                return self.save(update)['draft']
            except MaterialError as error:
                self.assertEqual(error.code, 'library.draft_changed')
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, ['First edit', 'Second edit']))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(self.save(body)['draft']['id'], first['id'])
        with self.assertRaisesRegex(MaterialError, 'library.request_conflict'):
            self.save({**body, 'fields':{**body['fields'], 'title':'Reused key'}})

    def test_permissions_revocation_scope_and_actor_are_checked(self):
        import psycopg
        body = self.body()
        self.assertTrue(any(p['id']==str(self.private) for p in destinations(self.graph)))
        self.identities.membership(self.scope.workspace, self.private, self.scope.principal, 'reader')
        with self.assertRaisesRegex(MaterialError, 'library.draft_destination_unavailable'):
            self.save({**body, 'project_id':str(self.private)})
        with self.assertRaises((MaterialError, psycopg.errors.InsufficientPrivilege)):
            self.save(body, self.reader_graph())
        with self.assertRaisesRegex(MaterialError, 'library.draft_owner_required'):
            self.store.save(self.document, body, actor='spoofed-owner', owner=True)
        with self.assertRaisesRegex(MaterialError, 'library.draft_review_required'):
            self.save({**body, 'scope_id':'document'})
        with self.assertRaisesRegex(MaterialError, 'library.draft_fields_invalid'):
            self.save({**body, 'approve':True})
        def revoked_source():
            raise MaterialError('library.source_unavailable', 404)
        with self.assertRaisesRegex(MaterialError, 'library.source_unavailable'):
            self.store.save(self.document, body, actor=self.actor, owner=True, refresh_document=revoked_source)
        self.assertIsNone(self.store.latest(self.document, self.scope_id))

    def test_changed_source_and_review_preserve_existing_draft_binding(self):
        body = self.body()
        saved = self.save(body)['draft']
        ReviewStore(self.graph).save(self.document,
            {**self.review_body,'request_id':str(uuid4()),'base_review_id':self.review['id'],'disposition':'deferred'},
            actor=self.actor, owner=True)
        self.path.write_text('# Workspace plan\n\n## Schedule\nChanged source.\n')
        self.document = self.catalog.scan()[0][0]
        edited = self.save({**body,'request_id':str(uuid4()),'base_draft_id':saved['id'],
                           'fields':{**body['fields'],'title':'Kept draft'}})['draft']
        self.assertTrue(edited['source_changed'])
        self.assertTrue(edited['review_changed'])
        self.assertEqual(edited['source_snapshot'], saved['source_snapshot'])
        self.assertEqual(edited['review_id'], saved['review_id'])

    def test_new_preparation_rejects_a_stale_review(self):
        body = self.body()
        self.path.write_text('# Updated plan\n')
        self.document = self.catalog.scan()[0][0]
        with self.assertRaisesRegex(MaterialError, 'library.draft_review_stale'):
            self.save(body)
        self.assertIsNone(self.store.latest(self.document, self.scope_id))

    def comparison_fixture(self, *, other_project=False):
        graph = ProjectGraph(self.database,self.scope,self.private) if other_project else self.graph
        idea = graph.put_node('Idea',{'text':'Pause scheduled Work','status':'queued'}, {'creator':'fixture'})
        target = dict(id=idea.id,project_id=str(graph.project),digest=idea.digest,relation='same_scope')
        body = {**self.body(),'project_id':str(graph.project),'related_work':[target]}
        draft = self.save(body)['draft']
        link = dict(request_id=str(uuid4()),source_key=self.document['source_key'],scope_id=self.scope_id,
            base_draft_id=draft['id'],review_id=self.review['id'],target=target,note='Use the existing scheduling Idea.')
        return graph,idea,body,draft,link

    def test_matches_find_older_titles_and_inspection_is_bounded(self):
        graph,idea,_,_,_ = self.comparison_fixture()
        for i in range(105):
            graph.put_node('Idea',{'text':f'Unrelated item {i}'},{'creator':'fixture'})
        self.assertEqual(search(graph,'Pause',full_match=True)['items'][0]['id'],idea.id)
        self.assertEqual(search(graph,'Pause')['items'],[])
        huge = graph.put_node('Mission',{'goal':'Bounded inspection','success_criteria':['Visible criteria'],
            'summary':'x'*20000,'private_trace':'NEVER INCLUDE THIS TRACE'}, {'creator':'fixture'})
        detail = record(graph,huge.id)
        self.assertTrue(detail['truncated'])
        self.assertLessEqual(max(len(s['text']) for s in detail['sections']),8000)
        self.assertNotIn('NEVER INCLUDE THIS TRACE',str(detail))
        self.assertEqual(detail['kind'],'Build')

    def test_selected_refs_persist_without_copying_foreign_content(self):
        graph,idea,body,draft,_ = self.comparison_fixture(other_project=True)
        raw = self.graph.get(draft['id']).payload['related_work']
        self.assertEqual(set(raw[0]),{'id','project_id','digest','relation'})
        self.assertEqual(draft['related_work'][0]['title'],'Pause scheduled Work')
        update = {**body,'request_id':str(uuid4()),'base_draft_id':draft['id']}
        update.pop('related_work')
        self.assertEqual(self.save(update)['draft']['related_work'][0]['id'],idea.id)
        self.identities.membership(self.scope.workspace,self.private,self.scope.principal,'reader')
        with self.assertRaisesRegex(MaterialError,'library.draft_destination_unavailable'):
            self.save({**update,'request_id':str(uuid4())})
        self.assertEqual(len(graph.nodes_of_type('Idea')),1)

    def test_link_instead_is_durable_idempotent_and_does_not_change_work(self):
        graph,idea,_,draft,body = self.comparison_fixture()
        original = graph.get(idea.id)
        def submit(value):
            client = ProjectGraph(self.database,self.scope,self.project)
            return link_instead(client,self.document,value,actor=self.actor,owner=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit,[body,body]))
        self.assertEqual(results[0]['link_id'],results[1]['link_id'])
        self.assertEqual(submit({**body,'request_id':str(uuid4())})['link_id'],results[0]['link_id'])
        with self.assertRaisesRegex(MaterialError,'library.request_conflict'):
            submit({**body,'note':'Changed request with the same key'})
        links = review_links(self.graph,self.document,self.scope_id)
        self.assertEqual(len(links),1)
        self.assertEqual(links[0]['target']['title'],'Pause scheduled Work')
        self.assertEqual(graph.get(idea.id).digest,original.digest)
        self.assertEqual(graph.get(idea.id).payload['status'],'queued')
        self.assertEqual(self.store.latest(self.document,self.scope_id).id,draft['id'])
        self.assertEqual(ReviewStore(self.graph).latest(self.document['id'],self.scope_id).id,self.review['id'])
        self.assertEqual(len(graph.nodes_of_type('Idea')),1)
        self.assertEqual(graph.nodes_of_type('Mission'),[])

    def test_links_refuse_wrong_project_stale_scope_and_unauthorized_actor(self):
        graph,idea,_,_,body = self.comparison_fixture(other_project=True)
        for value,code in [({**body,'target':{**body['target'],'project_id':str(self.project)}},'library.comparison_selection_invalid'),
                           ({**body,'base_draft_id':'stale'},'library.draft_changed')]:
            with self.assertRaisesRegex(MaterialError,code):
                link_instead(self.graph,self.document,value,actor=self.actor,owner=True)
        with self.assertRaisesRegex(MaterialError,'library.draft_owner_required'):
            link_instead(self.graph,self.document,body,actor='spoofed',owner=True)
        result = link_instead(self.graph,self.document,body,actor=self.actor,owner=True)
        self.assertTrue(result['link_id'])
        self.identities.membership(self.scope.workspace,self.private,self.scope.principal,'reader')
        with self.assertRaisesRegex(MaterialError,'library.comparison_project_unavailable'):
            link_instead(self.graph,self.document,{**body,'request_id':str(uuid4())},actor=self.actor,owner=True)
        self.assertTrue(review_links(self.reader_graph(),self.document,self.scope_id)[0]['target']['unavailable'])
        self.path.write_text('# Changed source\n')
        changed = self.catalog.scan()[0][0]
        with self.assertRaisesRegex(MaterialError,'library.draft_review_stale'):
            link_instead(self.graph,changed,{**body,'request_id':str(uuid4())},actor=self.actor,owner=True)

    def test_superseded_record_cannot_be_silently_linked(self):
        graph,idea,_,_,body = self.comparison_fixture()
        build = graph.put_node('Mission',{'goal':'Related build'},{'creator':'fixture'})
        attached=link_instead(graph,self.document,{**body,'request_id':str(uuid4()),'target':{**body['target'],'id':build.id,'digest':build.digest}},actor=self.actor,owner=True)
        self.assertTrue(attached['link_id'])
        self.assertEqual(graph.head_of(build.id).id,build.id)
        replacement = graph.put_node('Idea',{'text':'New scheduling scope'},{'creator':'fixture'})
        graph.put_edge(replacement.id,idea.id,'supersedes')
        with self.assertRaisesRegex(MaterialError,'library.comparison_record_changed'):
            link_instead(self.graph,self.document,body,actor=self.actor,owner=True)
        self.assertTrue(selected_views(graph,[body['target']])[0]['changed'])

    def test_duplicate_link_request_survives_later_draft_edits(self):
        graph,_,draft_body,draft,body = self.comparison_fixture()
        first = link_instead(graph,self.document,body,actor=self.actor,owner=True)
        repeated = {**body,'request_id':str(uuid4())}
        self.assertEqual(link_instead(graph,self.document,repeated,actor=self.actor,owner=True)['link_id'],first['link_id'])
        self.save({**draft_body,'request_id':str(uuid4()),'base_draft_id':draft['id'],
                   'fields':{**draft_body['fields'],'title':'A later draft edit'}})
        self.assertEqual(link_instead(graph,self.document,repeated,actor=self.actor,owner=True)['link_id'],first['link_id'])
        with self.assertRaisesRegex(MaterialError,'library.request_conflict'):
            link_instead(graph,self.document,{**repeated,'note':'Changed request'},actor=self.actor,owner=True)
        self.assertEqual(len(review_links(graph,self.document,self.scope_id)),1)

    def promotion_fixture(self, *, foreign=False):
        from agentos import policy
        project=self.private if foreign else self.project
        host=self.identities.host(self.scope.workspace,'Promotion fixture')
        root=str(self.path.parent/'repository')
        self.identities.bind_checkout(self.scope.workspace,host,root,project)
        self.promotion_policy={'brain.enabled':False,'autonomy.low_risk_spec_auto_approval':False}
        original=policy.get_bool
        self.enterContext(mock.patch.object(policy,'get_bool',side_effect=lambda k:self.promotion_policy[k] if k in self.promotion_policy else original(k)))
        service=SimpleNamespace(graph=self.graph,state_root=self.path.parent,registry=SimpleNamespace(host=host),
            _canonical_repository_identity=lambda _:'fixture:'+str(project))
        store=PromotionStore(service)
        draft_body={**self.body(),'project_id':str(project),'fields':{
            **self.body()['fields'],'outcome':'Pause future runs while preserving history.',
            'success_criteria':'Paused schedules create no new runs. Existing history stays visible.'}}
        draft=self.save(draft_body)['draft']
        before=self.graph.mutation_token()
        preview=store.preview(self.document,self.scope_id,draft['id'],'',actor=self.actor,owner=True)
        self.assertEqual(self.graph.mutation_token(),before)
        self.assertTrue(preview['ready'],preview)
        body=dict(request_id=str(uuid4()),source_key=self.document['source_key'],scope_id=self.scope_id,
            draft_revision=draft['id'],checkout=preview['repository']['id'],preview_digest=preview['preview_digest'])
        return store,preview,body,draft_body

    def test_promotion_atomic_cross_project_creation_and_cold_receipt(self):
        store,preview,body,_=self.promotion_fixture(foreign=True)
        before=self.graph.mutation_token()
        self.assertFalse(preview['automation']['brain_enabled'])
        self.assertEqual(self.graph.mutation_token(),before)
        result=store.promote(self.document,body,actor=self.actor,owner=True)['result']
        target=ProjectGraph(self.database,self.scope,self.private)
        idea=target.require(result['idea_id'])
        self.assertIsNone(self.graph.get(idea.id))
        self.assertEqual(idea.provenance['creator'],self.actor)
        self.assertEqual(idea.payload['status'],'queued')
        self.assertIn('Existing history stays visible.',idea.payload['text'])
        self.assertEqual(idea.payload['work_revision']['title'],'Pause scheduled Work')
        self.assertEqual(idea.payload['work_revision']['note']['sections'][0]['heading'],'Outcome')
        self.assertEqual(target.nodes_of_type('Mission'),[])
        self.assertEqual(target.nodes_of_type('Decision'),[])
        cold=Database(self.runtime_dsn)
        try:
            service=SimpleNamespace(**{**vars(store.service),'graph':ProjectGraph(cold,self.scope,self.project)})
            replay=PromotionStore(service).promote(self.document,body,actor=self.actor,owner=True)
            self.assertTrue(replay['already_added'])
            self.assertEqual(replay['result']['idea_id'],idea.id)
        finally:cold.close()

    def test_two_distinct_promotion_requests_converge_and_replay_after_edit(self):
        store,_,body,draft_body=self.promotion_fixture()
        second={**body,'request_id':str(uuid4())}
        def submit(value):
            service=SimpleNamespace(**{**vars(store.service),'graph':ProjectGraph(self.database,self.scope,self.project)})
            return PromotionStore(service).promote(self.document,value,actor=self.actor,owner=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(submit,[body,second]))
        self.assertEqual(results[0]['result']['idea_id'],results[1]['result']['idea_id'])
        self.assertEqual(len(self.graph.nodes_of_type('Idea')),1)
        later=self.save({**draft_body,'request_id':str(uuid4()),'base_draft_id':body['draft_revision'],
                         'fields':{**draft_body['fields'],'title':'Changed scope'}})['draft']
        for original in (body,second):
            self.assertTrue(submit(original)['already_added'])
        with self.assertRaisesRegex(MaterialError,'library.request_conflict'):
            submit({**body,'preview_digest':'altered'})
        existing=store.preview(self.document,self.scope_id,later['id'],'',actor=self.actor,owner=True)
        self.assertTrue(existing['draft_changed'])
        with self.assertRaisesRegex(MaterialError,'library.promotion_already_exists'):
            submit({**body,'request_id':str(uuid4()),'draft_revision':later['id']})
        self.assertEqual(len(self.graph.nodes_of_type('Idea')),1)

    def test_promotion_rollback_does_not_leave_an_orphan_idea(self):
        store,_,body,_=self.promotion_fixture(foreign=True)
        with mock.patch.object(self.graph,'put_edge',side_effect=RuntimeError('receipt failure')):
            with self.assertRaisesRegex(RuntimeError,'receipt failure'):
                store.promote(self.document,body,actor=self.actor,owner=True)
        target=ProjectGraph(self.database,self.scope,self.private)
        self.assertEqual(target.nodes_of_type('Idea'),[])
        self.assertIsNone(store.existing(self.graph.require(body['draft_revision'])))

    def test_promotion_context_source_and_owner_changes_fail_closed(self):
        store,_,body,_=self.promotion_fixture(foreign=True)
        self.promotion_policy['autonomy.low_risk_spec_auto_approval']=True
        with self.assertRaisesRegex(MaterialError,'library.promotion_context_changed'):
            store.promote(self.document,body,actor=self.actor,owner=True)
        self.promotion_policy['autonomy.low_risk_spec_auto_approval']=False
        with self.assertRaisesRegex(MaterialError,'library.promotion_owner_required'):
            store.promote(self.document,body,actor='forged-author',owner=True)
        with self.assertRaisesRegex(MaterialError,'library.promotion_owner_required'):
            store.promote(self.document,body,actor=self.actor,owner=False)
        with self.assertRaisesRegex(MaterialError,'library.promotion_fields_invalid'):
            store.promote(self.document,{**body,'allow_execution':True},actor=self.actor,owner=True)
        self.identities.membership(self.scope.workspace,self.private,self.scope.principal,'reader')
        with self.assertRaisesRegex(MaterialError,'library.comparison_project_unavailable'):
            store.promote(self.document,body,actor=self.actor,owner=True)
        self.identities.membership(self.scope.workspace,self.private,self.scope.principal,'owner')
        self.path.write_text('# Changed source\n')
        changed=self.catalog.scan()[0][0]
        with self.assertRaisesRegex(MaterialError,'library.promotion_review_stale'):
            store.promote(self.document,body,actor=self.actor,owner=True,refresh_document=lambda:changed)
        self.assertEqual(ProjectGraph(self.database,self.scope,self.private).nodes_of_type('Idea'),[])

    def test_promotion_validates_fields_and_does_not_accept_forged_grants(self):
        store,_,body,draft_body=self.promotion_fixture()
        self.promotion_policy['brain.enabled']=True
        self.graph.put_node('Decision',{'kind':'operator_brain.goal_delegation',
            'repository_identity':'fixture:'+str(self.project),'scope_kind':'repository_owner_queued',
            'repo_root':str(self.path.parent/'repository'),'action_classes':['plan_queued','mission_approval']},
            {'creator':'operator-brain'})
        view=store.preview(self.document,self.scope_id,body['draft_revision'],'',actor=self.actor,owner=True)
        self.assertFalse(view['automation']['planning_automatic'])
        self.assertEqual(view['automation']['repository_grants'],[])
        changed=self.save({**draft_body,'request_id':str(uuid4()),'base_draft_id':body['draft_revision'],
                          'fields':{**draft_body['fields'],'dependencies':'some future capability','success_criteria':''}})['draft']
        view=store.preview(self.document,self.scope_id,changed['id'],'',actor=self.actor,owner=True)
        self.assertFalse(view['ready'])
        self.assertEqual({e['field'] for e in view['errors']},{'dependencies','success_criteria'})
        oversized=self.save({**draft_body,'request_id':str(uuid4()),'base_draft_id':changed['id'],
            'fields':{**draft_body['fields'],'title':'t'*200,'constraints':'c'*10000,'included_scope':'s'*10000}})['draft']
        view=store.preview(self.document,self.scope_id,oversized['id'],'',actor=self.actor,owner=True)
        self.assertEqual({e['field'] for e in view['errors']},{'title','scope'})
        self.assertFalse(view['ready'])

    def test_explicit_review_reconciliation_keeps_draft_fields(self):
        store,_,body,draft_body=self.promotion_fixture()
        self.path.write_text('# Workspace plan\n\n## Schedule\nNew source version.\n')
        self.document=self.catalog.scan()[0][0]
        review=ReviewStore(self.graph).save(self.document,{**self.review_body,
            'request_id':str(uuid4()),'base_review_id':self.review['id'],'source_digest':self.document['digest']},
            actor=self.actor,owner=True)['review']
        update={**draft_body,'request_id':str(uuid4()),'base_draft_id':body['draft_revision'],'review_id':review['id']}
        with self.assertRaisesRegex(MaterialError,'library.draft_binding_changed'):
            self.save(update)
        refreshed=self.save({**update,'rebind_review':True})['draft']
        self.assertEqual(refreshed['fields'],draft_body['fields'])
        self.assertEqual(refreshed['source_digest'],self.document['digest'])
        self.assertTrue(store.preview(self.document,self.scope_id,refreshed['id'],'',actor=self.actor,owner=True)['ready'])

    def test_promoted_work_keeps_dependencies_parseable_after_opening(self):
        from agentos.library_promotion import work_document
        from agentos.work_product import WorkProduct
        from agentos.brain_delegation import unparseable_dependency_entries
        dependency=self.graph.put_node('Idea',{'text':'Foundation','status':'queued'},{'creator':self.actor})
        fields={**self.body()['fields'],'dependencies':dependency.id}
        document=work_document(fields,[dict(id=dependency.id,relation='reference')])
        self.assertEqual(unparseable_dependency_entries(self.graph,WorkProduct._planning_text(document)),[])
