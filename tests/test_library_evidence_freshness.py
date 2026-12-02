"""Cited evidence checks against disposable native graph and Git fixtures."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4
import subprocess

from tests.native_case import NativeCase
from agentos.library_evidence_freshness import evidence_status, binding, require_current
from agentos.library_materials import MaterialError


class EvidenceFreshnessTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.root/'feature.py').write_text('enabled = True\n')
        self.commit()
        blob = self.git('rev-parse', 'HEAD:feature.py').strip()
        self.bundle = dict(repository_root=str(self.root), evidence=[dict(
            id='code-1', kind='implementation', title='feature.py', path='feature.py', blob=blob)])
        self.result = dict(proposal=dict(claims=[dict(evidence_ids=['code-1'])]))
        self.service = SimpleNamespace()
        self.patch = mock.patch('agentos.library_promotion_context.repositories',return_value=[dict(root=str(self.root))])
        self.patch.start(); self.addCleanup(self.patch.stop)

    def git(self, *args):
        return subprocess.check_output(['git','-C',str(self.root),*args],text=True)

    def commit(self):
        self.git('add', '.'); self.git('commit', '-qm', 'Fixture')

    def status(self):
        return evidence_status(self.graph,self.bundle,self.result,service=self.service,canonical=lambda root:root)

    def test_unrelated_commit_and_graph_writes_stay_current(self):
        (self.root/'other.py').write_text('other = True\n'); self.commit()
        self.graph.put_node('Idea',dict(text='Unrelated'),dict(creator='fixture'))
        self.assertEqual(self.status()['status'],'current')

    def test_changed_and_deleted_cited_file_block_current_claim(self):
        (self.root/'feature.py').write_text('enabled = False\n'); self.commit()
        self.assertEqual(self.status()['status'],'changed')
        with self.assertRaisesRegex(MaterialError,'review_evidence_changed'):
            require_current(self.status())
        (self.root/'feature.py').unlink(); self.commit()
        self.assertEqual(self.status()['status'],'changed')

    def test_foreign_repository_denied_before_git_read(self):
        self.bundle['repository_root']='/foreign/repository'
        with mock.patch('agentos.library_review_evidence.git') as read:
            self.assertEqual(self.status()['status'],'unavailable')
            read.assert_not_called()

    def test_only_cited_work_version_invalidates(self):
        idea=self.graph.put_node('Idea',dict(text='Cited'),dict(creator='fixture'))
        self.bundle['evidence'].append(dict(id='work-1',kind='work',title='Cited',record_id=idea.id,digest=idea.digest))
        newer=self.graph.put_node('Idea',dict(text='Revised'),dict(creator='fixture'))
        self.graph.put_edge(newer.id,idea.id,'supersedes')
        self.assertEqual(self.status()['status'],'current')
        self.result['proposal']['claims'][0]['evidence_ids'].append('work-1')
        self.assertEqual(self.status()['changes'][0]['id'],'work-1')
        saved=binding(self.bundle,self.result)
        self.assertEqual(evidence_status(self.graph,saved,service=self.service,canonical=lambda root:root)['status'],'changed')

    def test_material_state_marks_only_current_saved_agent_evidence(self):
        from agentos.library_reviews import ReviewStore
        doc=dict(id='material',digest='source-digest',source_key='source')
        payload=dict(kind='library.review',material_id=doc['id'],source_digest=doc['digest'],source_key=doc['source_key'],
                     scope_id='document',disposition='worth_pursuing',agent_proposal=dict(evidence_binding=binding(self.bundle,self.result)))
        self.graph.put_node('Evidence',payload,dict(creator='fixture'))
        reviews=ReviewStore(self.graph,service=self.service,canonical=lambda root:root)
        def state():return reviews.state(doc,reviews.summaries()[doc['id']])
        self.assertEqual(state()['status'],'worth_pursuing')
        self.assertFalse(state()['needs_review'])
        (self.root/'other.py').write_text('unrelated = True\n');self.commit()
        self.assertEqual(state()['status'],'worth_pursuing')
        (self.root/'feature.py').write_text('enabled = False\n');self.commit()
        self.assertEqual(state()['status'],'evidence_changed')
        self.assertTrue(state()['needs_review'])
        self.assertEqual(reviews.state(doc)['status'],'evidence_changed')
        self.assertEqual(ReviewStore(self.graph).state(doc)['status'],'worth_pursuing')
        with mock.patch('agentos.library_promotion_context.repositories',return_value=[]):
            self.assertEqual(state()['status'],'evidence_unavailable')
            self.assertTrue(state()['needs_review'])
        manual={key:value for key,value in payload.items() if key!='agent_proposal'}
        self.graph.put_node('Evidence',manual,dict(creator='fixture'))
        self.assertEqual(state()['status'],'worth_pursuing')
        self.assertFalse(state()['needs_review'])

    def test_original_review_requires_owner_exact_bytes_and_explicit_attestation(self):
        from agentos.library_reviews import ReviewStore
        from agentos.library_source_adapters import document_from_bytes
        from agentos.storage.blobs import BlobStore
        from agentos.library_agent_review_jobs import ReviewJobs
        source=dict(id='imported',name='Imported',mode='import',root=str(self.root))
        doc=document_from_bytes(source,'diagram.pdf',b'%PDF fixture original')
        body=dict(request_id=str(uuid4()),source_key=doc['source_key'],source_digest=doc['digest'],scope_id='document',
                  base_review_id=None,disposition='worth_pursuing',note='I checked the original diagram.',links=[])
        reviews=ReviewStore(self.graph)
        actor=str(self.scope.principal)
        with self.assertRaisesRegex(MaterialError,'source_not_reviewable'):
            reviews.save(doc,body,actor=actor,owner=True)
        accepted={**body,'original_reviewed':True}
        for altered in ({**doc,'snapshot_only':True},{**doc,'original_bytes':b'changed'},
                        {k:v for k,v in doc.items() if k!='original_bytes'}):
            with self.assertRaisesRegex(MaterialError,'source_not_reviewable'):
                reviews.save(altered,accepted,actor=actor,owner=True)
        with self.assertRaisesRegex(MaterialError,'source_not_reviewable'):
            reviews.save(doc,{**accepted,'proposal_job_id':'agent-result'},actor=actor,owner=True)
        with self.assertRaisesRegex(MaterialError,'review_invalid'):
            reviews.save(doc,{**accepted,'original_reviewed':'yes'},actor=actor,owner=True)
        self.identities.membership(self.scope.workspace,self.project,self.reader,'writer')
        with self.assertRaisesRegex(MaterialError,'owner_required'):
            ReviewStore(self.reader_graph()).save(doc,accepted,actor=str(self.reader),owner=True)
        blobs=BlobStore(self.root/'originals');retained={**doc,'original_ref':blobs.put(doc['original_bytes'])}
        retained.pop('original_bytes')
        saved=ReviewStore(self.graph,blobs).save(retained,accepted,actor=actor,owner=True)
        self.assertEqual(saved['review']['review_basis'],'original')
        self.assertTrue(ReviewStore(self.graph,blobs).save(retained,accepted,actor=actor,owner=True)['already_saved'])
        self.assertEqual(self.graph.nodes_of_type('Idea'),[])
        with self.assertRaisesRegex(MaterialError,'source_not_reviewable'):
            ReviewJobs(SimpleNamespace(graph=self.graph),None,None).start(doc,{})

    def test_stale_human_save_and_promotion_refused_then_new_review_preserves_edits(self):
        from agentos.library_reviews import ReviewStore
        from agentos.library_drafts import DraftStore, FIELDS
        from agentos.library_promotion import PromotionStore
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        from agentos.library_materials import MaterialsCatalog
        (self.root/'plan.md').write_text('# Plan\n\nBuild the feature.')
        document=MaterialsCatalog([dict(id='plans',name='Plans',root=str(self.root),mode='folder')]).scan()[0][0]
        self.bundle.update(material_id=document['id'],source_key=document['source_key'],source_digest=document['digest'],scope_id='document')
        blobs=BlobStore(self.root/'blobs'); jobs=JobStore(self.database,blobs)
        actor=str(self.scope.principal)
        def complete():
            job_id=str(uuid4())
            with self.graph.transaction() as tx:
                jobs.accept_locked(tx.conn,tx.scope,tx.project,job_id=job_id,kind='library_review',request={},meta={})
            claim=jobs.claim(self.scope,self.project,job_id,expected_version=0)
            jobs.finish(self.scope,self.project,job_id,claim['token'],result=dict(bundle=self.bundle,**self.result,engine='fixture'))
            return job_id
        body=dict(request_id=str(uuid4()),source_key=document['source_key'],source_digest=document['digest'],scope_id='document',
                  base_review_id=None,disposition='worth_pursuing',note='Keep my edited assessment.',links=[],proposal_job_id=complete())
        reviews=ReviewStore(self.graph,blobs,service=self.service,canonical=lambda root:root)
        review=reviews.save(document,body,actor=actor,owner=True)['review']
        fields={key:'' for key in FIELDS}; fields.update(title='Useful feature',outcome='Build it.',success_criteria='It works.')
        draft_body=dict(request_id=str(uuid4()),source_key=document['source_key'],scope_id='document',review_id=review['id'],
                        base_draft_id=None,project_id=str(self.project),fields=fields)
        drafts=DraftStore(self.graph); draft=drafts.save(document,draft_body,actor=actor,owner=True)['draft']
        (self.root/'feature.py').write_text('enabled = False\n'); self.commit()
        stale={**body,'request_id':str(uuid4()),'base_review_id':review['id'],'proposal_reconciled':True}
        with self.assertRaisesRegex(MaterialError,'review_evidence_changed'):
            reviews.save(document,stale,actor=actor,owner=True)
        promotion=PromotionStore(SimpleNamespace(graph=self.graph))
        with self.assertRaisesRegex(MaterialError,'review_evidence_changed'):
            promotion.preview(document,'document',draft['id'],'',actor=actor,owner=True)
        self.assertEqual(self.graph.nodes_of_type('Idea'),[])
        self.bundle['evidence'][0]['blob']=self.git('rev-parse','HEAD:feature.py').strip()
        renewed={**stale,'request_id':str(uuid4()),'proposal_job_id':complete()}
        fresh=reviews.save(document,renewed,actor=actor,owner=True)['review']
        updated=drafts.save(document,{**draft_body,'request_id':str(uuid4()),'base_draft_id':draft['id'],
            'review_id':fresh['id'],'rebind_review':True},actor=actor,owner=True)['draft']
        self.assertEqual(fresh['note'],body['note'])
        self.assertEqual(updated['fields'],fields)
        self.assertEqual(fresh['evidence_freshness']['status'],'current')
