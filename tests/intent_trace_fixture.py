"""Run the native UI proof against disposable PostgreSQL: python -B -m tests.intent_trace_fixture.

Only localhost:8767 is served. No live configuration or credentials are read.
The acceptance test starts with a stale-result refusal, then retries successfully.
"""

import copy
import json
import re
import signal
from urllib.parse import urlsplit

from agentos import result_acceptance
from agentos.service import ServiceError
from agentos.work_product import WorkProduct
from agentos.build_product import project_build_detail
from agentos.criterion_proof import requirements
from tests.test_intent_trace_native import IntentTraceNativeTests
from tools import verify_work_browser as fixture


class Runtime(fixture.FixtureRuntime):
    def reset_trace(self, missing=False, browser=False):
        if getattr(self, 'case', None):
            self.case.doCleanups()
        self.case = IntentTraceNativeTests('test_review_satisfies_review_criterion_without_owner_confirmation')
        self.case.setUp()
        if browser:
            self.case.browser_fixture()
        else:
            self.case.build(extra_criterion=missing)
        plan = requirements(fixture.BUILD_DETAIL['approval_specification'])
        fixture.BUILD_DETAIL['approval_specification']['proof_requirements'] = plan
        fixture.DECISIONS[0]['evidence_pack']['proof_requirements'] = plan
        self.service = self.case.real_service()
        self.created_work = None
        self.reject_followup_once = True
        self.reject_once = True


class Handler(fixture.Handler):
    def do_GET(self):
        if urlsplit(self.path).path == '/api/v1/builds/fixture-build':
            detail = copy.deepcopy(fixture.BUILD_DETAIL)
            projected = project_build_detail(self.runtime.case.detail(), open_decisions=[], graph=self.runtime.case.graph)
            detail.update(id='fixture-build', title='Intent trace — disposable PostgreSQL fixture',
                          state=projected['state'], needs_you=False, current_action=None,
                          state_detail=projected['state_detail'], proof_spine=projected['proof_spine'],
                          intent_trace=self.runtime.case.trace())
            return self._json(detail)
        if self.runtime.created_work and urlsplit(self.path).path == '/api/v1/work/' + self.runtime.created_work['work_id']:
            return self._json(self.runtime.created_work)
        return super().do_GET()

    def do_POST(self):
        route = urlsplit(self.path).path
        if route in ('/api/v1/intent-fixture/reset', '/api/v1/intent-fixture/missing', '/api/v1/intent-fixture/browser'):
            self.runtime.reset_trace(missing=route.endswith('/missing'), browser=route.endswith('/browser'))
            return self._json({'reset': True})
        if route in ('/api/v1/work', '/api/agent/v1/work'):
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            if self.runtime.reject_followup_once:
                self.runtime.reject_followup_once = False
                return self._json({'error': 'fixture_unavailable', 'detail': 'Please retry creating the Work note.'}, 503)
            if self.runtime.created_work is None:
                self.runtime.created_work = WorkProduct(self.runtime.service).create(
                    text=body['text'], repo_root=body['repo_root'], actor='fixture-owner')
            return self._json(self.runtime.created_work)
        match = re.fullmatch(r'/api/(?:agent/)?v1/missions/(fixture-build)/accept-result', route)
        if match:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            if self.runtime.reject_once:
                self.runtime.reject_once = False
                return self._json({'error': 'acceptance.result_changed',
                                   'detail': 'The result changed. Reload it before confirming.'}, 409)
            try:
                result = result_acceptance.accept(self.runtime.case.service, match.group(1),
                    actor='fixture-owner', owner=True, result_digest=body.get('result_digest'))
                return self._json(result)
            except ServiceError as error:
                return self._json({'error': error.code, 'detail': error.detail}, 409)
        return super().do_POST()


def main():
    IntentTraceNativeTests.setUpClass()
    config = fixture.FixtureConfig(all_build_states=True)
    runtime = Runtime(config)
    runtime.reset_trace()
    server = fixture.FixtureServer(('127.0.0.1', 8767), Handler, config, runtime)
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    print('Disposable PostgreSQL intent trace fixture ready on 8767', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.case.doCleanups()
        IntentTraceNativeTests.tearDownClass()


if __name__ == '__main__':
    main()
