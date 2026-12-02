"""Scoped acceptance, cancellation and retrieval for Library review jobs."""
from uuid import UUID
from datetime import datetime, timezone

from .ids import content_digest
from .library_materials import MaterialError
from .library_reviews import ReviewStore, sections
from .library_review_evidence import capture
from .library_promotion_context import repositories
from .storage.database import require_project
from .storage.node_reads import select

KIND = 'library.agent_review_request'


def require_reviewer(graph):
    if not hasattr(graph, 'database'):
        raise MaterialError('library.native_review_required',503)
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        row=conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
            (graph.scope.workspace,graph.project,graph.scope.principal)).fetchone()
        if row is None or row['role'] not in ('owner','writer'):
            raise MaterialError('library.agent_review_forbidden',403)


class ReviewJobs:
    def __init__(self, service, jobs, canonical):
        self.service,self.graph,self.jobs,self.canonical=service,service.graph,jobs,canonical

    def view(self, document, scope, job_id=None):
        graph=self.graph
        if not hasattr(graph,'database'):
            return dict(job=None, repositories=[], available=False)
        rows=select(graph,'Evidence',payload={'kind':KIND,'material_id':document['id'],
            'source_key':document['source_key'],'scope_id':scope,**({'job_id':job_id} if job_id else {})},insertion_order=True,limit=1)
        marker=next((r for r in rows if not job_id or r.payload['job_id']==job_id),None)
        if job_id and marker is None:
            raise MaterialError('library.review_job_unavailable',404)
        job=self.jobs.get(marker.payload['job_id']) if marker else None
        if job:
            bundle=job['request']['bundle']
            raw=self.jobs.store.get(graph.scope,graph.project,job['job_id'])
            expired=raw['status']=='running' and raw['lease_until']<=datetime.now(timezone.utc)
            job={k:job[k] for k in ('job_id','status','accepted_at','started_at','finished_at','version','result')}
            if expired: job['status']='interrupted'
            job.update(bundle=bundle,source_changed=bundle['source_digest']!=document['digest'],request_id=marker.payload.get('request_id'))
            if job.get('result'):
                from .library_evidence_freshness import evidence_status
                job['evidence_freshness']=evidence_status(graph,bundle,job['result'],service=self.service,canonical=self.canonical)
        from .oracle.transport import ClaudeOracleTransport
        return dict(job=job,repositories=repositories(self.service,graph,self.canonical),
            available=isinstance(self.service.transports.get('claude'),ClaudeOracleTransport),
            project=str(graph.project),scopes=[{'id':s['id'],'title':s['title']} for s in sections(document)])

    def start(self,document,body):
        require_reviewer(self.graph)
        if document.get('reviewable') is False:
            raise MaterialError('library.source_not_reviewable',409)
        allowed={'request_id','source_key','source_digest','scope_id','checkout'}
        if set(body)!=allowed or any(not isinstance(v,str) for v in body.values()):
            raise MaterialError('library.agent_review_fields_invalid')
        try: UUID(body['request_id'])
        except ValueError as exc: raise MaterialError('library.request_id_invalid') from exc
        graph=self.graph
        actor=str(graph.scope.principal)
        job_id=content_digest([str(graph.project),actor,body['request_id']])[:48]
        digest=content_digest(body)
        with graph.lock,graph.transaction() as tx:
            prior=select(graph,'Evidence',payload={'kind':KIND,'job_id':job_id},limit=1)
            if prior:
                if prior[0].payload['request_digest']!=digest:
                    raise MaterialError('library.request_conflict',409)
            else:
                if body['source_key']!=document['source_key'] or body['source_digest']!=document['digest']:
                    raise MaterialError('library.source_changed',409)
                choices=repositories(self.service,graph,self.canonical)
                checkout=next((r for r in choices if r['id']==body['checkout']),None)
                if checkout is None: raise MaterialError('library.repository_unavailable',409)
                from .oracle.transport import ClaudeOracleTransport
                if not isinstance(self.service.transports.get('claude'),ClaudeOracleTransport):
                    raise MaterialError('library.review_provider_unavailable',503)
                active=tx.conn.execute("SELECT id FROM job_current WHERE workspace_id=%s AND project_id=%s "
                    "AND kind='library_review' AND (status='queued' OR (status='running' AND lease_until>clock_timestamp())) LIMIT 1",
                    (graph.scope.workspace,graph.project)).fetchone()
                if active: raise MaterialError('library.review_already_running',409)
                bundle=capture(document,body['scope_id'],checkout['root'],graph)
                base=ReviewStore(graph).latest(document['id'],body['scope_id'],document['source_key'])
                request=dict(bundle=bundle,review_base=base.id if base else None,actor=actor)
                self.jobs.store.accept_locked(tx.conn,tx.scope,tx.project,job_id=job_id,
                    kind='library_review',request=request,meta={'actor':actor,'engine':'claude'})
                graph.put_node('Evidence',dict(kind=KIND,job_id=job_id,request_digest=digest,request_id=body['request_id'],
                    material_id=document['id'],source_key=document['source_key'],scope_id=body['scope_id']),{'creator':actor})
        self.jobs.launch(job_id)
        return self.view(document,body['scope_id'],job_id)

    def cancel(self,document,scope,job_id):
        require_reviewer(self.graph)
        self.view(document,scope,job_id)
        graph=self.graph
        with graph.transaction() as tx:
            job=tx.conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
                (graph.scope.workspace,graph.project,job_id)).fetchone()
            if job['status']=='queued':
                claim=self.jobs.store.claim_locked(tx.conn,tx.scope,tx.project,job_id=job_id,expected_version=job['version'])
                token=claim['token']
            else: token=job['claim_token']
            expired=job['status']=='running' and job['lease_until']<=datetime.now(timezone.utc)
            if job['status'] in ('queued','running') and not expired:
                self.jobs.store.finish(graph.scope,graph.project,job_id,token,error_code='library.review_cancelled')
        return self.view(document,scope,job_id)


def _draft_proposal(result, include):
    if not include: return result, {}
    from .library_agent_review import validate
    draft=validate(result['proposal'],result['bundle']).get('draft')
    if draft is None: raise MaterialError('library.review_proposal_invalid',409)
    proposal={**result['proposal'],'claims':result['proposal']['claims']+draft['sources']}
    return {**result,'proposal':proposal},dict(proposed_fields=draft['fields'],sources=draft['sources'],unknowns=draft['unknowns'])


def proposal_for_save(graph,document,body,blobs,*,service=None,canonical=None,include_draft=False):
    if 'proposal_reconciled' in body and type(body['proposal_reconciled']) is not bool:
        raise MaterialError('library.review_proposal_invalid')
    job_id=body.get('proposal_job_id')
    if 'proposal_job_id' not in body: return None
    if not isinstance(job_id,str) or not hasattr(graph,'database'):
        raise MaterialError('library.review_proposal_invalid',409)
    with graph.database.read_snapshot(graph.scope) as conn:
        row=conn.execute("SELECT request_ref,result_ref,status FROM job_current WHERE workspace_id=%s AND project_id=%s "
            "AND id=%s AND kind='library_review'",(graph.scope.workspace,graph.project,job_id)).fetchone()
    if not row or row['status']!='done' or blobs is None: raise MaterialError('library.review_proposal_invalid',409)
    result=blobs.read_json(row['result_ref'])
    result,draft=_draft_proposal(result,include_draft)
    bundle=result['bundle']
    if any(bundle[key]!=body[key] for key in ('source_key','scope_id')) or bundle['material_id']!=document['id']:
        raise MaterialError('library.review_proposal_changed',409)
    changed=bundle['source_digest']!=body['source_digest']
    if changed and body.get('proposal_reconciled') is not True:
        raise MaterialError('library.review_proposal_changed',409)
    from .library_evidence_freshness import binding, evidence_status, require_current
    require_current(evidence_status(graph,bundle,result,service=service,canonical=canonical))
    return dict(job_id=job_id,author='agent',engine=result['engine'],source_digest=bundle['source_digest'],reconciled=changed,
                evidence_binding=binding(bundle,result),**draft)
