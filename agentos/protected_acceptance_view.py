"""Shared proof projection: protected results never inherit ordinary green."""
from .errors import ServiceError
from .protected_acceptance import FIELD,SuiteStore,reference


def project(service,detail):
    payload=detail.get('mission') or {}
    ref=reference(payload)
    if ref is None:return None
    graph=service.graph;run=graph.get(detail.get('run_id')) if detail.get('run_id') else None
    evidence=[] if run is None else [n for _,n in graph.neighbors(run.id,edge_type='produced',direction='out')
        if n.type=='Evidence' and n.payload.get(FIELD)]
    latest=max(evidence,key=lambda n:(n.created_at,n.id),default=None)
    summary=dict(latest.payload[FIELD]) if latest else None
    binding='current'
    try:SuiteStore(service).load(dict(payload))
    except ServiceError:binding='unavailable'
    return dict(required=True,binding=binding,suite=dict(ref),observation=summary,
        observed_head=latest.payload.get('head_commit') if latest else None)


def proof_row(view):
    observed=view.get('observation') or {}
    passed=observed.get('passed') is True and view['binding']=='current'
    status='confirmed' if passed else 'failed' if observed or view['binding']!='current' else 'not_recorded'
    summary=('Owner-controlled checks passed for the recorded candidate.' if passed else
        'Protected checks have not run; ordinary tests do not satisfy them.' if not observed else
        'Protected checks failed or are unavailable. Delivery remains blocked.')
    return dict(key='protected_acceptance',title='Protected acceptance',status=status,summary=summary)
