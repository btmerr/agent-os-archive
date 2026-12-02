"""Service-owned callback composition for the independent candidate pipeline."""
from functools import partial
from .candidate_pipeline import CandidatePipeline
from .protected_acceptance import run_checks
from .runner.deliver import measure_structure_growth_budget
from .storage.pipeline_choice_service import VerificationOperation


def for_service(service,service_class,mission_id,run,allocation,manager,payload,*,amendment,verify_trigger,verify_actor):
    return CandidatePipeline(graph=service.graph,run=run,allocation=allocation,manager=manager,
        payload=payload,amendment=amendment,verify_trigger=verify_trigger,verify_actor=verify_actor,
        event=service._event,lane=service_class._recorded_lane(service,mission_id,payload=payload),
        checkpoint_threshold_stats=lambda stats:service_class._checkpoint_threshold_stats(payload,allocation.worktree_path,stats),
        evidence_payload=lambda **fields:service_class._evidence_payload(service,run,allocation,**fields),
        evidence_meta={'creator':'agentos','mission':mission_id},
        record_inspection_failure=getattr(service,'_record_inspection_failure',None) or service_class._record_inspection_failure.__get__(service),
        persist_verification_receipts=getattr(service,'_persist_verification_receipts',None),
        no_changes_sentinel=lambda:service._no_changes_sentinel(run),
        protected_verifier=partial(run_checks,service,payload),
        structure_budget_measurer=measure_structure_growth_budget,
        verification_operation_factory=partial(VerificationOperation,service,run.id))
