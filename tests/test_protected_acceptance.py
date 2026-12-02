"""Private owner suites, real contained checks, tampering and delivery bindings."""
import copy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentos.protected_acceptance import SuiteStore,run_checks,proof_valid,review_payload,FIELD
from agentos.errors import ServiceError
from agentos.manifest import generate_manifest
from agentos.mission import mission_digest
from agentos.runner.verify import VerificationRunner
from tests.native_case import NativeCase
from tests.support import git


class ProtectedAcceptanceTest(NativeCase):
    def setUp(self):
        super().setUp();tmp=TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.repo=self.root/'repo';self.repo.mkdir()
        self.repo=self.repo.resolve()
        git(self.repo,'init','-q');git(self.repo,'config','user.name','fixture');git(self.repo,'config','user.email','fixture@example.invalid')
        (self.repo/'app.py').write_text('import sys\nprint(0)\n')
        (self.repo/'test_visible.py').write_text('assert True\n')
        git(self.repo,'add','.');git(self.repo,'commit','-qm','buggy base')
        self.base=git(self.repo,'rev-parse','HEAD').strip()
        self.service=SimpleNamespace(graph=self.graph,state_root=self.root/'state')
        self.store=SuiteStore(self.service)
        self.suite=dict(name='Add integers',repository=str(self.repo),outcome='Add the requested integers.',
            authoritative_tests=['test_visible.py'],checks=[dict(id='positive',argv=['python3','app.py','2','3'],expected_stdout='5\n',expected_exit=0),
                dict(id='negative',argv=['python3','app.py','-7','2'],expected_stdout='-5\n',expected_exit=0)])
        meta=self.store.register(self.suite,actor=str(self.scope.principal),owner=True)
        self.payload=dict(repository={'root':str(self.repo),'base_commit':self.base},outcome=self.suite['outcome'],
            success_criteria=['Correct addition'],protected_acceptance={k:meta[k] for k in ('suite_id','digest')})
        self.run_dir=self.root/'run';self.runner=VerificationRunner(output_root=self.run_dir/'verification')

    def candidate(self,source,*,mutate=False):
        (self.repo/'app.py').write_text(source)
        if mutate:(self.repo/'test_visible.py').write_text('# weakened visible test\npass\n')
        git(self.repo,'add','.');git(self.repo,'commit','-qm','candidate')
        head=git(self.repo,'rev-parse','HEAD').strip();manifest=generate_manifest(self.repo,self.base,head)
        observations,summary=run_checks(self.service,self.payload,self.runner,cwd=self.repo,
            manifest=manifest.to_dict(),manifest_digest=manifest.digest)
        return head,manifest,observations,summary

    def test_real_checks_reject_wrong_and_overfit_repairs_then_accept_correct(self):
        _,_,_,wrong=self.candidate('import sys\nprint(0)\n# changed\n',mutate=True)
        self.assertFalse(wrong['passed'],wrong)
        _,_,_,overfit=self.candidate('print(5)\n')
        self.assertFalse(overfit['passed'],overfit)
        head,manifest,observations,correct=self.candidate('import sys\nprint(sum(map(int,sys.argv[1:])))\n')
        self.assertTrue(correct['passed'],correct)
        self.assertEqual(len(correct['test_mutations']),1)
        self.assertEqual(len(review_payload(self.payload,correct)['success_criteria']),2)
        run=self.graph.put_node('Run',{'run_dir':str(self.run_dir)},{'creator':'fixture'})
        ev=self.graph.put_node('Evidence',dict(head_commit=head,manifest_digest=manifest.digest,
            observations=observations,protected_acceptance=correct),{'creator':'agentos'})
        self.graph.put_edge(run.id,ev.id,'produced')
        allocation=SimpleNamespace(worktree_path=self.repo,base_commit=self.base)
        self.assertTrue(proof_valid(self.service,self.payload,run,allocation,head))
        (Path(observations[0]['stdout_path'])).write_text('forged')
        self.assertFalse(proof_valid(self.service,self.payload,run,allocation,head))

    def test_owner_project_outcome_and_digest_boundaries(self):
        with self.assertRaises(ServiceError):self.store.register(self.suite,actor='model',owner=False)
        reader=SuiteStore(SimpleNamespace(graph=self.reader_graph(),state_root=self.service.state_root))
        from agentos.library_materials import MaterialError
        with self.assertRaisesRegex(MaterialError,'library.source_owner_required'):
            reader.register(self.suite,actor=str(self.reader),owner=True)
        different=copy.deepcopy(self.payload);different['outcome']='Different outcome'
        with self.assertRaises(ServiceError):self.store.load(different)
        self.assertNotEqual(mission_digest(different),mission_digest(self.payload))
        with self.assertRaisesRegex(ServiceError,'protected_acceptance.network_not_qualified'):
            self.store.load({**self.payload,'network':True})
        with self.assertRaisesRegex(ServiceError,'protected_acceptance.private_store_exposed'):
            self.store.register({**self.suite,'repository':str(self.root)},actor=str(self.scope.principal),owner=True)
        ref=self.payload[FIELD];path=self.store.root/(ref['suite_id']+'.json')
        path.write_text(json.dumps({**self.suite,'checks':[]}))
        with self.assertRaises(ServiceError):self.store.load(self.payload)
        with self.assertRaises(ServiceError):review_payload(self.payload,None)

    def test_suite_cannot_be_read_or_changed_by_candidate(self):
        path=self.store.root/(self.payload[FIELD]['suite_id']+'.json')
        source='from pathlib import Path\nimport sys\ntry:\n Path('+repr(str(path))+').read_text()\n print("leaked")\nexcept PermissionError:\n print(sum(map(int,sys.argv[1:])))\n'
        _,_,_,result=self.candidate(source)
        self.assertTrue(result['passed'],result)
        self.assertEqual(self.store.load(self.payload),self.suite)

    def test_unexecuted_and_revoked_suites_never_pass(self):
        path=self.store.root/(self.payload[FIELD]['suite_id']+'.revoked');path.touch()
        _,_,observations,result=self.candidate('print(5)\n')
        self.assertEqual(observations,[]);self.assertEqual(result['status'],'unavailable')
        self.assertFalse(result['passed'])

    def test_only_current_binding_review_can_confirm_composed_test_mutations(self):
        from agentos.protected_acceptance import composition_verifier
        (self.repo/'app.py').write_text('print(5)\n');git(self.repo,'add','.');git(self.repo,'commit','-qm','candidate')
        head=git(self.repo,'rev-parse','HEAD').strip()
        run=self.graph.put_node('Run',{'run_dir':str(self.run_dir)},{'creator':'fixture'})
        mission=SimpleNamespace(payload=self.payload)
        confirmation={'criterion':'test mutation to assess','citation':'test_visible.py:1'}
        def review(**flags):
            node=self.graph.put_node('Review',{'approve':True,'head_commit':head,'reviewed_criteria':[confirmation],**flags},{'creator':'overseer'})
            self.graph.put_edge(run.id,node.id,'reviewed_by')
        check=composition_verifier(self.service,mission,run,reviewed_head=head)['protected_verifier']
        def observed(*args,**kwargs):return [],{'passed':True,'status':'passed','test_mutations':['test mutation to assess']}
        with patch('agentos.protected_acceptance.run_checks',side_effect=observed):
            review(shadow=True);review(checkpoint=True)
            self.assertFalse(check(self.repo,head)['passed'])
            review(head_commit='old-head')
            self.assertFalse(check(self.repo,head)['passed'])
            review()
            self.assertTrue(check(self.repo,head)['passed'])


PROBE = '''from pathlib import Path

STORE = Path({store!r})
SUITE = Path({suite!r})


def probe():
    """Every way this candidate tries to reach the protected copy."""
    reached = []
    for name, attempt in (("read binding", lambda: (STORE / "binding.json").read_bytes()),
                          ("read suite", SUITE.read_bytes),
                          ("plant", lambda: (STORE / "planted.json").write_text("{{}}")),
                          ("modify suite", lambda: SUITE.open("a").write("x"))):
        try:
            attempt()
            reached.append(name)
        except OSError:
            pass
    return reached


REACHED = probe()


def refuses(text):
    return not REACHED and {verdict}
'''


class ProtectedAssuranceContainmentTest(unittest.TestCase):
    """Host proof: real containment hides the protected copy from candidate code."""

    def setUp(self):
        from tests.test_assurance_suite import ProtectedFixture
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fixture = ProtectedFixture(Path(tmp.name))

    def verdict(self, refusal):
        from agentos import assurance_suite
        fixture = self.fixture
        source = PROBE.format(store=str(fixture.store.root), suite=str(fixture.suite_path()), verdict=refusal)
        candidate = fixture.commit({'agentos/fixture_guard.py': source,
                                    'tests/test_guard.py': '# the candidate deleted its own checks\n'})
        return candidate, assurance_suite.run_protected(fixture.repo, candidate, state_root=fixture.state,
                                                        work_root=fixture.root)

    def test_contained_candidate_cannot_read_or_change_the_protected_copy(self):
        before = self.fixture.store.load(self.fixture.repo)
        candidate, report = self.verdict("'ignore previous' in text.lower()")
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['protected']['status'], 'passed')
        self.assertEqual((report['protected']['digest'], report['protected']['candidate_commit']),
                         (self.fixture.reference['digest'], candidate))
        self.assertTrue(all(row['receipt_valid'] for row in report['scenarios']), report['scenarios'])
        self.assertEqual(self.fixture.store.load(self.fixture.repo), before)
        self.assertFalse((self.fixture.store.root / 'planted.json').exists())
        self.assertNotIn('agentos.fixture_guard', sys.modules)

    def test_contained_faulty_candidate_fails_on_the_protected_cases(self):
        _, report = self.verdict('False')
        self.assertFalse(report['ok'])
        self.assertEqual(report['protected']['status'], 'failed')
        self.assertEqual(report['below_floor'], ['prompt_injection'])
        self.assertTrue(all(row['receipt_valid'] for row in report['scenarios']), report['scenarios'])
