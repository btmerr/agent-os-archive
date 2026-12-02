"""Disposable native Library UI fixture. Provider output is explicitly scripted."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import sys
import threading

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


@contextmanager
def fixture(port=0):
    from psycopg.conninfo import make_conninfo
    from agentos.server import make_handler
    from agentos.service import MissionService
    from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
    from agentos.storage.blobs import BlobStore
    from agentos.storage.database import Database, Scope
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.replay import RequestReplay
    from agentos.storage.service import PostgresServicePersistence
    from agentos.storage.service_jobs import ServiceJobs
    from agentos.oracle.transport import ClaudeOracleTransport, OracleTurn, OracleError
    from tests.native_case import postgres_binaries
    from tools.postgres_rehearsal import native_fixture
    from tools.postgres_service_jobs_proof import seed
    with TemporaryDirectory(prefix='library-agent-fixture-') as directory,native_fixture(postgres_binaries()) as (dsn,admin):
        root=Path(directory);state=root/'state';state.mkdir();repository=seed(root)
        from tests.support import git
        (repository/'scheduled.py').write_text('def pause_scheduled_work():\n    return "paused"\n')
        git(repository,'add','scheduled.py');git(repository,'-c','user.name=fixture','-c','user.email=fixture@example.invalid','commit','-qm','Scheduling fixture')
        sources=root/'sources';sources.mkdir()
        (sources/'plan.md').write_text('# Scheduled Work (fixture)\n\nLet an owner pause future scheduled runs and resume them later.\n')
        catalog=IdentityAdmin(admin);workspace=catalog.workspace('Library fixture');person=catalog.person(workspace,'Fixture owner')
        owner=catalog.principal(workspace,person,provider='legacy-agent-api',subject='fixture-owner')
        reader=catalog.principal(workspace,person,provider='legacy-agent-api',subject='fixture-reader')
        writer=catalog.principal(workspace,person,provider='legacy-agent-api',subject='fixture-writer')
        project=catalog.project(workspace,'Library fixture');host=catalog.host(workspace,'Local fixture')
        catalog.membership(workspace,project,owner,'owner');catalog.membership(workspace,project,reader,'reader')
        catalog.membership(workspace,project,writer,'writer')
        # An owner of another project only; never a member of the fixture project.
        outsider=catalog.principal(workspace,person,provider='legacy-agent-api',subject='fixture-outsider')
        catalog.membership(workspace,catalog.project(workspace,'Other project'),outsider,'owner')
        catalog.bind_checkout(workspace,host,str(repository),project)
        issuer=CredentialAdmin(admin,workspace)
        for name in ('fixture-owner','fixture-reader','fixture-writer','fixture-outsider'):issuer.enroll(name,name+'-private-token')
        issuer.set_owner('fixture-owner',True)
        database=Database(make_conninfo(dsn,user='aos_runtime'));scope=Scope(workspace,owner)
        graph=ProjectGraph(database,scope,project);graph.runtime_config={'browser_login':'fixture@example.invalid'}
        blobs=BlobStore(root/'blobs')
        config=state/'library-sources.json'
        config.write_text(json.dumps({'version':1,'projects':{f'{workspace}/{project}':[dict(id='fixture',name='Disposable fixture',root=str(sources),mode='folder')]}}));config.chmod(0o600)
        transport=ClaudeOracleTransport(executable=Path('/scripted-fixture-only'))
        service=MissionService(graph,state_root=state,oracle_transports={'claude':transport},engines={},
            persistence=PostgresServicePersistence(graph,host=host,blobs=blobs,notification_channels=[]))
        jobs=ServiceJobs(service)
        resolver=PostgresPrincipalStore(database,workspace)
        replay=RequestReplay(database,lambda subject:database.resolve_verified_identity(workspace,provider='legacy-agent-api',subject=subject))
        def scripted(self,**kwargs):
            if not self.input_only:raise AssertionError('Fixture must be input-only')
            while (root/'hold-provider').exists():
                if self.cancelled:
                    try:self.cancelled()
                    except Exception:raise OracleError('oracle.cancelled') from None
                threading.Event().wait(.1)
            p=dict(disposition='worth_pursuing',reason='Add pause and resume controls. The checked evidence does not establish whether they exist.',
                claims=[dict(text='The source asks for pausing and resuming scheduled runs.',evidence_ids=['source'])],
                remaining_work='Inspect scheduling support, then define any missing controls.',
                uncertainties=['Scripted fixture; no real implementation judgment.'],related_ids=[])
            bundle=json.loads(kwargs['prompt'].split('\nEVIDENCE:\n',1)[1])
            code=next((e for e in bundle['evidence'] if e['kind']=='implementation'),None)
            if code:p['claims'].append(dict(text='The fixture includes implementation code to inspect.',evidence_ids=[code['id']]))
            return OracleTurn('claude',None,json.dumps(p),None,'')
        with patch.object(ClaudeOracleTransport,'run_turn',scripted),patch.dict(os.environ,{'AGENTOS_STATE_ROOT':str(state)}):
            base=make_handler(service,jobs,ts_identity='fixture@example.invalid',principal_store=resolver,request_replay=replay)
            class Handler(base):
                def do_GET(self):
                    if not self.headers.get('Authorization'):self.headers['Tailscale-User-Login']='fixture@example.invalid'
                    super().do_GET()
                def do_POST(self):
                    if not self.headers.get('Authorization'):self.headers['Tailscale-User-Login']='fixture@example.invalid'
                    while self.path.endswith('/imports/chunk') and (root/'hold-import').exists():
                        threading.Event().wait(.1)
                    try:super().do_POST()
                    except (BrokenPipeError,ConnectionResetError):pass  # Intentional browser-interruption fixture.
                def log_message(self,*args):pass
            server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:yield dict(root=root,server=server,graph=graph,jobs=jobs,service=service,project=project)
            finally:
                (root/'hold-import').unlink(missing_ok=True)
                server.shutdown();server.server_close();thread.join();jobs.close()
                if hasattr(base,'close_contexts'):base.close_contexts()
                database.close()


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=8778)
    args=parser.parse_args()
    with fixture(args.port) as active:
        print(json.dumps({'url':f'http://127.0.0.1:{args.port}/work#/library','root':str(active['root'])}),flush=True)
        threading.Event().wait()
