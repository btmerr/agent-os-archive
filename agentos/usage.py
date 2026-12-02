"""Append-only, graph-derived usage ledger projections."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import json
from typing import Mapping

from .graph import Graph, Node


RUN_USAGE_SCHEMA = "agentos.run.usage.v2"
REGISTERED_EXECUTION_ENGINES = frozenset({
    "claude", "codex", "grok", "hermes", "kimi", "muse", "opencode",
})
USAGE_MISSING_REASON_TYPES = frozenset({
    "binary_candidate", "not_recorded", "supported_not_reported",
    "unparsed", "unsupported", "zero_diff_candidate",
})
_RAW_PROVIDER_FIELDS = (
    "provider", "effective_provider", "effective_model", "tokens",
    "input_tokens", "cached_input_tokens", "cache_creation_input_tokens",
    "output_tokens",
    "reasoning_output_tokens", "cost_usd", "cost_basis", "usage_unparsed",
)
_TOKEN_SUPPORT = {
    "total": REGISTERED_EXECUTION_ENGINES - {"hermes"},
    "input": frozenset({"codex", "grok", "kimi", "muse"}),
    "cache_read": frozenset({"claude", "codex", "grok", "kimi", "muse"}),
    "cache_write": frozenset({"claude"}),
    "output": frozenset({"codex", "grok", "kimi", "muse"}),
    "reasoning": frozenset({"codex"}),
}
_COST_SUPPORT = frozenset({"claude", "codex", "grok", "opencode"})
_ENGINE_PROVIDER = {
    "claude": "anthropic", "codex": "openai", "grok": "xai",
    "kimi": "moonshot", "muse": "meta",
}


class UsageEnvelopeError(ValueError):
    """A run.usage v2 envelope is incomplete or internally ambiguous."""


def stream_model(engine: str, raw: str) -> str | None:
    """Return the last non-empty provider-reported model in a stream, or None."""
    effective_model = None
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        if engine == "claude" and event.get("type") in {"system", "assistant"}:
            source = event.get("message") if event.get("type") == "assistant" else event
        elif engine == "codex" and event.get("type") in {"session.created", "session_configured"}:
            source = event.get("msg", event)
        else:
            continue
        model = source.get("model") if isinstance(source, dict) else None
        if isinstance(model, str) and model.strip():
            effective_model = model[:200]
    return effective_model


def oracle_turn_usage(turn, *, engine: str | None = None, duration_ms=None) -> dict:
    """Reuse execution-stream parsers; never infer a price from model names."""
    from .runner.claude import ClaudeAdapter
    from .runner.codex import CodexAdapter
    from .runner.grok import GrokAdapter
    from .runner.kimi import KimiAdapter
    from .runner.muse import MuseAdapter
    from .runner.opencode import OpenCodeAdapter
    engine = engine or getattr(turn, "engine_id", "")
    payload = {"engine": engine, "tokens": _number(getattr(turn, "tokens", None), integer=True),
               "cost_usd": None, "effective_model": None, "duration_ms": duration_ms,
               "cost_basis": "provider_reported"}
    raw = getattr(turn, "raw_stdout", "") or ""
    from .context_observations import observe_stream
    payload["context_observations"] = observe_stream(engine, raw)
    adapter = {"claude": ClaudeAdapter, "codex": CodexAdapter, "grok": GrokAdapter,
               "kimi": KimiAdapter, "muse": MuseAdapter, "opencode": OpenCodeAdapter}.get(engine)
    try:
        if adapter:
            summary = adapter().parse_stream(raw)
            for field in ("cost_usd", "input_tokens", "cached_input_tokens", "output_tokens"):
                payload[field] = _number(getattr(summary, field, None), integer=field != "cost_usd")
        payload["effective_model"] = stream_model(engine, raw)
    except Exception:
        # Accounting cannot change a verdict or turn transport success into failure.
        payload["usage_unparsed"] = "provider stream could not be parsed"
    if payload["cost_usd"] is None:
        payload["cost_missing_reason"] = "provider did not report cost"
    return payload


def _missing(reason_type: str, detail: str) -> dict:
    if reason_type not in USAGE_MISSING_REASON_TYPES:
        raise UsageEnvelopeError(f"unknown usage missingness type: {reason_type}")
    return {
        "status": "unknown",
        "reason": {"type": reason_type, "detail": detail},
    }


def _fact(value: object, *, basis: str, estimated: bool = False) -> dict:
    return {
        "status": "estimated" if estimated else "observed",
        "value": value,
        "basis": basis,
    }


def _number(value: object, *, integer: bool = False) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if integer and not isinstance(value, int):
        return None
    return value


def _unknown_for(
    engine: str, field: str, *, supported: frozenset[str],
    unparsed: object,
) -> dict:
    if isinstance(unparsed, str) and unparsed:
        return _missing("unparsed", unparsed)
    if engine in supported:
        return _missing(
            "supported_not_reported",
            f"{engine} supports {field}, but this run recorded no value",
        )
    return _missing("unsupported", f"{engine or 'unknown'} does not report {field}")


def _numeric_fact(
    payload: Mapping, key: str, *, engine: str, field: str,
    supported: frozenset[str], integer: bool = False,
) -> dict:
    value = _number(payload.get(key), integer=integer)
    if value is not None:
        return _fact(value, basis=f"provider_reported:{key}")
    return _unknown_for(
        engine, field, supported=supported,
        unparsed=payload.get("usage_unparsed"),
    )


def _candidate_envelope(candidate: Mapping | None) -> dict:
    candidate = candidate or {}
    status = candidate.get("status")
    manifest = candidate.get("manifest_digest")
    head = candidate.get("head_commit")
    binding = {
        "manifest_digest": (
            _fact(manifest, basis="binding_review:manifest_digest")
            if isinstance(manifest, str) and manifest else
            _missing("not_recorded", "no reviewed manifest digest")
        ),
        "head_commit": (
            _fact(head, basis="binding_review:head_commit")
            if isinstance(head, str) and head else
            _missing("not_recorded", "no exact reviewed Git head")
        ),
    }
    if status == "binary":
        return {
            "status": _fact("binary", basis="reviewed_manifest:file_kinds"),
            "line_delta": _missing(
                "binary_candidate", "reviewed candidate contains binary changes"),
            **binding,
        }
    lines = _number(candidate.get("line_delta"), integer=True)
    if status == "zero_diff" or lines == 0:
        return {
            "status": _fact("zero_diff", basis="reviewed_manifest:text_diff"),
            "line_delta": _missing(
                "zero_diff_candidate", "reviewed candidate has no changed text lines"),
            **binding,
        }
    if status == "text" and lines is not None:
        return {
            "status": _fact("text", basis="reviewed_manifest:text_diff"),
            "line_delta": _fact(lines, basis="reviewed_manifest:lines_added+lines_removed"),
            **binding,
        }
    return {
        "status": _missing("not_recorded", "no exact reviewed candidate binding"),
        "line_delta": _missing("not_recorded", "no reviewed candidate line delta"),
        **binding,
    }


def normalize_run_usage_v2(
    payload: Mapping, *, run_payload: Mapping | None = None,
    reviewed_candidate: Mapping | None = None,
) -> dict:
    """Normalize one engine observation into the strict run.usage v2 envelope.

    Provider-emitted values remain byte-for-byte distinguishable in
    ``raw_provider_facts``. Normalized observations and estimates carry their
    basis; every absent value is an explicit typed unknown.
    """
    run_payload = run_payload or {}
    engine_value = payload.get("engine", run_payload.get("engine"))
    engine = engine_value.strip() if isinstance(engine_value, str) else ""
    engine_fact = (
        _fact(engine, basis="run.usage:engine") if engine else
        _missing("not_recorded", "execution engine was not recorded")
    )

    provider = payload.get("effective_provider", payload.get("provider"))
    if not isinstance(provider, str) or not provider:
        provider = run_payload.get("effective_provider", run_payload.get("provider"))
    if isinstance(provider, str) and provider:
        provider_fact = _fact(provider, basis="recorded:effective_provider")
    elif engine in _ENGINE_PROVIDER:
        provider_fact = _fact(
            _ENGINE_PROVIDER[engine], basis=f"engine_registry:{engine}",
            estimated=True,
        )
    else:
        provider_fact = _missing(
            "not_recorded", f"effective provider is not known for {engine or 'this run'}")

    model = payload.get("effective_model")
    model_basis = "run.usage:effective_model"
    if not isinstance(model, str) or not model:
        model = run_payload.get("effective_model")
        model_basis = "run:effective_model"
    if not isinstance(model, str) or not model:
        model = run_payload.get("model")
        model_basis = "run:model"
    model_fact = (
        _fact(model, basis=model_basis) if isinstance(model, str) and model else
        _missing("supported_not_reported", "effective model was not recorded")
    )

    token_keys = {
        "input": "input_tokens", "cache_read": "cached_input_tokens",
        "cache_write": "cache_creation_input_tokens",
        "output": "output_tokens", "reasoning": "reasoning_output_tokens",
    }
    tokens = {
        name: _numeric_fact(
            payload, key, engine=engine, field=f"tokens.{name}",
            supported=_TOKEN_SUPPORT[name], integer=True,
        )
        for name, key in token_keys.items()
    }
    total = _number(payload.get("tokens"), integer=True)
    if total is not None:
        tokens["total"] = _fact(total, basis="provider_reported:tokens")
    elif all(tokens[name].get("status") in {"observed", "estimated"}
             for name in ("input", "output")):
        tokens["total"] = _fact(
            tokens["input"]["value"] + tokens["output"]["value"],
            basis="sum:tokens.input+tokens.output", estimated=True,
        )
    else:
        tokens["total"] = _unknown_for(
            engine, "tokens.total", supported=_TOKEN_SUPPORT["total"],
            unparsed=payload.get("usage_unparsed"),
        )

    cost = _numeric_fact(
        payload, "cost_usd", engine=engine, field="cost_usd",
        supported=_COST_SUPPORT,
    )
    if cost["status"] == "observed" and isinstance(payload.get("cost_basis"), str):
        cost["basis"] = payload["cost_basis"]
    active = _numeric_fact(
        payload, "wall_time_seconds", engine=engine,
        field="active_execution_seconds",
        supported=REGISTERED_EXECUTION_ENGINES,
    )
    if active["status"] == "observed":
        active["basis"] = "supervisor_elapsed:started_at..observed_at"

    prepared_value = run_payload.get("prepared_candidate")
    prepared = _fact(
        bool(prepared_value), basis="run:prepared_candidate_presence")
    continuation_of = run_payload.get("continuation_of")
    continuation = {
        "status": _fact(
            "continuation" if isinstance(continuation_of, str) and continuation_of
            else "initial",
            basis="run:continuation_of_presence",
        ),
        "of_run_id": (
            _fact(continuation_of, basis="run:continuation_of")
            if isinstance(continuation_of, str) and continuation_of else
            _missing("not_recorded", "run is not a continuation")
        ),
    }
    raw_provider = {
        key: payload[key] for key in _RAW_PROVIDER_FIELDS if key in payload
    }
    envelope = {
        "schema": RUN_USAGE_SCHEMA,
        "engine": engine_fact,
        "effective_provider": provider_fact,
        "effective_model": model_fact,
        "tokens": tokens,
        "cost_usd": cost,
        "active_execution_seconds": active,
        "prepared": prepared,
        "continuation": continuation,
        "reviewed_candidate": _candidate_envelope(reviewed_candidate),
        "raw_provider_facts": raw_provider,
    }
    validate_run_usage_v2(envelope)
    return envelope


def _validate_fact(value: object, label: str) -> None:
    if not isinstance(value, Mapping):
        raise UsageEnvelopeError(f"{label} must be a usage fact")
    status = value.get("status")
    if status in {"observed", "estimated"}:
        if value.get("value") is None:
            raise UsageEnvelopeError(f"{label} has no value")
        if not isinstance(value.get("basis"), str) or not value["basis"]:
            raise UsageEnvelopeError(f"{label} has no basis")
        return
    if status != "unknown":
        raise UsageEnvelopeError(f"{label} has invalid status")
    reason = value.get("reason")
    if (not isinstance(reason, Mapping)
            or reason.get("type") not in USAGE_MISSING_REASON_TYPES
            or not isinstance(reason.get("detail"), str)
            or not reason["detail"]):
        raise UsageEnvelopeError(f"{label} unknown lacks a typed reason")


def validate_run_usage_v2(envelope: Mapping) -> dict:
    """Validate and return one run.usage v2 envelope."""
    if envelope.get("schema") != RUN_USAGE_SCHEMA:
        raise UsageEnvelopeError("unsupported run.usage schema")
    paths = (
        "engine", "effective_provider", "effective_model", "cost_usd",
        "active_execution_seconds", "prepared",
    )
    for path in paths:
        if path not in envelope:
            raise UsageEnvelopeError(f"run.usage v2 lacks {path}")
        _validate_fact(envelope[path], path)
    for group, fields in {
        "tokens": ("total", "input", "cache_read", "cache_write", "output", "reasoning"),
        "continuation": ("status", "of_run_id"),
        "reviewed_candidate": (
            "status", "line_delta", "manifest_digest", "head_commit"),
    }.items():
        values = envelope.get(group)
        if not isinstance(values, Mapping):
            raise UsageEnvelopeError(f"run.usage v2 lacks {group}")
        for field in fields:
            if field not in values:
                raise UsageEnvelopeError(f"run.usage v2 lacks {group}.{field}")
            _validate_fact(values[field], f"{group}.{field}")
    if not isinstance(envelope.get("raw_provider_facts"), Mapping):
        raise UsageEnvelopeError("run.usage v2 lacks raw_provider_facts")
    return dict(envelope)


@dataclass(frozen=True, slots=True)
class UsageObservation:
    """Validated aggregate usage fields from one immutable observation."""

    tokens: int | None
    cost_usd: float | None

    def as_dict(self) -> dict:
        return {"tokens": self.tokens, "cost_usd": self.cost_usd}


def normalize_usage_observation(payload: Mapping) -> UsageObservation:
    """Normalize malformed aggregate usage fields to explicit unknowns."""
    tokens = payload.get("tokens")
    normalized_tokens = (
        tokens if isinstance(tokens, int) and not isinstance(tokens, bool)
        and tokens >= 0 else None
    )
    cost = payload.get("cost_usd")
    normalized_cost = (
        float(cost) if isinstance(cost, (int, float))
        and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0
        else None
    )
    return UsageObservation(normalized_tokens, normalized_cost)


def burn_report(graph: Graph) -> dict:
    """Aggregate every run usage Event by engine and observation window."""
    now = datetime.now(timezone.utc)
    cutoffs = {
        "last_5_hours": now - timedelta(hours=5),
        "last_7_days": now - timedelta(days=7),
    }
    buckets = {}
    events = (graph.iter_events(kind='run.usage') if hasattr(graph, 'database')
              else list(graph.iter_type("Event")))
    for event in events:
        payload = event.payload
        if payload.get("kind") != "run.usage":
            continue
        engine_value = payload.get("engine")
        engine = (engine_value.strip() if isinstance(engine_value, str) else "")
        engine = engine or "unknown"
        windows = buckets.setdefault(engine, {
            name: _burn_summary([]) for name in ('all_time', *cutoffs)
        })
        record = normalize_usage_observation(payload)
        included = ['all_time']
        payload_time = payload.get("at", payload.get("timestamp"))
        observed_at = _timestamp(payload_time) or _timestamp(event.created_at)
        if observed_at is not None:
            for name, cutoff in cutoffs.items():
                if observed_at >= cutoff:
                    included.append(name)
        delta = _burn_summary([record])
        for name in included:
            for key, value in delta.items():
                windows[name][key] += value
    return {
        "engines": {
            engine: windows
            for engine, windows in sorted(buckets.items())
        }
    }


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


_timestamp = parse_timestamp


def _burn_summary(records: list[UsageObservation]) -> dict:
    tokens = [record.tokens for record in records if record.tokens is not None]
    costs = [record.cost_usd for record in records
             if record.cost_usd is not None]
    return {
        "record_count": len(records),
        "observed_tokens": sum(tokens),
        "observed_cost_usd": float(sum(costs)),
        "unknown_token_records": len(records) - len(tokens),
        "unknown_cost_records": len(records) - len(costs),
    }


def mission_usage(graph: Graph, mission: Node) -> dict:
    """Project planning usage and every execution attempt for a mission."""
    sources: list[dict] = []
    conversation_id = mission.provenance.get("conversation")
    if isinstance(conversation_id, str) and graph.get(conversation_id):
        conversation = graph.head_of(conversation_id)
        engine = conversation.payload.get("engine")
        for index, turn in enumerate(conversation.payload.get("turns") or []):
            if turn.get("role") != "oracle":
                continue
            sources.append({
                "source": "oracle", "conversation_id": conversation.id,
                "turn": index, "engine": engine,
                "tokens": turn.get("tokens"), "cost_usd": None,
            })

    runs = [node for _, node in graph.neighbors(
        mission.id, edge_type="executed_as", direction="out",
    ) if node.type == "Run" and not node.payload.get("prepared_candidate")]
    runs.sort(key=lambda node: node.id)
    for run in runs:
        usage = _run_usage_head(graph, run)
        sources.append({
            "source": "run", "run_id": run.id,
            "engine": (usage.payload.get("engine") if usage else
                       run.payload.get("engine")),
            **run_usage_projection(graph, run, usage),
        })
    return _summarize(sources)


def lifetime_usage(graph: Graph) -> dict:
    """Aggregate current Conversation and run-usage heads, never SQL tables."""
    if hasattr(graph, 'database'):
        from .storage.usage_reads import lifetime
        return lifetime(graph)
    sources: list[dict] = []
    for conversation in graph.iter_type("Conversation"):
        # A newer revision points to the old revision. Only un-superseded heads
        # contribute, so copied turn history is counted once.
        if graph.neighbors(conversation.id, edge_type="supersedes", direction="in"):
            continue
        for index, turn in enumerate(conversation.payload.get("turns") or []):
            if turn.get("role") == "oracle":
                sources.append({
                    "source": "oracle", "conversation_id": conversation.id,
                    "turn": index, "engine": conversation.payload.get("engine"),
                    "tokens": turn.get("tokens"), "cost_usd": None,
                })
    for run in graph.iter_type("Run"):
        usage = _run_usage_head(graph, run)
        if usage is not None:
            sources.append({
                "source": "run", "run_id": run.id,
                "engine": usage.payload.get("engine"),
                "tokens": usage.payload.get("tokens"),
                "cost_usd": usage.payload.get("cost_usd"),
                "usage_event_id": usage.id,
            })
    return _summarize(sources)


def run_usage_projection(graph, run, usage):
    """Current summary facts; the original usage Event remains audit history."""
    payload = usage.payload if usage is not None else {}
    effort = payload.get('effective_execution_effort')
    basis = 'recorded_local_usage'
    error = None
    if run.payload.get('execution_host', 'local') != 'local' or 'prepared_candidate' in run.payload:
        from .storage.remote_return import execution_effort
        from .storage.database import StorageError
        basis = 'bound_remote_return'
        try:
            effort = execution_effort(graph, run)
        except (StorageError, ValueError) as exc:
            if not str(exc).startswith(('storage.remote_effort_', 'remote.execution_effort_')):
                raise
            effort, error = None, str(exc)
        if effort is None:
            basis = 'unverified_remote_configuration'
    effort = effort if isinstance(effort, str) and effort else None
    return {'tokens': payload.get('tokens'), 'cost_usd': payload.get('cost_usd'),
        'usage_event_id': usage.id if usage is not None else None,
        'effective_execution_effort': effort,
        'execution_effort_status': 'configured' if effort is not None else 'unknown',
        'execution_effort_basis': basis, **({'execution_effort_error': error} if error else {})}


def run_usage_head(graph: Graph, run: Node) -> Node | None:
    if hasattr(graph, 'database'):
        from .storage.usage_reads import run_head
        return run_head(graph, run)
    events = (event for _, event in graph.neighbors(run.id, edge_type="produced", direction="out")
              if event.type == "Event" and event.payload.get("kind") == "run.usage")
    return _usage_head(graph, events)


def _usage_head(graph, events):
    """Keep the established max-ID successor walk and concurrent-root choice."""
    heads: dict[str, Node] = {}
    for event in events:
        head = graph.head_of(event.id)
        heads[head.id] = head
    if not heads:
        return None
    # Concurrent initial observations are not expected, but choosing one head
    # deterministically keeps projections stable if an old database has them.
    return heads[sorted(heads)[-1]]


_run_usage_head = run_usage_head


def _summarize(sources: list[dict]) -> dict:
    observations = [normalize_usage_observation(item) for item in sources]
    sources = [
        {**item, **observation.as_dict()}
        for item, observation in zip(sources, observations)
    ]
    token_values = [item.tokens for item in observations
                    if item.tokens is not None]
    cost_values = [item.cost_usd for item in observations
                   if item.cost_usd is not None]
    unknown_tokens = sum(item.tokens is None for item in observations)
    unknown_cost = sum(item.cost_usd is None for item in observations)
    return {
        "sources": sources,
        "runs": [item for item in sources if item["source"] == "run"],
        "observed_tokens": sum(token_values) if sources else None,
        "observed_cost_usd": float(sum(cost_values)) if sources else None,
        "unknown_token_records": unknown_tokens,
        "unknown_cost_records": unknown_cost,
        "record_count": len(sources),
        "complete": bool(sources) and unknown_tokens == 0 and unknown_cost == 0,
    }
