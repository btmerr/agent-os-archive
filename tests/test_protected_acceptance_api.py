"""Normal native HTTP authority for private acceptance configuration."""
import json
import unittest
from tests import test_library_source_http as source_http
from agentos.protected_acceptance_view import project,proof_row
from agentos.protected_acceptance import SuiteStore


class ProtectedAcceptanceAPITest(unittest.TestCase):
    setUp=source_http.LibrarySourceHTTPTest.setUp
    request=source_http.LibrarySourceHTTPTest.request

    def test_owner_registration_private_metadata_and_revocation(self):
        _,sources,_=self.request('/library/sources')
        body=dict(name='Owner suite',checkout=sources['repositories'][0]['id'],outcome='A concrete outcome',
            checks=[dict(id='one',argv=['python3','app.py','input'],expected_stdout='private-expected-732\n',expected_exit=0)],
            authoritative_tests=['test_app.py'])
        for role in ('reader','writer'):
            self.assertEqual(self.request('/protected-acceptance/suites',body,role=role)[0],403)
        self.assertEqual(self.request('/protected-acceptance/suites',body,csrf=False)[0],403)
        status,saved,_=self.request('/protected-acceptance/suites',body)
        self.assertEqual(status,200,saved)
        ref={k:saved[k] for k in ('suite_id','digest')}
        payload=dict(outcome=body['outcome'],repository={'root':sources['repositories'][0]['root']},protected_acceptance=ref)
        view=project(self.active['service'],dict(mission=payload,run_id=None))
        self.assertEqual(proof_row(view)['status'],'not_recorded')
        status,listed,_=self.request('/protected-acceptance/suites',role='reader')
        self.assertEqual(status,200,listed)
        self.assertNotIn('private-expected',json.dumps(listed))
        route='/protected-acceptance/suites/'+saved['suite_id']+'/revoke'
        self.assertEqual(self.request(route,{},role='writer')[0],403)
        self.assertEqual(self.request(route,{})[0],200)
        view=project(self.active['service'],dict(mission=payload,run_id=None))
        self.assertEqual(view['binding'],'unavailable')
        self.assertEqual(proof_row(view)['status'],'failed')

    def test_unsupported_commands_and_unregistered_repository_are_refused(self):
        _,sources,_=self.request('/library/sources')
        body=dict(name='Invalid',checkout=sources['repositories'][0]['id'],outcome='Outcome',authoritative_tests=[],
            checks=[dict(id='one',argv=['python3','-c','print(1)'],expected_stdout='1\n',expected_exit=0)])
        self.assertEqual(self.request('/protected-acceptance/suites',body)[0],400)
        body['checkout']='not-registered'
        self.assertEqual(self.request('/protected-acceptance/suites',body)[0],403)


class TestMutationReviewTest(unittest.TestCase):
    def test_existing_reviewer_must_confirm_the_additional_obligation(self):
        from tests.test_overseer import _real_diff_repo,_StubTransport
        from agentos.manifest import generate_manifest
        from agentos.overseer import gate
        from agentos.protected_acceptance import review_payload
        tmp,repo,base,head=_real_diff_repo();self.addCleanup(tmp.cleanup)
        manifest=generate_manifest(repo,base,head)
        obligation='Test mutation bound-diff: inspect a.txt and confirm the change preserves the authoritative checks.'
        ref={'suite_id':'00000000-0000-0000-0000-000000000001','digest':'sha256:'+'1'*64}
        mission=review_payload({'protected_acceptance':ref,'success_criteria':['Correct result']},
            {'suite':ref,'passed':True,'test_mutations':[obligation]})
        reply={'approve':True,'blockers':[],'notes':'Checked the candidate.',
            'reviewed_criteria':[{'criterion':'Correct result','citation':'a.txt:1'}]}
        kwargs=dict(mission=mission,worktree_path=str(repo),base_commit=base,head_commit=head,stats={},
            verification_observations=[],manifest=manifest.to_dict(),manifest_digest=manifest.digest)
        denied=gate(**kwargs,review_transports=[_StubTransport('reviewer',reply)])
        self.assertFalse(denied.approve)
        self.assertIn('criterion_unverified.2',denied.blockers)
        reply['reviewed_criteria'].append({'criterion':obligation,'citation':'a.txt:1; assertion-preservation review'})
        approved=gate(**kwargs,review_transports=[_StubTransport('reviewer',reply)])
        self.assertTrue(approved.approve,approved)
