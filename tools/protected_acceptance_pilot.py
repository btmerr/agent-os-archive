"""Real contained bug-repair and local release pilot; no production connections."""
import argparse
import json
from pathlib import Path
import subprocess
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.request import urlopen

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from tests.test_protected_acceptance import ProtectedAcceptanceTest
from tests.support import git
from agentos.runner.deliver import GitHubDraftRemote,PullRequestRecord
from agentos.protected_acceptance import composition_verifier


def run(output):
    output=output.resolve()
    output.mkdir(parents=True,exist_ok=True)
    case=ProtectedAcceptanceTest('test_real_checks_reject_wrong_and_overfit_repairs_then_accept_correct')
    case.setUpClass()
    try:
        case.setUp()
        strong='import subprocess,sys\nassert subprocess.check_output([sys.executable,"app.py","2","3"],text=True)=="5\\n"\n'
        (case.repo/'test_visible.py').write_text(strong)
        git(case.repo,'add','.');git(case.repo,'commit','-qm','strong visible check for the known bug')
        case.base=git(case.repo,'rev-parse','HEAD').strip();case.payload['repository']['base_commit']=case.base
        origin=case.root/'origin.git';git(case.root,'init','--bare',str(origin))
        git(case.repo,'branch','-M','main');git(case.repo,'remote','add','origin',str(origin));git(case.repo,'push','-u','origin','main')
        git(case.repo,'checkout','-b','repair')
        phases=[]
        for label,source in [('weakened-visible-test','print(0)\n'),('memorized-visible-example','print(5)\n'),
                ('correct-repair','import sys\nprint(sum(map(int,sys.argv[1:])))\n')]:
            if label=='correct-repair':(case.repo/'test_visible.py').write_text(strong)
            head,manifest,observations,summary=case.candidate(source,mutate=label=='weakened-visible-test')
            visible=subprocess.run([sys.executable,'-B','test_visible.py'],cwd=case.repo,capture_output=True).returncode
            expected=label=='correct-repair'
            expected_status='passed' if expected else 'failed'
            if summary['status']!=expected_status or visible!=0:raise AssertionError((label,summary,visible))
            phase=dict(name=label,head=head,source=source,visible_test=(case.repo/'test_visible.py').read_text(),
                ordinary_tests_passed=visible==0,protected=summary,observations=observations)
            phases.append(phase);(output/(label+'.json')).write_text(json.dumps(phase,indent=2)+'\n')
            print(label,summary['status'],flush=True)
        git(case.repo,'push','-u','origin','repair')
        class LocalRemote(GitHubDraftRemote):
            def resolve_merge_inputs(self,record):
                return {'base':git(case.repo,'rev-parse','origin/main').strip(),'candidate':record.head_commit}
        remote=LocalRemote(case.repo)
        record=PullRequestRecord(1,'https://fixture.invalid/pull/1','fixture/repair','main','repair',head,True)
        run_node=case.graph.put_node('Run',{'run_dir':str(case.run_dir)},{'creator':'pilot'})
        mission=case.graph.put_node('Mission',case.payload,{'creator':'pilot'})
        inputs=remote.resolve_merge_inputs(record)
        gate=remote.prospective_merge_gate(record,**inputs,verification_commands=[['python3','test_visible.py']],
            **composition_verifier(case.service,mission,run_node))
        if gate['disposition']!='green':raise AssertionError(gate)
        # This remote is a newly created disposable bare repository. The normal
        # exact-input delivery method may write only that fixture's main ref.
        released=remote.push_gated_main(record,gate['prospective'],expected_base=inputs['base'])
        live_head=git(case.repo,'ls-remote','origin','refs/heads/main').split()[0]
        if released['sha']!=live_head:raise AssertionError(released)
        published=case.root/'published';git(case.root,'clone','-q',str(origin),str(published));git(published,'checkout','-q',live_head)
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                values=['11','-4']
                data=subprocess.check_output([sys.executable,'-B',str(published/'app.py'),*values],cwd=published)
                body=json.dumps({'revision':live_head,'sum':int(data)}).encode()
                self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);worker=threading.Thread(target=server.serve_forever);worker.start()
        try:
            with urlopen('http://127.0.0.1:'+str(server.server_port)+'/sum') as response:observed=json.load(response)
            if observed!={'revision':live_head,'sum':7}:raise AssertionError(observed)
        finally:server.shutdown();server.server_close();worker.join()
        report=dict(production_connected=False,provider_calls=0,phases=phases,composition=gate,release=released,
            live_http_observation=observed,claim='Real local Git/contained verification/release/HTTP pilot; not a model performance or public hosting trial.')
        (output/'pilot.json').write_text(json.dumps(report,indent=2)+'\n')
        git(case.repo,'bundle','create',str(output/'repository.bundle'),'--all')
        evidence=output/'execution-evidence';evidence.mkdir(exist_ok=True)
        for directory in [case.run_dir/'verification',case.run_dir/'protected-composition'/gate['prospective']]:
            target=evidence/directory.name;target.mkdir(exist_ok=True)
            for path in directory.glob('verify-*'):
                if path.is_file():shutil.copy2(path,target/path.name)
        print(json.dumps({'passed':True,'revision':live_head,'live_sum':observed['sum']}),flush=True)
    finally:
        case.doCleanups();case.tearDownClass()


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True)
    run(parser.parse_args().output)
