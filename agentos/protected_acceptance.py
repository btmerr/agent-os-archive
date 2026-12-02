"""Owner-authored black-box checks kept outside candidate write authority.

The trusted parent compares expected results. Candidate Python runs only in the
existing VerificationRunner sandbox; it never imports the acceptance suite.
"""
from pathlib import Path, PurePosixPath
import hashlib
import json
import os
import re
import stat
import tempfile
from uuid import UUID, uuid4

from .ids import content_digest, utc_now
from .errors import ServiceError
from .storage.node_reads import iter_select

FIELD = 'protected_acceptance'
KIND = 'protected_acceptance.suite'


def reference(payload):
    return payload.get(FIELD)


def require_suite(service,payload):
    return SuiteStore(service).load(payload) if reference(payload) is not None else None


def validate_reference(value):
    if (not isinstance(value,dict) or set(value)!={'suite_id','digest'}
            or not isinstance(value.get('suite_id'),str)
            or not isinstance(value.get('digest'),str)):
        raise ValueError('protected_acceptance.invalid_reference')
    UUID(value['suite_id'])
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',value['digest']):
        raise ValueError('protected_acceptance.invalid_reference')


def _relative(value):
    return (isinstance(value,str) and value and not value.startswith(('/','-'))
            and '\\' not in value and '\0' not in value
            and all(p not in ('.','..','.git') for p in value.split('/')))


def validate_suite(body):
    if (not isinstance(body,dict) or set(body)!={'name','repository','outcome','checks','authoritative_tests'}
            or any(not isinstance(body[k],str) or not body[k].strip() for k in ('name','repository','outcome'))
            or len(body['name'])>160 or len(body['outcome'])>10000
            or not isinstance(body['checks'],list) or not 1<=len(body['checks'])<=100
            or not isinstance(body['authoritative_tests'],list) or len(body['authoritative_tests'])>100
            or any(not _relative(p) for p in body['authoritative_tests'])):
        raise ValueError('protected_acceptance.invalid_suite')
    seen=set()
    for check in body['checks']:
        if (not isinstance(check,dict) or set(check)!={'id','argv','expected_stdout','expected_exit'}
                or not isinstance(check['id'],str) or not re.fullmatch('[a-zA-Z0-9_-]{1,64}',check['id'])
                or check['id'] in seen or not isinstance(check['argv'],list) or len(check['argv'])<2
                or check['argv'][0]!='python3' or not _relative(check['argv'][1])
                or not check['argv'][1].endswith('.py')
                or any(not isinstance(arg,str) or '\0' in arg or len(arg)>4096 for arg in check['argv'])
                or not isinstance(check['expected_stdout'],str) or len(check['expected_stdout'])>65536
                or type(check['expected_exit']) is not int or check['expected_exit']!=0):
            raise ValueError('protected_acceptance.invalid_check')
        seen.add(check['id'])
    return body


class SuiteStore:
    def __init__(self,service):
        self.service,self.graph=service,service.graph
        scope=getattr(self.graph,'scope',None)
        key=content_digest([str(getattr(scope,'workspace','local')),str(getattr(self.graph,'project','local'))]).split(':')[-1]
        self.root=Path(service.state_root)/'protected-acceptance'/key

    def register(self,body,*,actor,owner):
        if owner is not True:raise ServiceError('protected_acceptance.owner_required')
        from .library_source_registry import owner as native_owner
        if hasattr(self.graph,'database') and actor!=native_owner(self.graph):
            raise ServiceError('protected_acceptance.owner_required')
        suite={**validate_suite(body),'repository':str(Path(body['repository']).resolve())};ident=str(uuid4());digest=content_digest(suite)
        if self.root.resolve().is_relative_to(Path(suite['repository'])):
            raise ServiceError('protected_acceptance.private_store_exposed','The suite store must be outside the candidate repository.')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        path=self.root/(ident+'.json')
        with path.open('x',encoding='utf-8') as stream:
            os.chmod(path,0o600);json.dump(suite,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        meta=dict(kind=KIND,suite_id=ident,digest=digest,name=suite['name'],repository=suite['repository'],
            outcome_digest=content_digest(suite['outcome']),check_count=len(suite['checks']),created_at=utc_now())
        with self.graph.lock,self.graph.transaction():
            if hasattr(self.graph,'database') and actor!=native_owner(self.graph):
                raise ServiceError('protected_acceptance.owner_required')
            self.graph.put_node('Evidence',meta,{'creator':actor})
        return {k:v for k,v in meta.items() if k!='kind'}

    def metadata(self):
        return [dict(n.payload) for n in iter_select(self.graph,'Evidence',payload={'kind':KIND},insertion_order=True)]

    def revoke(self,ident,*,actor,owner):
        from .library_source_registry import owner as native_owner
        if owner is not True or (hasattr(self.graph,'database') and actor!=native_owner(self.graph)):
            raise ServiceError('protected_acceptance.owner_required')
        UUID(ident)
        if not any(m['suite_id']==ident for m in self.metadata()):raise ServiceError('protected_acceptance.suite_unavailable')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        path=self.root/(ident+'.revoked')
        with self.graph.lock,self.graph.transaction():
            if hasattr(self.graph,'database'):native_owner(self.graph)
            with path.open('a') as stream:os.chmod(path,0o600);stream.flush();os.fsync(stream.fileno())
        return dict(suite_id=ident,revoked=True)

    def load(self,payload):
        ref=reference(payload)
        if ref is None:return None
        try:
            validate_reference(ref)
            meta=next((p for p in self.metadata() if p['suite_id']==ref['suite_id'] and p['digest']==ref['digest']),None)
            path=self.root/(ref['suite_id']+'.json')
            if meta is None or path.is_symlink() or path.stat().st_mode&0o777!=0o600:
                raise ValueError('suite unavailable')
            if (self.root/(ref['suite_id']+'.revoked')).exists():raise ValueError('suite revoked')
            suite=validate_suite(json.loads(path.read_text()))
            if content_digest(suite)!=ref['digest']:raise ValueError('suite changed')
            from .mission_contract import mission_contract
            repo=mission_contract(payload).repository.values
            if str(Path(repo['root']).resolve())!=suite['repository'] or payload.get('outcome')!=suite['outcome']:
                raise ValueError('suite authority does not match')
            if payload.get('network') is True:
                raise ServiceError('protected_acceptance.network_not_qualified','This protected-check adapter requires network-disabled candidate execution.')
            if self.root.resolve().is_relative_to(Path(suite['repository'])):
                raise ValueError('private acceptance cannot live inside the candidate repository')
            return suite
        except (ValueError,TypeError,KeyError,OSError) as exc:
            raise ServiceError('protected_acceptance.binding_invalid','Re-register or select the current owner-approved suite before approval or verification.') from exc


def mutation_obligations(suite,manifest):
    paths=set(suite['authoritative_tests']);result=[]
    for entry in manifest.get('entries',[]):
        path=entry.get('new_path') or entry.get('old_path')
        if entry.get('old_path') in paths or path in paths:
            digest=content_digest(entry)
            result.append('Test mutation '+digest+': inspect '+str(path)+' and confirm with a cited diff assessment that this change does not weaken assertions, narrow fixtures, or skip required cases.')
    return sorted(set(result))


def run_checks(service,payload,runner,*,cwd,manifest,manifest_digest):
    """Run every bound check; a transport error is unavailable, never a pass."""
    ref=reference(payload)
    if ref is None:return [],None
    base,head=manifest['base_commit'],manifest['head_commit']
    summary=dict(suite=dict(ref),status='unavailable',passed=False,checks=[],test_mutations=[])
    observations=[]
    try:
        store=SuiteStore(service);suite=store.load(payload)
        summary['test_mutations']=mutation_obligations(suite,manifest)
        for check in suite['checks']:
            store.load(payload)  # recheck revocation and exact bytes before each call
            observed=runner.run(argv=check['argv'],cwd=cwd,base_commit=base,head_commit=head,
                manifest_digest=manifest_digest,manifest=manifest,network=False,
                forbidden_read_roots=(store.root,)).to_dict()
            valid=contained_receipt_valid(observed,store.root,cwd=cwd,argv=check['argv'],
                base_commit=base,head_commit=head,evidence_root=runner.output_root)
            output=((observed.get('receipt') or {}).get('output') or {}).get('stdout') or {}
            expected=hashlib.sha256(check['expected_stdout'].encode()).hexdigest()
            actual=str(output.get('sha256') or output.get('digest','')).removeprefix('sha256:')
            passed=bool(valid and observed.get('exit_code')==check['expected_exit'] and actual==expected)
            observed['verification_class']='protected_acceptance';observed['protected_check_id']=check['id']
            observations.append(observed)
            summary['checks'].append(dict(id=check['id'],passed=passed,receipt_valid=valid))
        store.load(payload)
        summary.update(status='unavailable' if any(not c['receipt_valid'] for c in summary['checks']) else 'passed' if all(c['passed'] for c in summary['checks']) else 'failed',
            passed=bool(summary['checks']) and all(c['passed'] for c in summary['checks']))
    except (ServiceError,OSError,ValueError) as exc:summary['error']=getattr(exc,'code','protected_acceptance.unavailable')
    summary.update(base_commit=base,head_commit=head,manifest_digest=manifest_digest)
    return observations,summary


def proof_valid(service,payload,run,allocation,head):
    """Revalidate private expectations and real receipts at review/delivery."""
    if reference(payload) is None:return True
    try:
        store=SuiteStore(service);suite=store.load(payload)
        from .manifest import generate_manifest
        from .runner.verify import validate_verification_receipt
        manifest=generate_manifest(allocation.worktree_path,allocation.base_commit,head)
        evidence=[n for _,n in service.graph.neighbors(run.id,edge_type='produced',direction='out')
            if n.type=='Evidence' and n.payload.get(FIELD)]
        current=next((n.payload for n in sorted(evidence,key=lambda n:(n.created_at,n.id),reverse=True) if n.payload.get('head_commit')==head
            and n.payload.get('manifest_digest')==manifest.digest),None)
        if current is None:return False
        summary=current[FIELD]
        if (summary.get('suite')!=reference(payload) or summary.get('passed') is not True
                or summary.get('head_commit')!=head or summary.get('manifest_digest')!=manifest.digest
                or summary.get('test_mutations')!=mutation_obligations(suite,manifest.to_dict())):return False
        observations=[o for o in current['observations'] if o.get('verification_class')==FIELD]
        if len(observations)!=len(suite['checks']):return False
        used=set()
        for check,observed in zip(suite['checks'],observations):
            receipt=observed.get('receipt') or {}
            output=(receipt.get('output') or {}).get('stdout') or {}
            digest=str(output.get('sha256') or output.get('digest','')).removeprefix('sha256:')
            if (observed.get('protected_check_id')!=check['id'] or observed.get('argv')!=check['argv']
                    or not private_boundary(observed,store.root)
                    or output.get('path') in used or digest!=hashlib.sha256(check['expected_stdout'].encode()).hexdigest()
                    or not validate_verification_receipt(receipt,cwd=Path(allocation.worktree_path),argv=check['argv'],
                        base_commit=str(allocation.base_commit),head_commit=head,
                        evidence_root=Path(run.payload['run_dir'])/'verification',network=False,destinations=None)):return False
            used.add(output['path'])
        return True
    except (ServiceError,ValueError,OSError,KeyError,TypeError):return False


def private_boundary(observation,root):
    containment=observation.get('containment') or {}
    from .runner.verify import _receipt_digest
    fields=('schema','provider','applied','candidate_filesystem','network','network_approved','profile_digest',
        'profile_path','python_user_base','read_roots','read_literals','write_roots','git_metadata_roots',
        'worktree_root','scratch_root','git_metadata','git_metadata_unchanged','candidate_unchanged',
        'target_identity','wrapper_identity','launch_policy','lifecycle')
    material={key:containment.get(key) for key in fields}
    if containment.get('inherited') is True:material['inherited']=True
    bound=((observation.get('receipt') or {}).get('binding') or {}).get('containment') or {}
    authenticated=(bound.get('digest')==_receipt_digest(material) if 'digest' in bound else bound==material)
    root=root.resolve()
    return (authenticated and containment.get('provider')=='seatbelt' and containment.get('applied') is True
        and not containment.get('inherited')
        and bool(containment.get('read_roots'))
        and not any(root.is_relative_to(Path(p).resolve()) for p in containment['read_roots'])
        and not any(Path(p).resolve().is_relative_to(root) for p in containment.get('read_literals',[])))


def contained_receipt_valid(observed,private_root,*,cwd,argv,base_commit,head_commit,evidence_root):
    """A real receipt for exactly this command, from a boundary that hid ``private_root``."""
    from .runner.verify import validate_verification_receipt
    return bool(private_boundary(observed,private_root) and validate_verification_receipt(observed.get('receipt'),
        cwd=cwd,argv=argv,base_commit=base_commit,head_commit=head_commit,evidence_root=evidence_root,
        network=False,destinations=None))


def review_payload(payload,summary):
    if reference(payload) is None:return payload
    if not summary or summary.get('passed') is not True or summary.get('suite')!=reference(payload):
        raise ServiceError('protected_acceptance.proof_required')
    return {**payload,'success_criteria':list(payload['success_criteria'])+summary.get('test_mutations',[])}


def _protected_composition_verifier(service,mission,run,*,reviewed_head=None):
    if reference(mission.payload) is None:return {}
    def verify(cwd,head,gate_receipt=None):
        from .bundles import is_binding_review
        from .manifest import generate_manifest
        from .runner.verify import VerificationRunner
        from .mission_contract import mission_contract
        payload=dict(mission.payload);base=mission_contract(payload).repository.values['base_commit']
        manifest=generate_manifest(cwd,base,head)
        runner=VerificationRunner(output_root=Path(run.payload['run_dir'])/'protected-composition'/head)
        observations,summary=run_checks(service,payload,runner,cwd=cwd,manifest=manifest.to_dict(),manifest_digest=manifest.digest)
        reviews=[n for _,n in service.graph.neighbors(run.id,edge_type='reviewed_by',direction='out')
            if n.type=='Review' and is_binding_review(n.payload) and n.payload.get('approve') is True and n.payload.get('head_commit')==reviewed_head]
        confirmed={v.get('criterion') for n in reviews for v in n.payload.get('reviewed_criteria',[])
            if isinstance(v,dict) and v.get('citation')}
        missing=[v for v in summary['test_mutations'] if v not in confirmed]
        if missing:summary.update(passed=False,status='review_required',unconfirmed_test_mutations=missing)
        return summary
    return {'protected_verifier':verify}


def candidate_host_proofs(service,run):
    """(ref, summary) host proofs this run's own verification recorded; the
    landing verifier rebinds each before it may reuse a result."""
    graph=getattr(service,'graph',None)
    if graph is None:return []
    found=[]
    for _,node in graph.neighbors(run.id,edge_type='produced',direction='out'):
        summary=(node.payload.get(FIELD) or {}).get('host_proofs') if isinstance(node.payload.get(FIELD),dict) else None
        if (node.type=='Evidence' and (node.provenance or {}).get('creator')=='agentos' and isinstance(summary,dict)
                and node.payload.get('head_commit')==summary.get('checked_head')):
            found.append((node.id,summary))
    return found


def composition_verifier(service,mission,run,*,reviewed_head=None):
    from .host_proof import composition_verifier as host_verifier
    existing = _protected_composition_verifier(service,mission,run,reviewed_head=reviewed_head)
    verify = host_verifier(mission,run,reviewed_head=reviewed_head,
                           preceding=existing.get('protected_verifier'),
                           trusted=lambda:candidate_host_proofs(service,run))
    return {'protected_verifier':verify} if verify else {}


def composition_gate_kwargs(service, mission, run, record, bindings):
    """Keep approval bindings and required checks together for grant landing."""
    return {**bindings, **composition_verifier(service, mission, run, reviewed_head=record.head_commit)}


HELDOUT_FIELD = 'heldout_acceptance'
HELDOUT_STORE = 'heldout-acceptance'


class HeldoutBundleError(ServiceError):
    """A held-out bundle that is unsafe, missing or no longer exact."""


class HeldoutProposalError(HeldoutBundleError):
    """A proposed held-out entry the planner must correct before any Mission."""


def _heldout_path(value):
    return (isinstance(value,str) and bool(value) and not value.startswith(('/','-'))
            and '\\' not in value and '\0' not in value
            and all(p and p not in ('.','..') and p.lower()!='.git' for p in value.split('/')))


def heldout_bundle_bytes(files):
    """Canonical bytes of a bundle: unique relative paths with nonempty text bodies."""
    if not isinstance(files,list) or not files:
        raise HeldoutProposalError('heldout_acceptance.empty_bundle')
    seen=set()
    for entry in files:
        if not isinstance(entry,dict) or set(entry)!={'path','body'}:
            raise HeldoutProposalError('heldout_acceptance.invalid_file')
        if not _heldout_path(entry['path']):
            raise HeldoutProposalError('heldout_acceptance.invalid_path',entry['path'])
        if not isinstance(entry['body'],str) or not entry['body'].strip():
            raise HeldoutProposalError('heldout_acceptance.empty_body',entry['path'])
        if entry['path'] in seen:
            raise HeldoutProposalError('heldout_acceptance.duplicate_path',entry['path'])
        seen.add(entry['path'])
    try:
        return json.dumps([{'path':f['path'],'body':f['body']} for f in files],
                          sort_keys=True,separators=(',',':'),ensure_ascii=False).encode('utf-8')
    except UnicodeEncodeError as exc:
        raise HeldoutProposalError('heldout_acceptance.invalid_file') from exc


class HeldoutBundleStore:
    """Write-once private bundles under the state root, named by sha256 digest."""

    def __init__(self,state_root,*,repository=None):
        self.root=Path(state_root)/HELDOUT_STORE
        if repository is not None and self.root.resolve().is_relative_to(Path(repository).resolve()):
            raise HeldoutBundleError('heldout_acceptance.store_exposed','The held-out store must be outside the repository.')

    def _checked_root(self):
        if self.root.is_symlink() or (self.root.exists() and not self.root.is_dir()):
            raise HeldoutBundleError('heldout_acceptance.store_unsafe',str(self.root))
        return self.root

    def retain(self,files):
        """Store ``files`` once and return ``sha256:<hex>`` of the bundle bytes."""
        data=heldout_bundle_bytes(files);name=hashlib.sha256(data).hexdigest()
        path=self.root/(name+'.json')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700);self._checked_root()
        if not os.path.lexists(path):
            fd,temporary=tempfile.mkstemp(dir=self.root,prefix='.'+name,suffix='.tmp')
            try:
                with os.fdopen(fd,'wb') as stream:
                    os.fchmod(stream.fileno(),0o600);stream.write(data);stream.flush();os.fsync(stream.fileno())
                try:os.link(temporary,path)
                except FileExistsError:pass
            finally:os.unlink(temporary)
        self._read(name)
        return 'sha256:'+name

    def load(self,declaration):
        """The exact files a declaration's bundle_digest names, re-verified."""
        digest=declaration.get('bundle_digest') if isinstance(declaration,dict) else None
        if not isinstance(digest,str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',digest):
            raise HeldoutBundleError('heldout_acceptance.invalid_reference')
        return self._read(digest.removeprefix('sha256:'))

    def _read(self,name):
        path=self._checked_root()/(name+'.json')
        try:observed=os.lstat(path)
        except FileNotFoundError:raise HeldoutBundleError('heldout_acceptance.bundle_missing',name) from None
        if stat.S_ISLNK(observed.st_mode):raise HeldoutBundleError('heldout_acceptance.bundle_symlink',name)
        if not stat.S_ISREG(observed.st_mode):raise HeldoutBundleError('heldout_acceptance.bundle_unsafe',name)
        if observed.st_mode&0o777!=0o600:raise HeldoutBundleError('heldout_acceptance.bundle_mode',name)
        try:fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
        except FileNotFoundError:raise HeldoutBundleError('heldout_acceptance.bundle_missing',name) from None
        except OSError as exc:raise HeldoutBundleError('heldout_acceptance.bundle_symlink',name) from exc
        with os.fdopen(fd,'rb') as stream:
            opened=os.fstat(stream.fileno())
            if (opened.st_dev,opened.st_ino)!=(observed.st_dev,observed.st_ino) or opened.st_mode&0o777!=0o600:
                raise HeldoutBundleError('heldout_acceptance.bundle_modified',name)
            data=stream.read()
        if hashlib.sha256(data).hexdigest()!=name:raise HeldoutBundleError('heldout_acceptance.bundle_modified',name)
        try:
            files=json.loads(data.decode('utf-8'))
            if heldout_bundle_bytes(files)!=data:raise ValueError(name)
        except (ValueError,HeldoutProposalError) as exc:
            raise HeldoutBundleError('heldout_acceptance.bundle_modified',name) from exc
        return files


def retain_heldout_acceptance(entries,*,state_root,repository):
    """Store each proposed bundle and return the Mission's declarations.

    A proposed entry is ``{id, files, commands}``. An entry already in
    declaration form (``{id, bundle_digest, commands}``, as a recorded
    Mission carries it) must name a bundle this store holds. Every entry is
    checked before any bundle is written, so a refused list stores nothing.
    """
    from .mission import heldout_acceptance_problems
    if not isinstance(entries,list):raise HeldoutProposalError('heldout_acceptance.invalid_entry')
    store=HeldoutBundleStore(state_root,repository=repository)
    declarations,bundles,ids=[],[],set()
    for entry in entries:
        if not isinstance(entry,dict) or set(entry)-{'failure_policy'} not in ({'id','files','commands'},{'id','bundle_digest','commands'}):
            raise HeldoutProposalError('heldout_acceptance.invalid_entry')
        if not isinstance(entry['id'],str):raise HeldoutProposalError('heldout_acceptance.invalid_entry')
        if entry['id'] in ids:raise HeldoutProposalError('heldout_acceptance.duplicate_id',entry['id'])
        ids.add(entry['id'])
        if entry['commands']==[]:raise HeldoutProposalError('heldout_acceptance.empty_commands',entry['id'])
        files=entry.get('files')
        digest=('sha256:'+hashlib.sha256(heldout_bundle_bytes(files)).hexdigest()
                if 'files' in entry else entry['bundle_digest'])
        bundles.append(files)
        declarations.append({key:entry[key] for key in ('id','commands','failure_policy') if key in entry}
                            | {'bundle_digest':digest})
    if heldout_acceptance_problems(declarations):
        raise HeldoutProposalError('heldout_acceptance.invalid_entry',heldout_acceptance_problems(declarations))
    for declaration,files in zip(declarations,bundles):
        if files is None:store.load(declaration)
        elif store.retain(files)!=declaration['bundle_digest']:
            raise HeldoutBundleError('heldout_acceptance.bundle_modified',declaration['id'])
    return [{'id':d['id'],'bundle_digest':d['bundle_digest'],'commands':[list(argv) for argv in d['commands']],
             **({'failure_policy':d['failure_policy']} if 'failure_policy' in d else {})} for d in declarations]
