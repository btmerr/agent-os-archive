"""Reviewer calibration harness — bound golden cases, replay, and report.

A Case is a frozen pre-verdict review input together with a hidden
adjudicated verdict.  The corpus is a versioned file, never a new graph
node type.

Real cases exist only when an adjudication record binds the exact immutable
artifacts it judged: Mission, Run and Review digests, candidate head,
ordered candidate evidence and ordered cited review evidence.  Every binding
is checked against what the graph holds; any mismatch excludes the record.
Byte-identical duplicate adjudications collapse; distinct records for one
identity poison that identity.

Replay consumes only the documented frozen input shape and reviewer
configuration shape, with recursive contamination checks and defensive
copies.  Production corpus loading is strict and fail-closed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from .ids import content_digest, utc_now

# ---------------------------------------------------------------------------
# Schema constants
# ---------------------------------------------------------------------------

CATEGORIES = frozenset({
    "true_behavioral_defect",
    "enforcement_failure",
    "proof_formality",
    "architecture_concern",
    "harmless_alternative",
    "ambiguous_requirement",
    "blocker_less_disapproval",
    "escaped_defect",
})

SEVERITIES = frozenset({"low", "medium", "high", "critical"})

_SEVERITY_WEIGHTS: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
    "light": 1,
    "behavioral": 2,
    "enforcement": 3,
}

ADJUDICATION_SOURCES = frozenset({
    "mechanical",
    "human_owner",
    "independent_adjudicator",
    "synthetic_fixture",
})

REAL_ADJUDICATION_SOURCES = frozenset({"human_owner", "independent_adjudicator"})

SPLITS = frozenset({"train", "held_out", "held-out"})
CANONICAL_SPLITS = ("train", "held_out")
CALIBRATION_VERSION = "1"
ADJUDICATION_KIND = "reviewer_calibration_adjudication"
PRODUCTION_CORPUS_PATH = Path(__file__).with_name("reviewer_calibration_cases.json")
EVIDENCE_REFERENCE_FIELDS = ("evidence_id", "evidence_digest")
FROZEN_INPUT_FIELDS = (
    "mission_id",
    "run_id",
    "review_id",
    "mission_goal",
    "mission_class",
    "risk_tier",
    "engine",
    "reviewer_engine",
    "candidate_head",
    "candidate_evidence",
)
_FROZEN_INPUT_ID_FIELDS = (
    "mission_id", "run_id", "review_id", "mission_class", "risk_tier",
    "engine", "reviewer_engine", "candidate_head",
)
REVIEWER_CONFIG_FIELDS = ("reviewer_engine", "prompt_version", "mode")
REVIEWER_MODES = frozenset({"default", "always_approve", "always_block"})
FORBIDDEN_REPLAY_KEYS = frozenset({
    "hidden", "hidden_verdict", "verdict", "verdicts", "outcome", "outcomes",
    "approve", "approved", "approval", "block", "blocked", "blocking",
    "blockers", "drift_reasons", "decision", "disposition", "resolution",
    "result", "review_verdict", "source_verdict", "binding_verdict",
    "label", "labels", "golden", "golden_label", "gold", "gold_label",
    "ground_truth", "truth", "expected", "expected_verdict", "answer",
    "answer_key", "target", "prediction", "predictions",
    "adjudication", "adjudications", "adjudicated", "adjudicated_verdict",
    "adjudication_source", "adjudicator", "adjudicator_notes",
    "decisive_evidence", "decisive", "rationale", "notes", "findings",
    "review_payload", "source_review",
})
ADJUDICATION_REQUIRED_FIELDS = (
    "kind", "calibration_version",
    "mission_id", "mission_digest",
    "run_id", "run_digest",
    "review_id", "review_digest",
    "candidate_head", "candidate_evidence", "cited_review_evidence",
    "category", "severity", "hidden_verdict",
    "adjudication_source", "adjudicator",
)
ADJUDICATION_OPTIONAL_FIELDS = ("split", "rationale")
PRODUCTION_CASE_REQUIRED_FIELDS = (
    "id", "mission_id", "run_id", "review_id",
    "category", "severity", "split", "risk_tier", "mission_class",
    "hidden_verdict", "adjudication_source", "adjudicator",
    "needs_adjudication", "real_evidence", "evidence_binding",
    "pre_verdict_inputs", "inputs", "version",
)
PRODUCTION_CASE_OPTIONAL_FIELDS = ("rationale",)
EVIDENCE_BINDING_FIELDS = (
    "mission_digest", "run_digest", "review_digest",
    "candidate_head", "candidate_evidence", "cited_review_evidence",
)
PRODUCTION_CORPUS_REQUIRED_KEYS = ("version", "calibration_version", "cases")
PRODUCTION_CORPUS_OPTIONAL_KEYS = ("_comment", "generated_at")
_SYNTHETIC_MARKERS = ("synthetic", "fixture")

class CalibrationError(ValueError):
    pass

class ContaminationError(CalibrationError):
    pass

class CorpusError(CalibrationError):
    pass

class BindingError(CalibrationError):
    def __init__(self, reason: str, detail: object = None) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(reason if detail is None else f"{reason}: {detail}")

# ---------------------------------------------------------------------------
# Internal helpers — no graph I/O here
# ---------------------------------------------------------------------------

def _rate(numerator: int, denominator: int) -> float | None:
    if not denominator:
        return None
    return round(numerator / denominator, 3)

def _normalize_verdict(value: object) -> str | None:
    if isinstance(value, bool):
        return "approve" if value else "block"
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"block", "blocked", "blocking"}:
            return "block"
        if low in {"approve", "approved", "true", "1"}:
            return "approve"
    return None

def _verdict_is_block(value: object) -> bool | None:
    norm = _normalize_verdict(value)
    if norm is None:
        return None
    return norm == "block"

def _severity_weight(severity: object) -> int:
    if isinstance(severity, str) and severity in _SEVERITY_WEIGHTS:
        return _SEVERITY_WEIGHTS[severity]
    return 1

def _plain(value: object, *, path: str = "value") -> object:
    if isinstance(value, Mapping):
        copied: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CalibrationError(f"{path} has non-string key {key!r}")
            copied[key] = _plain(item, path=f"{path}.{key}")
        return copied
    if isinstance(value, (list, tuple)):
        return [_plain(item, path=f"{path}[{index}]") for index, item in enumerate(value)]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise CalibrationError(f"{path} has unsupported type {type(value).__name__}")

def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value

def _normalized_key(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())

_FORBIDDEN_NORMALIZED = frozenset(_normalized_key(k) for k in FORBIDDEN_REPLAY_KEYS)

def reject_forbidden_material(value: object, *, where: str) -> None:
    stack: list[tuple[str, object]] = [(where, value)]
    while stack:
        path, item = stack.pop()
        if isinstance(item, Mapping):
            for key, sub in item.items():
                label = f"{path}.{key}"
                if _normalized_key(str(key)) in _FORBIDDEN_NORMALIZED:
                    raise ContaminationError(f"{label} would carry adjudicated material into a replay")
                stack.append((label, sub))
        elif isinstance(item, (list, tuple)):
            for index, sub in enumerate(item):
                stack.append((f"{path}[{index}]", sub))

def case_digest(case_without_version: Mapping[str, object]) -> str:
    payload = {k: v for k, v in case_without_version.items() if k != "version"}
    return content_digest(payload)

def corpus_digest(cases: Sequence[Mapping[str, object]]) -> str:
    ordered = sorted(cases, key=lambda c: str(c.get("id") or ""))
    return content_digest(ordered)

def validate_case(case: Mapping[str, object]) -> None:
    required = {"id", "category", "severity", "split"}
    missing = required - set(case.keys())
    if missing:
        raise CalibrationError(f"case {case.get('id')!r} missing {sorted(missing)}")
    cat = case.get("category")
    if cat not in CATEGORIES:
        raise CalibrationError(f"case {case.get('id')!r} unknown category {cat!r}")
    sev = case.get("severity")
    if sev not in SEVERITIES and sev not in {"light", "behavioral", "enforcement"}:
        raise CalibrationError(f"case {case.get('id')!r} unknown severity {sev!r}")
    split = case.get("split")
    if split not in SPLITS:
        raise CalibrationError(f"case {case.get('id')!r} unknown split {split!r}")
    needs = case.get("needs_adjudication")
    hidden = case.get("hidden_verdict")
    if needs is True and hidden is not None:
        raise CalibrationError(f"case {case.get('id')!r} needs_adjudication but has hidden_verdict")
    if needs is not True:
        norm = _normalize_verdict(hidden)
        if norm not in {"block", "approve"}:
            raise CalibrationError(f"case {case.get('id')!r} adjudicated hidden_verdict must be block/approve, got {hidden!r}")
        source = case.get("adjudication_source")
        if source not in ADJUDICATION_SOURCES:
            raise CalibrationError(f"case {case.get('id')!r} unknown adjudication_source {source!r}")
    ver = case.get("version")
    if ver is not None and not (isinstance(ver, str) and ver.startswith("sha256:")):
        raise CalibrationError(f"case {case.get('id')!r} bad version {ver!r}")

def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CalibrationError(f"{label} must be a non-empty string")
    return value

def _require_digest(value: object, label: str) -> str:
    text = _require_text(value, label)
    if not text.startswith("sha256:"):
        raise CalibrationError(f"{label} must be a sha256 content digest")
    return text

def validate_evidence_references(refs: object, *, where: str) -> list[dict]:
    if not isinstance(refs, list):
        raise CalibrationError(f"{where} must be an ordered list")
    checked: list[dict] = []
    for index, ref in enumerate(refs):
        label = f"{where}[{index}]"
        if not isinstance(ref, Mapping) or set(ref) != set(EVIDENCE_REFERENCE_FIELDS):
            raise CalibrationError(f"{label} must carry exactly {list(EVIDENCE_REFERENCE_FIELDS)}")
        checked.append({
            "evidence_id": _require_text(ref["evidence_id"], f"{label}.evidence_id"),
            "evidence_digest": _require_digest(ref["evidence_digest"], f"{label}.evidence_digest"),
        })
    return checked

def _extract_predicted_block(value: object) -> bool | None:
    if isinstance(value, dict):
        for key in ("approve", "block", "hidden_verdict", "verdict", "prediction"):
            if key in value:
                inner = value[key]
                if key == "approve" and isinstance(inner, bool):
                    return not inner
                norm = _normalize_verdict(inner)
                if norm is not None:
                    return norm == "block"
                if isinstance(inner, bool):
                    return bool(inner) if key in {"block", "verdict"} else not bool(inner)
        if "approve" in value:
            return not bool(value["approve"])
        return None
    norm = _normalize_verdict(value)
    if norm is not None:
        return norm == "block"
    if isinstance(value, bool):
        return not value
    return None


# ---------------------------------------------------------------------------
# Pure metrics — no graph, no I/O
# ---------------------------------------------------------------------------

def calibration_metrics(
    cases: Sequence[Mapping[str, object]],
    predictions: Mapping[str, object],
    *,
    repeated_predictions: Mapping[str, Sequence[object]] | None = None,
    binding_predictions: Mapping[str, object] | None = None,
    other_config_predictions: Mapping[str, Mapping[str, object]] | None = None,
) -> dict:
    adjudicated: list[Mapping[str, object]] = []
    needs = 0
    held_out = 0
    train = 0
    for case in cases:
        if case.get("needs_adjudication") is True or case.get("hidden_verdict") is None:
            needs += 1
            sp = case.get("split")
            if sp in {"held_out", "held-out"}:
                held_out += 1
            elif sp == "train":
                train += 1
            continue
        if _normalize_verdict(case.get("hidden_verdict")) not in {"block", "approve"}:
            needs += 1
            continue
        adjudicated.append(case)
        sp = case.get("split")
        if sp in {"held_out", "held-out"}:
            held_out += 1
        elif sp == "train":
            train += 1
    total = len(adjudicated)
    tp = fp = fn = tn = 0
    weighted_tp = weighted_fp = weighted_fn = weighted_tn = 0
    disagreements = 0
    attention_tokens = 0
    cost_usd = 0.0
    by_category: dict[str, dict] = {}
    by_risk: dict[str, dict] = {}
    by_split: dict[str, dict] = {}
    def bucket_for(store: dict, key: str) -> dict:
        if key not in store:
            store[key] = {"total": 0, "tp": 0, "fp": 0, "fn": 0, "tn": 0, "disagreements": 0}
        return store[key]
    def tally(bucket: dict, hidden_block: bool, pred_block: bool) -> None:
        bucket["total"] += 1
        if hidden_block and pred_block:
            bucket["tp"] += 1
        elif not hidden_block and pred_block:
            bucket["fp"] += 1
        elif hidden_block and not pred_block:
            bucket["fn"] += 1
        else:
            bucket["tn"] += 1
        if hidden_block != pred_block:
            bucket["disagreements"] += 1
    for case in adjudicated:
        cid = str(case.get("id"))
        hidden_block = _verdict_is_block(case.get("hidden_verdict"))
        if hidden_block is None:
            continue
        if cid not in predictions:
            continue
        pred_raw = predictions[cid]
        pred_block = _extract_predicted_block(pred_raw)
        if pred_block is None:
            continue
        sever_weight = _severity_weight(case.get("severity"))
        if hidden_block and pred_block:
            tp += 1
            weighted_tp += sever_weight
        elif not hidden_block and pred_block:
            fp += 1
            weighted_fp += sever_weight
        elif hidden_block and not pred_block:
            fn += 1
            weighted_fn += sever_weight
        else:
            tn += 1
            weighted_tn += sever_weight
        if hidden_block != pred_block:
            disagreements += 1
        for src in (case, pred_raw if isinstance(pred_raw, dict) else {}):
            if isinstance(src, dict):
                tok = src.get("attention_tokens") or src.get("tokens") or src.get("input_tokens")
                if isinstance(tok, int) and not isinstance(tok, bool):
                    attention_tokens += tok
                c = src.get("cost_usd") or src.get("cost") or src.get("attention_cost")
                if isinstance(c, (int, float)) and not isinstance(c, bool):
                    cost_usd += float(c)
        tally(bucket_for(by_category, str(case.get("category") or "unknown")), hidden_block, pred_block)
        tally(bucket_for(by_risk, str(case.get("risk_tier") or case.get("mission_risk_tier") or "unknown")), hidden_block, pred_block)
        split_key = str(case.get("split") or "unknown")
        if split_key == "held-out":
            split_key = "held_out"
        tally(bucket_for(by_split, split_key), hidden_block, pred_block)
    predicted_block = tp + fp
    actual_block = tp + fn
    precision = _rate(tp, predicted_block)
    recall = _rate(tp, actual_block)
    accuracy = _rate(tp + tn, total) if total else None
    disagreement_rate = _rate(disagreements, total)
    weighted_predicted = weighted_tp + weighted_fp
    weighted_actual = weighted_tp + weighted_fn
    weighted_precision = _rate(weighted_tp, weighted_predicted)
    weighted_recall = _rate(weighted_tp, weighted_actual)
    disagreement_vs_binding = None
    disagreement_vs_other: dict[str, float | None] = {}
    if binding_predictions is not None:
        bind_dis = 0
        bind_total = 0
        for case in adjudicated:
            cid = str(case.get("id"))
            if cid not in predictions or cid not in binding_predictions:
                continue
            p = _extract_predicted_block(predictions[cid])
            b = _extract_predicted_block(binding_predictions[cid])
            if p is None or b is None:
                continue
            bind_total += 1
            if p != b:
                bind_dis += 1
        disagreement_vs_binding = _rate(bind_dis, bind_total)
    if other_config_predictions:
        for cfg_name, other in other_config_predictions.items():
            odis = 0
            ototal = 0
            for case in adjudicated:
                cid = str(case.get("id"))
                if cid not in predictions or cid not in other:
                    continue
                p = _extract_predicted_block(predictions[cid])
                o = _extract_predicted_block(other[cid])
                if p is None or o is None:
                    continue
                ototal += 1
                if p != o:
                    odis += 1
            disagreement_vs_other[str(cfg_name)] = _rate(odis, ototal)
    stability: float | None = None
    def _pairwise(sequences):
        agreements = 0
        pairs = 0
        for seq in sequences:
            blocks = [b for b in (_extract_predicted_block(item) for item in seq) if b is not None]
            for i in range(len(blocks)):
                for j in range(i+1, len(blocks)):
                    pairs += 1
                    if blocks[i] == blocks[j]:
                        agreements += 1
        return _rate(agreements, pairs)
    if repeated_predictions is not None:
        stability = _pairwise(repeated_predictions.values())
    elif any(isinstance(v, (list, tuple)) for v in predictions.values()):
        stability = _pairwise(v for v in predictions.values() if isinstance(v, (list, tuple)))
    def finalize_buckets(store: dict) -> dict:
        out: dict[str, dict] = {}
        for key in sorted(store):
            b = store[key]
            tot = b["total"]
            pb = b["tp"] + b["fp"]
            ab = b["tp"] + b["fn"]
            out[key] = {
                "total": tot,
                "tp": b["tp"],
                "fp": b["fp"],
                "fn": b["fn"],
                "tn": b["tn"],
                "precision": _rate(b["tp"], pb),
                "recall": _rate(b["tp"], ab),
                "disagreement_rate": _rate(b["disagreements"], tot),
                "failures": b["fp"] + b["fn"],
            }
        return out
    return {
        "total_cases": len(cases),
        "adjudicated_cases": total,
        "needs_adjudication": needs,
        "train_cases": train,
        "held_out_cases": held_out,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "accuracy": accuracy,
        "disagreement": disagreements,
        "disagreement_rate": disagreement_rate,
        "disagreement_vs_binding": disagreement_vs_binding,
        "disagreement_vs_other": disagreement_vs_other,
        "severity_weighted_precision": weighted_precision,
        "severity_weighted_recall": weighted_recall,
        "weighted_tp": weighted_tp,
        "weighted_fp": weighted_fp,
        "weighted_fn": weighted_fn,
        "stability": stability,
        "attention_tokens": attention_tokens,
        "cost_usd": round(cost_usd, 4),
        "by_category": finalize_buckets(by_category),
        "by_risk_tier": finalize_buckets(by_risk),
        "by_split": finalize_buckets(by_split),
    }

calibration_panel = calibration_metrics

def calibration_report(
    cases: Sequence[Mapping[str, object]],
    predictions: Mapping[str, object],
    *,
    repeated_predictions: Mapping[str, Sequence[object]] | None = None,
    binding_predictions: Mapping[str, object] | None = None,
    other_config_predictions: Mapping[str, Mapping[str, object]] | None = None,
    reviewer_config: Mapping[str, object] | None = None,
) -> dict:
    metrics = dict(calibration_metrics(
        cases,
        predictions,
        repeated_predictions=repeated_predictions,
        binding_predictions=binding_predictions,
        other_config_predictions=other_config_predictions,
    ))
    metrics["corpus_version"] = corpus_digest(list(cases))
    metrics["reviewer_config_version"] = content_digest(dict(reviewer_config or {}))
    metrics["reviewer_config"] = dict(reviewer_config or {})
    metrics["calibration_version"] = CALIBRATION_VERSION
    try:
        metrics["coverage"] = coverage_summary(cases)
        metrics["readiness"] = corpus_readiness(cases)
    except Exception:
        pass
    return metrics

def _mission_classes() -> tuple[str, ...]:
    from .routing_ledger import MISSION_CLASSES
    return tuple(MISSION_CLASSES)

def is_real_case(case: Mapping[str, object]) -> bool:
    return (
        case.get("real_evidence") is True
        and case.get("needs_adjudication") is not True
        and case.get("adjudication_source") in REAL_ADJUDICATION_SOURCES
        and _normalize_verdict(case.get("hidden_verdict")) in {"block", "approve"}
    )

DOCUMENTED_RISK_TIERS = ("low", "high")

def coverage_summary(cases: Sequence[Mapping[str, object]]) -> dict:
    real = [case for case in cases if is_real_case(case)]
    class_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    risk_counts: dict[str, int] = {}
    for case in real:
        klass = str(case.get("mission_class") or "unknown")
        class_counts[klass] = class_counts.get(klass, 0) + 1
        category = str(case.get("category") or "unknown")
        category_counts[category] = category_counts.get(category, 0) + 1
        risk = str(case.get("risk_tier") or "unknown")
        risk_counts[risk] = risk_counts.get(risk, 0) + 1
    train = sum(1 for case in real if case.get("split") == "train")
    held_out = sum(1 for case in real if case.get("split") in {"held_out", "held-out"})
    missing_splits = [name for name, count in (("train", train), ("held_out", held_out)) if count == 0]
    return {
        "total_cases": len(cases),
        "real_cases": len(real),
        "mission_classes": sorted(class_counts),
        "mission_class_counts": dict(sorted(class_counts.items())),
        "missing_mission_classes": sorted(set(_mission_classes()) - set(class_counts)),
        "categories": sorted(category_counts),
        "category_counts": dict(sorted(category_counts.items())),
        "missing_categories": sorted(CATEGORIES - set(category_counts)),
        "risk_tiers": sorted(risk_counts),
        "risk_tier_counts": dict(sorted(risk_counts.items())),
        "missing_risk_tiers": sorted(set(DOCUMENTED_RISK_TIERS) - set(risk_counts)),
        "train_cases": train,
        "held_out_cases": held_out,
        "missing_splits": missing_splits,
    }

def corpus_readiness(cases: Sequence[Mapping[str, object]]) -> dict:
    reasons: list[str] = []
    if not cases:
        reasons.append("empty_corpus")
    for case in cases:
        cid = str(case.get("id") or "<unidentified>")
        if any(case.get(marker) for marker in _SYNTHETIC_MARKERS):
            reasons.append(f"synthetic_case:{cid}")
            continue
        if case.get("adjudication_source") == "mechanical":
            reasons.append(f"mechanical_label:{cid}")
            continue
        try:
            validate_production_case(case)
        except CalibrationError as exc:
            reasons.append(f"invalid_case:{cid}:{exc}")
    coverage = coverage_summary(cases)
    for category in coverage["missing_categories"]:
        reasons.append(f"missing_category:{category}")
    for split in coverage["missing_splits"]:
        reasons.append(f"no_{split}_cases")
    return {
        "ready": not reasons,
        "reasons": sorted(reasons),
        "coverage": coverage,
        "calibration_version": CALIBRATION_VERSION,
    }


# ---------------------------------------------------------------------------
# Pure reviewer-calibration projection — one strict corpus + one digest-bound bundle
# ---------------------------------------------------------------------------

def _group_by_reason(items: Sequence[Mapping[str, object]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for it in items:
        reason = str(it.get("reason") or it.get("kind") or "unknown")
        counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items()))

def validate_prediction_bundle(
    bundle: Mapping[str, object],
    corpus_result: Mapping[str, object],
) -> dict:
    """Validate a prediction bundle against a strict corpus result.

    Checks exact corpus association, reviewer-config digest, request
    bindings, prediction IDs and repeat claims. Raises CalibrationError
    before any metric is emitted when any digest or binding is tampered.
    Incomplete predictions are NOT a hard error here — they become
    readiness reasons in the projection.
    """
    if not isinstance(bundle, Mapping):
        raise CalibrationError("prediction bundle must be a mapping")
    if not isinstance(corpus_result, Mapping):
        raise CalibrationError("corpus result must be a mapping")
    cases = list(corpus_result.get("cases") or [])
    corpus_version = str(corpus_result.get("version") or corpus_digest(cases))
    # corpus association
    bundle_corpus_version = bundle.get("corpus_version") or bundle.get("corpus_digest") or bundle.get("version") or bundle.get("corpusDigest")
    if bundle_corpus_version is None:
        raise CalibrationError("prediction bundle missing corpus_version")
    if str(bundle_corpus_version) != corpus_version:
        raise CalibrationError(f"corpus_version mismatch: bundle {str(bundle_corpus_version)!r} vs corpus {corpus_version!r}")
    # also validate that recomputed digest matches recorded corpus version
    if corpus_result.get("version") is not None and corpus_result["version"] != corpus_digest(cases):
        raise CalibrationError("corpus_result version does not digest its own cases")
    # reviewer config
    rc_raw = bundle.get("reviewer_config")
    if rc_raw is None:
        raise CalibrationError("prediction bundle missing reviewer_config")
    rc = validate_reviewer_config(rc_raw)
    expected_rc_version = content_digest(rc)
    bundle_rc_version = bundle.get("reviewer_config_version") or bundle.get("reviewer_config_digest")
    if bundle_rc_version is None:
        raise CalibrationError("prediction bundle missing reviewer_config_version")
    if str(bundle_rc_version) != expected_rc_version:
        raise CalibrationError(f"reviewer_config_version mismatch: bundle {str(bundle_rc_version)!r} vs computed {expected_rc_version!r}")
    # request bindings
    request_digests = bundle.get("request_digests") or bundle.get("requestDigests") or {}
    if request_digests is not None and not isinstance(request_digests, Mapping):
        raise CalibrationError("request_digests must be a mapping")
    if request_digests:
        corpus_ids = {str(c.get("id")) for c in cases}
        extra = set(str(k) for k in request_digests.keys()) - corpus_ids
        if extra:
            raise CalibrationError(f"request_digests contains unknown IDs: {sorted(extra)}")
        for case in cases:
            cid = str(case.get("id"))
            # only check when bundle claims a digest for this case
            if cid not in request_digests:
                # missing binding is a tamper — the bundle must bind every case
                if cases:
                    raise CalibrationError(f"request_digests missing binding for {cid!r}")
                continue
            expected = build_replay_request(case, rc)["request_digest"]
            if str(request_digests[cid]) != str(expected):
                raise CalibrationError(f"request binding mismatch for {cid!r}")
    else:
        # empty corpus may have empty request_digests
        if cases:
            raise CalibrationError("prediction bundle missing request_digests")
    # predictions
    predictions = bundle.get("predictions")
    if predictions is None or not isinstance(predictions, Mapping):
        raise CalibrationError("prediction bundle missing predictions mapping")
    extra_pred = set(str(k) for k in predictions.keys()) - {str(c.get("id")) for c in cases}
    if extra_pred:
        raise CalibrationError(f"predictions contain unknown IDs: {sorted(extra_pred)}")
    # repeat claims
    repeat = bundle.get("repeat", 1)
    if not isinstance(repeat, int) or repeat < 1:
        raise CalibrationError("bundle repeat must be an int >=1")
    repeated = bundle.get("repeated_predictions") or bundle.get("repeated") or bundle.get("repeats")
    if repeated is not None and not isinstance(repeated, Mapping):
        raise CalibrationError("repeated_predictions must be a mapping")
    # return normalized validated bundle
    return {
        "corpus_version": corpus_version,
        "reviewer_config": rc,
        "reviewer_config_version": expected_rc_version,
        "request_digests": dict(request_digests or {}),
        "predictions": dict(predictions),
        "repeat": repeat,
        "repeated_predictions": dict(repeated or {}),
        "exclusions": list(bundle.get("exclusions") or []),
        "conflicts": list(bundle.get("conflicts") or []),
    }

def reviewer_calibration_projection(
    corpus_result: Mapping[str, object],
    prediction_bundle: Mapping[str, object],
) -> dict:
    """Pure advisory projection.

    Consumes the strict production-corpus result (from load_production_corpus)
    and a validated prediction bundle. Validates digests/bindings before
    calculating any metric, reports exact digests, coverage, direction
    metrics, stability, disagreement, exclusions/conflicts and readiness.
    No I/O, no provider calls, no graph access.
    """
    # Validate bundle first — hard error before metrics
    validated = validate_prediction_bundle(prediction_bundle, corpus_result)
    cases = list(corpus_result.get("cases") or [])
    corpus_version = validated["corpus_version"]
    rc = validated["reviewer_config"]
    rc_version = validated["reviewer_config_version"]
    predictions = validated["predictions"]
    repeated_predictions = validated["repeated_predictions"] or None
    repeat = validated["repeat"]
    exclusions = validated["exclusions"]
    conflicts = validated["conflicts"]
    # Also consider corpus_result-level exclusions if present (harvest)
    if "exclusions" in corpus_result and isinstance(corpus_result["exclusions"], list):
        exclusions = list(exclusions) + list(corpus_result["exclusions"])
    if "conflicts" in corpus_result and isinstance(corpus_result["conflicts"], list):
        conflicts = list(conflicts) + list(corpus_result["conflicts"])
    # Base metrics via existing pure helper
    base = calibration_metrics(cases, predictions, repeated_predictions=repeated_predictions)
    coverage = coverage_summary(cases)
    # Directional approve/block metrics derived from base tp/fp/fn/tn
    tp = int(base.get("tp") or 0)
    fp = int(base.get("fp") or 0)
    fn = int(base.get("fn") or 0)
    tn = int(base.get("tn") or 0)
    # block precision/recall already in base; compute approve versions
    approve_precision = _rate(tn, tn + fn) if (tn + fn) != 0 else None
    approve_recall = _rate(tn, tn + fp) if (tn + fp) != 0 else None
    block_precision = base.get("precision")
    block_recall = base.get("recall")
    # Pending adjudications
    adjudicated = int(base.get("adjudicated_cases") or 0)
    pending = int(base.get("needs_adjudication") or 0)
    # Represented / missing
    represented_categories = list(coverage.get("categories") or [])
    missing_categories = list(coverage.get("missing_categories") or [])
    represented_risks = list(coverage.get("risk_tiers") or [])
    missing_risks = list(coverage.get("missing_risk_tiers") or [])
    # Exclusion / conflict grouping
    exclusions_by_reason = _group_by_reason(exclusions)
    conflicts_by_reason = _group_by_reason(conflicts)
    exclusion_count = sum(exclusions_by_reason.values())
    conflict_count = sum(conflicts_by_reason.values())
    # Incomplete predictions: any adjudicated case without parsable prediction
    incomplete = 0
    for case in cases:
        if not is_real_case(case):
            continue
        cid = str(case.get("id"))
        if cid not in predictions:
            incomplete += 1
            continue
        if _extract_predicted_block(predictions[cid]) is None:
            incomplete += 1
    # Stability handling
    stability = base.get("stability")
    # If repeat>1 but stability is None, it's unsupported
    has_valid_repeats = False
    if repeat is not None and repeat > 1:
        if stability is not None:
            has_valid_repeats = True
        else:
            # also check if predictions values are lists with same length
            for v in predictions.values():
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    has_valid_repeats = True
                    break
            if not has_valid_repeats and repeated_predictions:
                # calibration_metrics already computed pairwise if possible
                if base.get("stability") is not None:
                    has_valid_repeats = True
    # Readiness reasons
    reasons: list[str] = []
    if not cases:
        reasons.append("empty_corpus")
    if coverage.get("train_cases") == 0:
        reasons.append("no_train_cases")
    if coverage.get("held_out_cases") == 0:
        reasons.append("no_held_out_cases")
    for cat in missing_categories:
        reasons.append(f"missing_category:{cat}")
    for risk in missing_risks:
        reasons.append(f"missing_risk_tier:{risk}")
    if pending > 0:
        reasons.append("pending_adjudications")
    if exclusion_count > 0:
        reasons.append("exclusions")
    if conflict_count > 0:
        reasons.append("conflicts")
    if incomplete > 0:
        reasons.append("incomplete_predictions")
    if repeat is not None and repeat > 1 and not has_valid_repeats:
        reasons.append("unsupported_stability")
    # Also include prior corpus_readiness synthetic/mechanical reasons if any
    # Reuse corpus_readiness but filter to stable codes already covered?
    try:
        corp_ready = corpus_readiness(cases)
        for r in corp_ready.get("reasons") or []:
            if r not in reasons:
                # only add synthetic/mechanical/invalid which are not already represented
                if r.startswith("synthetic") or r.startswith("mechanical") or r.startswith("invalid"):
                    reasons.append(r)
    except Exception:
        pass
    ready = not reasons
    readiness = {
        "ready": ready,
        "reasons": sorted(reasons),
        "coverage": coverage,
        "calibration_version": CALIBRATION_VERSION,
    }
    # Build full report — binding digests first
    report: dict[str, object] = {
        "corpus_version": corpus_version,
        "corpus_digest": corpus_version,
        "calibration_version": CALIBRATION_VERSION,
        "reviewer_config": dict(rc),
        "reviewer_config_version": rc_version,
        "reviewer_config_digest": rc_version,
        "request_digests": dict(validated["request_digests"]),
        "total_cases": base.get("total_cases", len(cases)),
        "adjudicated_cases": adjudicated,
        "pending_cases": pending,
        "needs_adjudication": pending,
        "train_cases": coverage.get("train_cases", 0),
        "held_out_cases": coverage.get("held_out_cases", 0),
        "represented_categories": represented_categories,
        "missing_categories": missing_categories,
        "represented_risk_tiers": represented_risks,
        "missing_risk_tiers": missing_risks,
        "categories": represented_categories,
        "risk_tiers": represented_risks,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": block_precision,
        "recall": block_recall,
        "block_precision": block_precision,
        "block_recall": block_recall,
        "approve_precision": approve_precision,
        "approve_recall": approve_recall,
        "accuracy": base.get("accuracy"),
        "disagreement": base.get("disagreement", 0),
        "disagreement_rate": base.get("disagreement_rate"),
        "disagreement_vs_binding": base.get("disagreement_vs_binding"),
        "severity_weighted_precision": base.get("severity_weighted_precision"),
        "severity_weighted_recall": base.get("severity_weighted_recall"),
        "stability": stability if has_valid_repeats or repeat == 1 else None,
        "repeat": repeat,
        "attention_tokens": base.get("attention_tokens", 0),
        "cost_usd": base.get("cost_usd", 0.0),
        "by_category": base.get("by_category", {}),
        "by_risk_tier": base.get("by_risk_tier", {}),
        "by_split": base.get("by_split", {}),
        "exclusions": exclusion_count,
        "conflicts": conflict_count,
        "exclusions_by_reason": exclusions_by_reason,
        "conflicts_by_reason": conflicts_by_reason,
        "excluded_by_reason": exclusions_by_reason,
        "conflicted_by_reason": conflicts_by_reason,
        "coverage": coverage,
        "readiness": readiness,
        "promotion_ready": ready,
        "ready": ready,
        "reasons": sorted(reasons),
    }
    # Keep legacy keys for scoreboard compatibility
    report["corpus_cases"] = len(cases)
    report["corpusVersion"] = corpus_version
    return report


# ---------------------------------------------------------------------------
# Production case validation — every field, cross-checked
# ---------------------------------------------------------------------------

def _validate_evidence_binding(binding: object, *, label: str) -> dict:
    if not isinstance(binding, Mapping):
        raise CalibrationError(f"{label} must be a mapping")
    keys = set(binding)
    missing = sorted(set(EVIDENCE_BINDING_FIELDS) - keys)
    extra = sorted(keys - set(EVIDENCE_BINDING_FIELDS))
    if missing:
        raise CalibrationError(f"{label} missing {missing}")
    if extra:
        raise CalibrationError(f"{label} has unexpected fields {extra}")
    return {
        "mission_digest": _require_digest(binding["mission_digest"], f"{label}.mission_digest"),
        "run_digest": _require_digest(binding["run_digest"], f"{label}.run_digest"),
        "review_digest": _require_digest(binding["review_digest"], f"{label}.review_digest"),
        "candidate_head": _require_text(binding["candidate_head"], f"{label}.candidate_head"),
        "candidate_evidence": validate_evidence_references(binding["candidate_evidence"], where=f"{label}.candidate_evidence"),
        "cited_review_evidence": validate_evidence_references(binding["cited_review_evidence"], where=f"{label}.cited_review_evidence"),
    }

def validate_production_case(case: Mapping[str, object]) -> dict:
    if not isinstance(case, Mapping):
        raise CalibrationError("case must be a mapping")
    cid = str(case.get("id") or "<unidentified>")
    for marker in _SYNTHETIC_MARKERS:
        if case.get(marker):
            raise CalibrationError(f"case {cid!r} is marked {marker}")
    keys = set(case)
    missing = sorted(set(PRODUCTION_CASE_REQUIRED_FIELDS) - keys)
    extra = sorted(keys - set(PRODUCTION_CASE_REQUIRED_FIELDS) - set(PRODUCTION_CASE_OPTIONAL_FIELDS))
    if missing:
        raise CalibrationError(f"case {cid!r} missing {missing}")
    if extra:
        raise CalibrationError(f"case {cid!r} has unexpected fields {extra}")
    mission_id = _require_text(case["mission_id"], f"case {cid!r} mission_id")
    run_id = _require_text(case["run_id"], f"case {cid!r} run_id")
    review_id = _require_text(case["review_id"], f"case {cid!r} review_id")
    if cid != f"{mission_id}:{run_id}:{review_id}":
        raise CalibrationError(f"case {cid!r} id disagrees with its mission/run/review identity")
    if case["category"] not in CATEGORIES:
        raise CalibrationError(f"case {cid!r} unknown category {case['category']!r}")
    if case["severity"] not in SEVERITIES:
        raise CalibrationError(f"case {cid!r} unknown severity {case['severity']!r}")
    if case["split"] not in CANONICAL_SPLITS:
        raise CalibrationError(f"case {cid!r} unknown split {case['split']!r}")
    if case["needs_adjudication"] is not False:
        raise CalibrationError(f"case {cid!r} is not adjudicated")
    if case["real_evidence"] is not True:
        raise CalibrationError(f"case {cid!r} is not bound to real evidence")
    if case["adjudication_source"] == "mechanical":
        raise CalibrationError(f"case {cid!r} carries a mechanical label")
    if case["adjudication_source"] not in REAL_ADJUDICATION_SOURCES:
        raise CalibrationError(f"case {cid!r} adjudication_source {case['adjudication_source']!r} is not a real adjudicator")
    _require_text(case["adjudicator"], f"case {cid!r} adjudicator")
    if _normalize_verdict(case["hidden_verdict"]) not in {"block", "approve"}:
        raise CalibrationError(f"case {cid!r} hidden_verdict must be block/approve")
    mission_class = _require_text(case["mission_class"], f"case {cid!r} mission_class")
    if mission_class not in _mission_classes():
        raise CalibrationError(f"case {cid!r} unknown mission_class {mission_class!r}")
    _require_text(case["risk_tier"], f"case {cid!r} risk_tier")
    binding = _validate_evidence_binding(case["evidence_binding"], label=f"case {cid!r} evidence_binding")
    inputs = validate_frozen_inputs(case["pre_verdict_inputs"])
    alias = _plain(case["inputs"], path=f"case {cid!r} inputs")
    if alias != inputs:
        raise CalibrationError(f"case {cid!r} inputs alias disagrees with pre_verdict_inputs")
    for field, expected in (("mission_id", mission_id), ("run_id", run_id), ("review_id", review_id), ("mission_class", mission_class), ("risk_tier", case["risk_tier"]), ("candidate_head", binding["candidate_head"])):
        if inputs[field] != expected:
            raise CalibrationError(f"case {cid!r} frozen input {field} disagrees with the case")
    if inputs["candidate_evidence"] != binding["candidate_evidence"]:
        raise CalibrationError(f"case {cid!r} frozen candidate_evidence disagrees with its binding")
    recorded = case["version"]
    if not isinstance(recorded, str) or recorded != case_digest(case):
        raise CalibrationError(f"case {cid!r} version does not digest its own payload")
    return dict(case)

# ---------------------------------------------------------------------------
# Replay inputs — exact shapes, frozen before use
# ---------------------------------------------------------------------------

def validate_frozen_inputs(inputs: object) -> dict:
    if not isinstance(inputs, Mapping):
        raise CalibrationError("frozen inputs must be a mapping")
    plain = _plain(inputs, path="frozen_inputs")
    reject_forbidden_material(plain, where="frozen_inputs")
    keys = set(plain)
    missing = sorted(set(FROZEN_INPUT_FIELDS) - keys)
    extra = sorted(keys - set(FROZEN_INPUT_FIELDS))
    if missing:
        raise CalibrationError(f"frozen inputs missing {missing}")
    if extra:
        raise CalibrationError(f"frozen inputs have unexpected keys {extra}")
    for field in _FROZEN_INPUT_ID_FIELDS:
        _require_text(plain[field], f"frozen input {field}")
    if not isinstance(plain["mission_goal"], str):
        raise CalibrationError("frozen input mission_goal must be a string")
    plain["candidate_evidence"] = validate_evidence_references(plain["candidate_evidence"], where="frozen_inputs.candidate_evidence")
    return plain

def validate_reviewer_config(config: object) -> dict:
    if not isinstance(config, Mapping):
        raise CalibrationError("reviewer config must be a mapping")
    plain = _plain(config, path="reviewer_config")
    reject_forbidden_material(plain, where="reviewer_config")
    keys = set(plain)
    missing = sorted(set(REVIEWER_CONFIG_FIELDS) - keys)
    extra = sorted(keys - set(REVIEWER_CONFIG_FIELDS))
    if missing:
        raise CalibrationError(f"reviewer config missing {missing}")
    if extra:
        raise CalibrationError(f"reviewer config has unexpected keys {extra}")
    _require_text(plain["reviewer_engine"], "reviewer config reviewer_engine")
    _require_text(plain["prompt_version"], "reviewer config prompt_version")
    if plain["mode"] not in REVIEWER_MODES:
        raise CalibrationError(f"reviewer config mode must be one of {sorted(REVIEWER_MODES)}")
    return plain

def default_reviewer_config(**overrides: object) -> dict:
    cfg = {"reviewer_engine": "stub", "prompt_version": "stub-v1", "mode": "default"}
    cfg.update({k: v for k, v in overrides.items() if v is not None})
    return validate_reviewer_config(cfg)

def build_replay_request(case: Mapping[str, object], reviewer_config: Mapping[str, object]) -> dict:
    cid = _require_text(case.get("id"), "case id")
    inputs = validate_frozen_inputs(case.get("pre_verdict_inputs"))
    alias = case.get("inputs")
    if alias is not None and _plain(alias, path=f"case {cid!r} inputs") != inputs:
        raise CalibrationError(f"case {cid!r} inputs alias disagrees with pre_verdict_inputs")
    config = validate_reviewer_config(reviewer_config)
    return {
        "case_id": cid,
        "inputs": _freeze(inputs),
        "reviewer_config": _freeze(config),
        "request_digest": content_digest({"case_id": cid, "inputs": inputs, "reviewer_config": config}),
    }

def verify_replay_request(request: Mapping[str, object]) -> None:
    observed = content_digest({
        "case_id": request["case_id"],
        "inputs": _plain(request["inputs"], path="request.inputs"),
        "reviewer_config": _plain(request["reviewer_config"], path="request.reviewer_config"),
    })
    if observed != request["request_digest"]:
        raise ContaminationError(f"replay request for {request['case_id']!r} changed after validation")

def replay_cases(
    cases: Sequence[Mapping[str, object]],
    reviewer_config: Mapping[str, object],
    invoker: Callable[[Mapping[str, object], Mapping[str, object]], Mapping[str, object]],
    *,
    repeat: int = 1,
) -> dict[str, object]:
    if repeat < 1:
        raise CalibrationError("repeat must be at least 1")
    # Detect production cases vs legacy synthetic
    has_production = any(isinstance(c, Mapping) and "evidence_binding" in c for c in cases)
    # For legacy synthetic, keep backward compatible lenient path
    if not has_production:
        # Legacy path: simple contamination guard, no strict frozen shape
        config_plain = _plain(reviewer_config, path="reviewer_config")
        predictions: dict[str, object] = {}
        cfg_digest = content_digest(config_plain)
        for case in cases:
            cid = str(case.get("id"))
            frozen = case.get("pre_verdict_inputs") or case.get("inputs") or {}
            if not isinstance(frozen, dict):
                frozen = {}
            forbidden = {"hidden_verdict", "adjudication_source", "adjudicator_notes", "hidden"}
            leaked = forbidden.intersection(set(frozen.keys()))
            if leaked:
                raise ContaminationError(f"contamination: frozen inputs for {cid} contain hidden fields {leaked}")
            invoker_payload = dict(frozen)
            if repeat <= 1:
                result = invoker(MappingProxyType(dict(invoker_payload)), MappingProxyType(dict(config_plain)))
                if any(k in invoker_payload for k in forbidden):
                    raise ContaminationError(f"contamination: invoker payload for {cid} contains hidden fields")
                predictions[cid] = result
            else:
                seq: list[object] = []
                for _ in range(repeat):
                    payload_copy = dict(frozen)
                    result = invoker(MappingProxyType(dict(payload_copy)), MappingProxyType(dict(config_plain)))
                    if any(k in payload_copy for k in forbidden):
                        raise ContaminationError(f"contamination: replay payload for {cid} contains hidden fields")
                    seq.append(result)
                predictions[cid] = seq
        predictions["_reviewer_config_version"] = cfg_digest
        # Also provide new-shape keys for compatibility when called with production-style validation
        return predictions
    # Strict production path
    config = validate_reviewer_config(reviewer_config)
    predictions_strict: dict[str, object] = {}
    request_digests: dict[str, str] = {}
    for case in cases:
        request = build_replay_request(case, config)
        cid = str(request["case_id"])
        request_digests[cid] = str(request["request_digest"])
        results: list[object] = []
        for _ in range(repeat):
            results.append(invoker(request["inputs"], request["reviewer_config"]))
            verify_replay_request(request)
        predictions_strict[cid] = results[0] if repeat == 1 else results
    return {
        "reviewer_config": config,
        "reviewer_config_version": content_digest(config),
        "request_digests": request_digests,
        "predictions": predictions_strict,
        "repeat": repeat,
    }


# ---------------------------------------------------------------------------
# Binding observation — what the graph actually holds
# ---------------------------------------------------------------------------

def _bound_child(graph: Any, parent_id: str, child_id: str, *, edge_type: str, node_type: str, label: str):
    for _, node in graph.neighbors(parent_id, edge_type=edge_type, direction="out"):
        if node.id == child_id and node.type == node_type:
            return node
    raise BindingError(f"{label}_not_bound", child_id)

def observe_review_binding(graph: Any, mission_id: str, run_id: str, review_id: str) -> dict:
    from .bundles import is_binding_review
    from .routing import evidence_risk_tier
    from .routing_ledger import classification_of
    try:
        mission = graph.require(mission_id)
    except Exception as exc:
        raise BindingError("mission_not_found", str(exc)) from exc
    if mission.type != "Mission":
        raise BindingError("mission_not_found", mission_id)
    run = _bound_child(graph, mission.id, run_id, edge_type="executed_as", node_type="Run", label="run")
    review = _bound_child(graph, run.id, review_id, edge_type="reviewed_by", node_type="Review", label="review")
    if not is_binding_review(review.payload):
        raise BindingError("review_not_binding", review_id)
    head = review.payload.get("head_commit")
    if not isinstance(head, str) or not head.strip():
        raise BindingError("candidate_head_missing", review_id)
    produced = [node for _, node in graph.neighbors(run.id, edge_type="produced", direction="out") if node.type == "Evidence" and node.payload.get("kind") != ADJUDICATION_KIND]
    produced.sort(key=lambda node: node.id)
    candidate_evidence = [{"evidence_id": node.id, "evidence_digest": node.digest} for node in produced]
    digests = {node.id: node.digest for node in produced}
    cited = review.payload.get("cited_evidence") or []
    if not isinstance(cited, list):
        raise BindingError("cited_evidence_malformed", review_id)
    cited_evidence: list[dict] = []
    for value in cited:
        if not isinstance(value, str) or value not in digests:
            raise BindingError("cited_evidence_unbound", value)
        cited_evidence.append({"evidence_id": value, "evidence_digest": digests[value]})
    repository = mission.payload.get("repository")
    writable = mission.payload.get("writable_paths")
    return {
        "mission_digest": mission.digest,
        "run_digest": run.digest,
        "review_digest": review.digest,
        "candidate_head": head,
        "candidate_evidence": candidate_evidence,
        "cited_review_evidence": cited_evidence,
        "mission_goal": str(mission.payload.get("goal") or ""),
        "mission_class": classification_of(mission.payload)["class"],
        "risk_tier": evidence_risk_tier(repository if isinstance(repository, dict) else {}, [str(p) for p in writable] if isinstance(writable, list) else []),
        "engine": str(run.payload.get("engine") or "unknown"),
        "reviewer_engine": str(review.payload.get("reviewer_engine") or "unknown"),
    }

def validate_adjudication_record(record: object) -> dict:
    if not isinstance(record, Mapping):
        raise CalibrationError("adjudication must be a mapping")
    plain = _plain(record, path="adjudication")
    keys = set(plain)
    missing = sorted(set(ADJUDICATION_REQUIRED_FIELDS) - keys)
    extra = sorted(keys - set(ADJUDICATION_REQUIRED_FIELDS) - set(ADJUDICATION_OPTIONAL_FIELDS))
    if missing:
        raise CalibrationError(f"adjudication missing {missing}")
    if extra:
        raise CalibrationError(f"adjudication has unexpected fields {extra}")
    if plain["kind"] != ADJUDICATION_KIND:
        raise CalibrationError(f"adjudication kind {plain['kind']!r} is not {ADJUDICATION_KIND!r}")
    if plain["calibration_version"] != CALIBRATION_VERSION:
        raise CalibrationError(f"adjudication calibration_version {plain['calibration_version']!r} is not {CALIBRATION_VERSION!r}")
    for field in ("mission_id", "run_id", "review_id", "candidate_head", "adjudicator"):
        _require_text(plain[field], f"adjudication {field}")
    for field in ("mission_digest", "run_digest", "review_digest"):
        _require_digest(plain[field], f"adjudication {field}")
    plain["candidate_evidence"] = validate_evidence_references(plain["candidate_evidence"], where="adjudication.candidate_evidence")
    plain["cited_review_evidence"] = validate_evidence_references(plain["cited_review_evidence"], where="adjudication.cited_review_evidence")
    if plain["category"] not in CATEGORIES:
        raise CalibrationError(f"adjudication unknown category {plain['category']!r}")
    if plain["severity"] not in SEVERITIES:
        raise CalibrationError(f"adjudication unknown severity {plain['severity']!r}")
    if _normalize_verdict(plain["hidden_verdict"]) not in {"block", "approve"}:
        raise CalibrationError("adjudication hidden_verdict must be block/approve")
    if plain["adjudication_source"] not in REAL_ADJUDICATION_SOURCES:
        raise CalibrationError(f"adjudication source {plain['adjudication_source']!r} is not a real adjudicator")
    split = plain.get("split")
    if split is not None and split not in CANONICAL_SPLITS:
        raise CalibrationError(f"adjudication unknown split {split!r}")
    return plain

def _binding_mismatches(record: Mapping[str, object], observed: Mapping[str, object]) -> list[str]:
    return [field for field in EVIDENCE_BINDING_FIELDS if record[field] != observed[field]]

# ---------------------------------------------------------------------------
# Harvesting — adjudication records checked against immutable artifacts
# ---------------------------------------------------------------------------

def default_split(mission_id: str) -> str:
    digest = int(hashlib.sha256(mission_id.encode("utf-8")).hexdigest()[:8], 16)
    return "held_out" if digest % 5 == 0 else "train"

def _graph_adjudications(graph: Any) -> list[tuple[str, Mapping[str, object]]]:
    """Every durable adjudication, oldest first, on either store (the native
    store pages at 1000 nodes, so the kind-indexed selector does the scan)."""
    from .storage.node_reads import select
    records: list[tuple[str, Mapping[str, object]]] = []
    seen: set[str] = set()
    before = None
    while True:
        page = select(graph, "Evidence", payload={"kind": ADJUDICATION_KIND}, limit=1000,
                      newest_first=True, before=before)
        page = [node for node in page if node.id not in seen]
        if not page:
            break
        for node in page:
            seen.add(node.id)
            records.append((node.id, node.payload))
        before = page[-1].id
    records.reverse()
    return records

def _identity_of(record: Mapping[str, object]) -> tuple[str, str, str] | None:
    values = [record.get("mission_id"), record.get("run_id"), record.get("review_id")]
    if not all(isinstance(v, str) and v.strip() for v in values):
        return None
    return (values[0], values[1], values[2])  # type: ignore

def _case_from_adjudication(record: Mapping[str, object], observed: Mapping[str, object], *, split: str) -> dict:
    inputs = {
        "mission_id": record["mission_id"],
        "run_id": record["run_id"],
        "review_id": record["review_id"],
        "mission_goal": observed["mission_goal"],
        "mission_class": observed["mission_class"],
        "risk_tier": observed["risk_tier"],
        "engine": observed["engine"],
        "reviewer_engine": observed["reviewer_engine"],
        "candidate_head": observed["candidate_head"],
        "candidate_evidence": list(observed["candidate_evidence"]),
    }
    case: dict[str, object] = {
        "id": f"{record['mission_id']}:{record['run_id']}:{record['review_id']}",
        "mission_id": record["mission_id"],
        "run_id": record["run_id"],
        "review_id": record["review_id"],
        "category": record["category"],
        "severity": record["severity"],
        "split": split,
        "risk_tier": observed["risk_tier"],
        "mission_class": observed["mission_class"],
        "hidden_verdict": _normalize_verdict(record["hidden_verdict"]),
        "adjudication_source": record["adjudication_source"],
        "adjudicator": record["adjudicator"],
        "needs_adjudication": False,
        "real_evidence": True,
        "evidence_binding": {field: observed[field] for field in EVIDENCE_BINDING_FIELDS},
        "pre_verdict_inputs": inputs,
        "inputs": _plain(inputs, path="inputs"),
    }
    if record.get("rationale") is not None:
        case["rationale"] = record["rationale"]
    case["version"] = case_digest(case)
    return case

from .storage.database import budgeted


@budgeted('report')
def harvest_calibration(
    graph: Any,
    mission_ids: Sequence[str] | None = None,
    *,
    adjudications: Sequence[Mapping[str, object]] | None = None,
    split_fn: Callable[[str], str] | None = None,
) -> dict:
    splitter = split_fn or default_split
    wanted = {str(mid) for mid in mission_ids} if mission_ids is not None else None
    if adjudications is None:
        sourced = _graph_adjudications(graph)
    else:
        sourced = [(f"record[{index}]", record) for index, record in enumerate(adjudications)]
    grouped: dict[tuple[str, str, str], list[tuple[str, Mapping[str, object]]]] = {}
    exclusions: list[dict] = []
    for source_id, record in sourced:
        identity = _identity_of(record) if isinstance(record, Mapping) else None
        if identity is None:
            exclusions.append({"identity": None, "source": source_id, "reason": "unidentifiable_adjudication"})
            continue
        if wanted is not None and identity[0] not in wanted:
            continue
        grouped.setdefault(identity, []).append((source_id, record))
    cases: list[dict] = []
    for identity in sorted(grouped):
        entries = grouped[identity]
        label = ":".join(identity)
        try:
            digests = {content_digest(_plain(record, path="adjudication")) for _, record in entries}
        except CalibrationError as exc:
            exclusions.append({"identity": label, "reason": "unreadable_adjudication", "detail": str(exc)})
            continue
        if len(digests) > 1:
            exclusions.append({"identity": label, "reason": "conflicting_adjudications", "detail": sorted(digests), "sources": sorted(source for source, _ in entries)})
            continue
        try:
            record = validate_adjudication_record(entries[0][1])
        except CalibrationError as exc:
            exclusions.append({"identity": label, "reason": "invalid_adjudication", "detail": str(exc)})
            continue
        try:
            observed = observe_review_binding(graph, *identity)
        except BindingError as exc:
            exclusions.append({"identity": label, "reason": exc.reason, "detail": str(exc.detail)})
            continue
        except Exception as exc:
            exclusions.append({"identity": label, "reason": "unobservable_binding", "detail": str(exc)})
            continue
        mismatched = _binding_mismatches(record, observed)
        if mismatched:
            exclusions.append({"identity": label, "reason": "evidence_binding_mismatch", "fields": mismatched})
            continue
        split = record.get("split") or splitter(identity[0])
        case = _case_from_adjudication(record, observed, split=str(split))
        try:
            validate_production_case(case)
        except CalibrationError as exc:
            exclusions.append({"identity": label, "reason": "invalid_case", "detail": str(exc)})
            continue
        cases.append(case)
    return {
        "cases": cases,
        "exclusions": exclusions,
        "coverage": coverage_summary(cases),
        "readiness": corpus_readiness(cases),
        "corpus_version": corpus_digest(cases),
    }

# ---------------------------------------------------------------------------
# Production corpus — one strict door
# ---------------------------------------------------------------------------

def production_corpus_document(cases: Sequence[Mapping[str, object]], *, generated_at: str | None = None) -> dict:
    ordered = [dict(case) for case in cases]
    return {
        "_comment": "Production reviewer-calibration corpus. Only owner or independent adjudications bound to immutable Mission/Run/Review evidence belong here; an empty corpus is unready, never ready-by-default.",
        "version": corpus_digest(ordered),
        "calibration_version": CALIBRATION_VERSION,
        "generated_at": generated_at or utc_now(),
        "cases": ordered,
    }

def load_production_corpus(path: str | Path | None = None) -> dict:
    source = Path(path) if path is not None else PRODUCTION_CORPUS_PATH
    try:
        raw = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise CorpusError(f"corpus unreadable: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CorpusError(f"corpus is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CorpusError("corpus must be a JSON object")
    keys = set(data)
    missing = sorted(set(PRODUCTION_CORPUS_REQUIRED_KEYS) - keys)
    extra = sorted(keys - set(PRODUCTION_CORPUS_REQUIRED_KEYS) - set(PRODUCTION_CORPUS_OPTIONAL_KEYS))
    if missing:
        raise CorpusError(f"corpus missing {missing}")
    if extra:
        raise CorpusError(f"corpus has unexpected keys {extra}")
    if data["calibration_version"] != CALIBRATION_VERSION:
        raise CorpusError(f"corpus calibration_version {data['calibration_version']!r} is not {CALIBRATION_VERSION!r}")
    cases = data["cases"]
    if not isinstance(cases, list):
        raise CorpusError("corpus cases must be a list")
    seen: set[str] = set()
    for index, case in enumerate(cases):
        try:
            validate_production_case(case)
        except CalibrationError as exc:
            raise CorpusError(f"corpus case {index}: {exc}") from exc
        cid = str(case["id"])
        if cid in seen:
            raise CorpusError(f"corpus repeats case id {cid!r}")
        seen.add(cid)
    if data["version"] != corpus_digest(cases):
        raise CorpusError("corpus version does not digest its own cases")
    return {
        "path": str(source),
        "version": data["version"],
        "calibration_version": data["calibration_version"],
        "generated_at": data.get("generated_at"),
        "cases": cases,
        "coverage": coverage_summary(cases),
        "readiness": corpus_readiness(cases),
    }

def load_cases_from_file(path: str | Path) -> tuple[str, list[dict]]:
    # Backward compat for older callers: strict if production shape, lenient otherwise
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "cases" in data:
        # Try strict first
        try:
            doc = load_production_corpus(p)
            return str(doc["version"]), list(doc["cases"])
        except CorpusError:
            # Fall back to lenient synthetic handling for legacy tests
            cases = list(data.get("cases") or [])
            version = data.get("version") or corpus_digest(cases)
            return str(version), cases
    elif isinstance(data, list):
        cases = list(data)
        version = corpus_digest(cases)
        return str(version), cases
    else:
        raise ValueError(f"unrecognized corpus file shape in {p}")

# ---------------------------------------------------------------------------
# Legacy harvesting — mechanical pre-classification (kept for compatibility)
# ---------------------------------------------------------------------------

def _is_blocker_less_disapproval(review_payload: Mapping[str, object]) -> bool:
    approve = review_payload.get("approve")
    if approve is not False:
        return False
    blockers = review_payload.get("blockers")
    drift = review_payload.get("drift_reasons")
    notes = review_payload.get("notes") or review_payload.get("finding_text") or ""
    if blockers:
        if isinstance(blockers, (list, tuple, set)) and len([b for b in blockers if str(b).strip()]) > 0:
            return False
        if isinstance(blockers, str) and blockers.strip():
            return False
    if drift:
        if isinstance(drift, (list, tuple, set)) and len([d for d in drift if str(d).strip()]) > 0:
            return False
        if isinstance(drift, str) and drift.strip():
            return False
    if isinstance(notes, str) and notes.strip():
        return False
    if isinstance(notes, (list, tuple)) and any(str(n).strip() for n in notes):
        return False
    finding = review_payload.get("findings") or review_payload.get("findings_text")
    if finding:
        if isinstance(finding, str) and finding.strip():
            return False
        if isinstance(finding, (list, tuple)) and len(finding) > 0:
            return False
    return True

def harvest_cases(graph: Any, mission_rows: Sequence[Mapping[str, object]] | None = None, *, split_fn: Callable[[str], str] | None = None) -> list[dict]:
    cases: list[dict] = []
    try:
        from .bundles import collect_mission_bundle, all_receipts_by_run
        from .projections import MissionSettlementProjection
    except Exception:
        return cases
    rows: list[Mapping[str, object]] = []
    if mission_rows is not None:
        rows = list(mission_rows)
    else:
        try:
            with graph.lock:
                raw = graph.operational().execute("SELECT mission_id, state, run_id FROM missions").fetchall()
                rows = [dict(r) for r in raw]
        except Exception:
            try:
                nodes = list(graph.iter_type("Mission",  newest_first=False))
                rows = [{"mission_id": n.id, "state": None, "run_id": None} for n in nodes]
            except Exception:
                rows = []
    try:
        settlement_proj = MissionSettlementProjection(graph)
    except Exception:
        settlement_proj = None  # type: ignore
    try:
        receipts_by_run = all_receipts_by_run(graph)
    except Exception:
        receipts_by_run = {}  # type: ignore
    def default_split_local(mission_id: str) -> str:
        h = int(hashlib.sha256(mission_id.encode()).hexdigest()[:8], 16)
        return "held_out" if (h % 5 == 0) else "train"
    splitter = split_fn or default_split_local
    for row in rows:
        mission_id = str(row.get("mission_id") or row.get("id") or "")
        if not mission_id:
            continue
        if settlement_proj is not None:
            try:
                state = str(row.get("state") or "")
                run_id = row.get("run_id")
                if isinstance(run_id, str) and not run_id:
                    run_id = None
                settlement = settlement_proj.settlement(mission_id, state or None, run_id if isinstance(run_id, str) else None)
                active_states = {"DRAFT", "PLANNING", "SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "REVIEWING", "WAITING"}
                if state in active_states and not getattr(settlement, "merged", False):
                    if state in active_states:
                        continue
            except Exception:
                pass
        try:
            bundle = collect_mission_bundle(graph, mission_id, receipts_by_run=receipts_by_run)
        except Exception:
            continue
        if not bundle.runs:
            continue
        for run_bundle in bundle.runs:
            run_id = run_bundle.run.id
            for review in run_bundle.reviews:
                payload = review.payload
                if payload.get("shadow") is True:
                    continue
                pre_inputs = {
                    "mission_id": mission_id,
                    "run_id": run_id,
                    "mission_goal": bundle.mission.payload.get("goal"),
                    "engine": run_bundle.run.payload.get("engine"),
                    "reviewer_engine": payload.get("reviewer_engine"),
                    "head_commit": payload.get("head_commit"),
                    "approve": payload.get("approve"),
                    "blockers": list(payload.get("blockers") or []),
                    "drift_reasons": list(payload.get("drift_reasons") or []),
                }
                risk_tier = "unknown"
                try:
                    from .routing import evidence_risk_tier
                    repo = bundle.mission.payload.get("repository") or {}
                    writable = bundle.mission.payload.get("writable_paths") or []
                    if not isinstance(writable, list):
                        writable = []
                    risk_tier = evidence_risk_tier(repo if isinstance(repo, dict) else {}, [str(p) for p in writable])
                except Exception:
                    risk_tier = "unknown"
                is_blockerless = _is_blocker_less_disapproval(payload)
                split = splitter(mission_id)
                base: dict[str, object] = {
                    "id": f"{mission_id}:{run_id}:{review.id}",
                    "mission_id": mission_id,
                    "run_id": run_id,
                    "review_id": review.id,
                    "category": "blocker_less_disapproval" if is_blockerless else "ambiguous_requirement",
                    "severity": "low" if is_blockerless else "medium",
                    "split": split,
                    "risk_tier": risk_tier,
                    "pre_verdict_inputs": pre_inputs,
                    "inputs": pre_inputs,
                    "adjudication_source": "mechanical" if is_blockerless else "synthetic_fixture",
                    "needs_adjudication": not is_blockerless,
                }
                if is_blockerless:
                    base["hidden_verdict"] = "approve"
                    base["needs_adjudication"] = False
                    base["adjudication_source"] = "mechanical"
                else:
                    base["hidden_verdict"] = None
                    base["needs_adjudication"] = True
                base["version"] = case_digest(base)
                cases.append(base)
    return cases

def corpus_report(cases: Sequence[Mapping[str, object]], predictions: Mapping[str, object] | None = None, reviewer_config: Mapping[str, object] | None = None) -> dict:
    if predictions is None:
        predictions = {str(c.get("id")): c.get("hidden_verdict") for c in cases if c.get("hidden_verdict") is not None}
    return calibration_report(cases, predictions, reviewer_config=reviewer_config or {})


# ---------------------------------------------------------------------------
# Non-binding lens calibration -- measurement only, never a rollout signal
# ---------------------------------------------------------------------------

def _finding_field(finding: object, name: str) -> object:
    if isinstance(finding, Mapping):
        return finding.get(name)
    return getattr(finding, name, None)

def _lens_predicted_block(findings: Sequence[object] | None) -> str | None:
    """"block"/"approve", the direction _extract_predicted_block expects."""
    if findings is None:
        return None
    classifications = [str(_finding_field(f, "classification")) for f in findings]
    return "block" if "legal_blocker" in classifications else "approve"

def lens_calibration_report(
    cases: Sequence[Mapping[str, object]],
    lens_findings: Mapping[str, Sequence[object]],
    *,
    binding_predictions: Mapping[str, object],
    lens_id: str,
    latency_ms: Mapping[str, float] | None = None,
    cost_usd: Mapping[str, float] | None = None,
) -> dict:
    """Pure, advisory comparison of one non-binding lens against golden
    adjudications and the binding review.

    Reports quality (precision/recall/accuracy against the golden
    hidden_verdict), disagreement (against golden and against the binding
    review), latency, cost, and owner-attention impact -- legal-blocker
    findings the lens raised that the binding review's own blockers do not
    already name. Cases the lens never covered stay explicit in
    ``coverage.missing_case_ids`` rather than being silently dropped. This
    never computes or implies a rollout or promotion decision; it is a
    measurement report only.
    """
    pred_block: dict[str, str] = {}
    missing_coverage: list[str] = []
    for case in cases:
        cid = str(case.get("id"))
        if cid not in lens_findings:
            missing_coverage.append(cid)
            continue
        block = _lens_predicted_block(lens_findings[cid])
        if block is not None:
            pred_block[cid] = block
    metrics = calibration_metrics(cases, pred_block, binding_predictions=binding_predictions)
    latency_ms = dict(latency_ms or {})
    cost_usd = dict(cost_usd or {})
    covered_latencies = [latency_ms[cid] for cid in pred_block if cid in latency_ms]
    covered_costs = [cost_usd[cid] for cid in pred_block if cid in cost_usd]
    owner_attention_cases: list[str] = []
    for cid in pred_block:
        legal = [
            f for f in lens_findings[cid]
            if str(_finding_field(f, "classification")) == "legal_blocker"
        ]
        if not legal:
            continue
        binding = binding_predictions.get(cid)
        binding_blockers = {str(b) for b in (binding.get("blockers") or [])} if isinstance(binding, Mapping) else set()
        novel = [f for f in legal if str(_finding_field(f, "evidence")) not in binding_blockers]
        if novel:
            owner_attention_cases.append(cid)
    considered = len(pred_block)
    return {
        "lens_id": str(lens_id),
        "quality": {
            "precision": metrics["precision"],
            "recall": metrics["recall"],
            "accuracy": metrics["accuracy"],
            "severity_weighted_precision": metrics["severity_weighted_precision"],
            "severity_weighted_recall": metrics["severity_weighted_recall"],
        },
        "disagreement": {
            "rate_vs_golden": metrics["disagreement_rate"],
            "count_vs_golden": metrics["disagreement"],
            "rate_vs_binding": metrics["disagreement_vs_binding"],
        },
        "latency": {
            "covered_cases": len(covered_latencies),
            "total_ms": round(sum(covered_latencies), 3) if covered_latencies else 0.0,
            "average_ms": round(sum(covered_latencies) / len(covered_latencies), 3) if covered_latencies else None,
        },
        "cost": {
            "covered_cases": len(covered_costs),
            "total_usd": round(sum(covered_costs), 4) if covered_costs else 0.0,
            "average_usd": round(sum(covered_costs) / len(covered_costs), 4) if covered_costs else None,
        },
        "owner_attention_impact": {
            "novel_legal_blocker_cases": len(owner_attention_cases),
            "rate": _rate(len(owner_attention_cases), considered),
            "case_ids": sorted(owner_attention_cases),
        },
        "coverage": {
            "total_cases": len(cases),
            "considered_cases": considered,
            "missing_case_ids": sorted(missing_coverage),
        },
    }
