"""Native behavior for source continuation, collections, and combined-source Ideas."""
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests import test_library_source_http as source_http


class LibraryOrganizationTest(unittest.TestCase):
    setUp = source_http.LibrarySourceHTTPTest.setUp
    request = source_http.LibrarySourceHTTPTest.request

    def sources(self):
        (self.active['root']/'sources/research.md').write_text('# Recovery research\n\n## Retry\nPreserve progress after interruption.\n')
        status, page, _ = self.request('/library/materials')
        self.assertEqual(status,200,page)
        return page['materials']

    def candidate(self, docs=None):
        docs=docs or self.sources()
        body=dict(request_id=str(uuid4()),title='Reliable scheduled work',note='Preserve operator control and recover progress.',
            sources=[dict(id=d['id'],digest=d['digest'],scope_id='document',excerpt='') for d in docs])
        status,saved,_=self.request('/library/candidates',body)
        self.assertEqual(status,200,saved)
        return body,saved

    def test_capture_continues_and_retries_without_skipping_budget_boundary(self):
        folder=self.active['root']/'sources'
        (folder/'plan.md').unlink()
        for i in range(7):(folder/f'{i}.txt').write_text('document '+str(i)+'\n'+'a'*30)
        with patch('agentos.library_source_adapters.MAX_SOURCE_BYTES',100),patch('agentos.library_source_adapters.MAX_FILES',3):
            body=dict(request_id=str(uuid4()))
            status,first,_=self.request('/library/sources/refresh',body)
            self.assertEqual(status,200,first);self.assertEqual(first['captured'],2);self.assertEqual(first['remaining'],5)
            self.assertEqual(self.request('/library/sources/refresh',body)[1],first)
            totals=first['captured']
            while not first['complete']:
                status,first,_=self.request('/library/sources/refresh',dict(request_id=str(uuid4())))
                self.assertEqual(status,200,first);totals+=first['captured']
            self.assertEqual(totals,7)
            status,sources,_=self.request('/library/sources')
            capture=sources['sources'][0]['capture']
            self.assertIsNotNone(capture['last_complete_at'])
            self.assertEqual(capture['remaining'],0)
            page=self.request('/library/materials')[1]
            self.assertEqual(page['total'],7)
            later=next(d for d in page['materials'] if d['path']=='6.txt')
            self.assertEqual(later['original_status'],'not_checked')
            route='/library/materials/'+later['id']
            self.assertEqual(self.request(route+'?digest=not-the-source-digest')[0],409)
            self.assertEqual(self.request(route+'?digest='+later['digest'])[1]['original_status'],'available')
            self.assertEqual(self.request('/library/sources/refresh',dict(request_id=str(uuid4())),role='writer')[0],403)

    def test_collection_revision_retry_and_private_membership(self):
        docs=self.sources();member=lambda d:{k:d[k] for k in ('id','source_id','source_key')}
        body=dict(id=str(uuid4()),request_id=str(uuid4()),base_revision=None,name='Reliability',members=[member(docs[0])],archived=False)
        self.assertEqual(self.request('/library/collections',body,csrf=False)[0],403)
        self.assertEqual(self.request('/library/collections',body,role='writer')[0],403)
        status,saved,_=self.request('/library/collections',body)
        self.assertEqual(status,200,saved)
        self.assertEqual(self.request('/library/collections',body)[1],saved)
        self.assertEqual(self.request('/library/collections',{**body,'request_id':str(uuid4()),'name':'Other'})[0],409)
        page=self.request('/library/materials?collection='+body['id'])[1]
        self.assertEqual([d['id'] for d in page['materials']],[docs[0]['id']])
        update={**body,'request_id':str(uuid4()),'base_revision':saved['revision'],'members':[member(d) for d in docs]}
        self.assertEqual(self.request('/library/collections',update)[0],200)
        self.assertEqual(self.request('/library/materials?collection='+body['id'])[1]['total'],2)
        config=self.active['root']/'state/library-sources.json'
        raw=json.loads(config.read_text());raw['projects']={};config.write_text(json.dumps(raw))
        organization=self.request('/library/organization')[1]
        self.assertEqual(organization['collections'][0]['members'],[])
        self.assertEqual(self.request('/library/materials?collection='+body['id'])[1]['total'],0)

    def test_saved_review_and_draft_search_and_distinct_outcomes(self):
        body,saved=self.candidate()
        self.assertEqual(self.request('/library/candidates',body)[1],saved)
        self.assertEqual(len(self.active['graph'].nodes_of_type('Idea')),0)
        route='/library/materials/'+saved['id']+'/idea-draft'
        data=self.request(route)[1];draft=data['draft']
        changed=dict(request_id=str(uuid4()),source_key=self.request('/library/materials/'+saved['id']+'?digest='+saved['digest'])[1]['source_key'],
            scope_id='document',review_id=draft['review_id'],base_draft_id=draft['id'],project_id=draft['project_id'],
            fields={**draft['fields'],'constraints':'Unique zephyr constraint','success_criteria':'Recover after a restart.'})
        response=self.request(route,changed)
        self.assertEqual(response[0],200,response)
        self.assertEqual(self.request('/library/materials?q=zephyr&work=prepared')[1]['total'],1)
        self.assertEqual(self.request('/library/materials?q=operator&state=worth_pursuing')[1]['total'],1)
        snippet=self.request('/library/materials?q=operator&state=worth_pursuing')[1]['materials'][0]['description']
        self.assertNotIn('library_source_',snippet)
        other={**body,'request_id':str(uuid4()),'title':'Separate outcome'}
        status,second,_=self.request('/library/candidates',other)
        self.assertEqual(status,200,second);self.assertNotEqual(second['id'],saved['id'])
        self.assertEqual(self.request('/library/materials?work=prepared')[1]['total'],2)

    def test_candidate_rejects_changed_excerpts_and_revoked_sources(self):
        docs=self.sources();body,saved=self.candidate(docs)
        invalid={**body,'request_id':str(uuid4()),'sources':[{**body['sources'][0],'excerpt':'invented quotation'}]}
        self.assertEqual(self.request('/library/candidates',invalid)[0],409)
        self.assertEqual(self.request('/library/candidates',{**body,'request_id':str(uuid4())},role='reader')[0],403)
        (self.active['root']/'sources/plan.md').write_text('# Changed plan\nDifferent scope.')
        self.assertEqual(self.request('/library/candidates',{**body,'request_id':str(uuid4())})[0],409)
        doc=self.request('/library/materials/'+saved['id']+'?digest='+saved['digest'])[1]
        self.assertTrue(any(r['status']=='changed' for r in doc['candidate_freshness']))
        route='/library/materials/'+saved['id']+'/idea-draft';draft=self.request(route)[1]['draft']
        status,error,_=self.request(route+'/promotion?scope=document&draft_revision='+draft['id'])
        self.assertEqual((status,error.get('error')),(409,'library.candidate_sources_changed'))
        self.assertEqual(self.request('/library/materials?state=needs_recheck')[1]['total'],1)
        request=dict(id=saved['id'],digest=saved['digest'],request_id=str(uuid4()))
        status,rechecked,_=self.request('/library/candidates/recheck',request)
        self.assertEqual(status,200,rechecked)
        self.assertNotEqual(rechecked['digest'],saved['digest'])
        self.assertEqual(self.request('/library/candidates/recheck',request)[1],rechecked)
        after=self.request(route)[1]['draft']
        self.assertEqual(after['fields'],draft['fields']);self.assertTrue(after['source_changed'])
        collection=dict(id=str(uuid4()),request_id=str(uuid4()),base_revision=None,name='Combined evidence',archived=False,
            members=[{k:doc[k] for k in ('id','source_id','source_key')}])
        self.assertEqual(self.request('/library/collections',collection)[0],200)
        config=self.active['root']/'state/library-sources.json';raw=json.loads(config.read_text());raw['projects']={};config.write_text(json.dumps(raw))
        self.assertEqual(self.request('/library/materials/'+saved['id']+'?digest='+saved['digest'])[0],404)
        self.assertEqual(self.request('/library/materials?q=operator')[1]['total'],0)
        self.assertEqual(self.request('/library/organization')[1]['collections'][0]['members'],[])

    def test_concurrent_candidate_requests_create_one_draft(self):
        from concurrent.futures import ThreadPoolExecutor
        docs=self.sources()
        body=dict(request_id=str(uuid4()),title='One outcome',note='One owner assessment.',
            sources=[dict(id=d['id'],digest=d['digest'],scope_id='document',excerpt='') for d in docs])
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses=list(pool.map(lambda _:self.request('/library/candidates',body),range(2)))
        self.assertTrue(all(r[0]==200 for r in responses),responses)
        self.assertEqual(responses[0][1],responses[1][1])
        self.assertEqual(self.request('/library/materials?work=prepared')[1]['total'],1)
        self.assertEqual(len(self.active['graph'].nodes_of_type('Idea')),0)

    def test_original_selection_requires_explicit_owner_inspection(self):
        folder=self.active['root']/'sources';(folder/'reference.pdf').write_bytes(b'%PDF-fixture\nopaque original')
        doc=next(d for d in self.request('/library/materials')[1]['materials'] if d['format']=='pdf')
        body=dict(request_id=str(uuid4()),title='Use visual reference',note='Use the inspected original as a reference.',
            sources=[dict(id=doc['id'],digest=doc['digest'],scope_id='document',excerpt='')])
        status,error,_=self.request('/library/candidates',body)
        self.assertEqual((status,error.get('error')),(409,'library.candidate_original_review_required'))
        body['sources'][0]['original_reviewed']=True
        status,saved,_=self.request('/library/candidates',body)
        self.assertEqual(status,200,saved)
        result=self.request('/library/materials/'+saved['id']+'?digest='+saved['digest'])[1]
        self.assertEqual(result['candidate_sources'][0]['selection'],'original')

    def test_attach_to_work_is_durable_visible_and_does_not_modify_work(self):
        _,saved=self.candidate();graph=self.active['graph']
        work=graph.put_node('Conversation',dict(title='Existing exploration',turns=[dict(role='user',text='Explore scheduling')]),{'creator':str(graph.scope.principal)})
        route='/library/materials/'+saved['id']+'/idea-draft';draft=self.request(route)[1]['draft']
        doc=self.request('/library/materials/'+saved['id']+'?digest='+saved['digest'])[1]
        body=dict(request_id=str(uuid4()),source_key=doc['source_key'],scope_id='document',base_draft_id=draft['id'],review_id=draft['review_id'],
            target=dict(id=work.id,digest=work.digest,project_id=str(graph.project),relation='reference'),note='Supports this exploration.')
        status,result,_=self.request(route+'/link-existing',body)
        self.assertEqual(status,200,result)
        self.assertTrue(self.request(route+'/link-existing',body)[1]['already_linked'])
        self.assertEqual(graph.head_of(work.id).id,work.id)
        self.assertEqual(len(graph.nodes_of_type('Idea')),0)
        refs=self.request('/library/work-references?target='+work.id)[1]['references']
        self.assertEqual(len(refs),1);self.assertEqual(refs[0]['material_id'],saved['id'])
        self.assertEqual(self.request('/library/materials?work=linked')[1]['total'],1)
        self.assertEqual(self.request('/library/materials?work=promoted')[1]['total'],0)

    def test_combined_candidate_promotes_only_after_explicit_preview_and_confirmation(self):
        _,saved=self.candidate()
        route='/library/materials/'+saved['id']+'/idea-draft'
        draft=self.request(route)[1]['draft']
        doc=self.request('/library/materials/'+saved['id']+'?digest='+saved['digest'])[1]
        body=dict(request_id=str(uuid4()),source_key=doc['source_key'],scope_id='document',
            review_id=draft['review_id'],base_draft_id=draft['id'],project_id=draft['project_id'],
            fields={**draft['fields'],'success_criteria':'Resume from the last completed step after interruption.'})
        status,updated,_=self.request(route,body)
        self.assertEqual(status,200,updated)
        draft=updated['draft']
        status,preview,_=self.request(route+'/promotion?scope=document&draft_revision='+draft['id'])
        self.assertEqual(status,200,preview);self.assertTrue(preview['ready'],preview)
        self.assertEqual(len(self.active['graph'].nodes_of_type('Idea')),0)
        confirm=dict(request_id=str(uuid4()),source_key=doc['source_key'],scope_id='document',
            draft_revision=draft['id'],checkout=preview['repository']['id'],preview_digest=preview['preview_digest'])
        self.assertEqual(self.request(route+'/promotion',{**confirm,'preview_digest':'not-the-shown-preview'})[0],409)
        self.assertEqual(self.request(route+'/promotion',confirm,role='writer')[0],403)
        status,promoted,_=self.request(route+'/promotion',confirm)
        self.assertEqual(status,200,promoted)
        self.assertTrue(self.request(route+'/promotion',confirm)[1]['already_added'])
        self.assertEqual(len(self.active['graph'].nodes_of_type('Idea')),1)
        self.assertEqual(self.request('/library/materials?work=promoted')[1]['total'],1)
        references=self.request('/library/work-references?target='+promoted['result']['idea_id'])[1]['references']
        self.assertEqual(references[0]['material_id'],saved['id'])


if __name__=='__main__':unittest.main()
