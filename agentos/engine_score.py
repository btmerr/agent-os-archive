"""One quality-adjusted performance score per engine per macro-class.

The routing ledger already reports outcome counts per (mission class,
engine). Twelve mission classes split the evidence so thinly that most
cells never reach a usable sample, and a merged mission counts the same
whether it landed clean or cost three review rounds, a ratchet refusal,
and two operator commands.

This module folds the twelve routing classes into three macro-classes and
combines five recency-weighted quality components into one composite per
(macro-class, engine) cell, shrunk toward the macro-class pool mean by the
cell's effective sample weight. Every component is normalized to [0, 1]
with 1 as best, so a higher composite is always better.

Nothing here routes anything. `resolve_routing` and every selection path
in `routing_ledger` are untouched; this is a read-side measurement that an
operator (or a later, separately approved change) may consult. The table
is derived on every call: no counter, no cache, no state-root write.

`score_from_observations` is pure — it reads no clock and no graph, and
takes `now` as a required keyword. `build_score_table` is the graph
joiner: it derives observations from mission bundles by reusing
`advisory_analytics` (episodes, retry economics) and
`routing_ledger.classification_of`, never by reclassifying artifacts
itself.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from .advisory_analytics import (
    KNOWN_NON_SUCCESS_STATES,
    SUCCESS_STATES,
    UNSETTLED_STATES,
    failure_episodes,
    retry_economics,
)
from .brain_gate import _RATCHET_MEASURE_RE as RATCHET_MEASURE_RE
from .bundles import (
    MissionBundle, all_receipts_by_run, collect_mission_bundle,
    is_shadow_review,
)
from .graph import Graph, GraphError
from .ids import content_digest
from .paths import state_root
from .projections import canonical_mission_rows
from .routing_ledger import classification_of
from .scoreboard import _review_is_infrastructure as review_is_infrastructure
from .usage import parse_timestamp

SCHEMA = "agentos-engine-score.v1"

#: The three macro-classes, in report order.
MACRO_CLASSES = ("guarded-core", "ordinary-code", "docs-tools")

#: Every routing class in agentos/routing_policy.json folds onto exactly one
#: macro-class. Guarded core is the blast-radius tier that carries
#: authorization, enforcement, durable data, and the hardest design work;
#: ordinary code is reviewed product and adapter work; docs-tools is the
#: low-blast-radius tier.
MACRO_CLASS_OF_ROUTING_CLASS: Mapping[str, str] = {
    "service-core": "guarded-core",
    "enforcement-core": "guarded-core",
    "graph-module": "guarded-core",
    "hardest-design": "guarded-core",
    "product-surface": "ordinary-code",
    "adapter": "ordinary-code",
    "bounded-fix": "ordinary-code",
    "ui-proofed": "ordinary-code",
    "analytics-read-side": "ordinary-code",
    "docs-sweep": "docs-tools",
    "test-infra": "docs-tools",
    "research": "docs-tools",
}

#: A mission's evidence decays with a fourteen-day half-life, so a quarter
#: of stale history never outweighs the last two weeks of behavior.
RECENCY_HALF_LIFE_DAYS = 14.0

#: Prior weight, in units of fresh missions, pulling a thin cell toward its
#: macro-class pool mean. A cell needs roughly four fresh missions before it
#: speaks louder than the pool.
SHRINKAGE_PRIOR_WEIGHT = 4.0

#: Declared constant composite weights. Components with no evidence in a
#: cell are dropped and the remaining weights are renormalized.
COMPONENT_WEIGHTS: Mapping[str, float] = {
    "first_pass_rate": 0.30,
    "review_finding_density": 0.20,
    "post_merge_attribution": 0.25,
    "structural_pressure": 0.15,
    "operator_toil": 0.10,
}

_PRECISION = 6
_SECONDS_PER_DAY = 86400.0


class EngineScoreError(ValueError):
    """The observations cannot yield a score table."""

    def __init__(self, code: str, detail: object = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)


def macro_class_of(routing_class: object) -> str:
    """Fold one routing class onto its macro-class, or refuse."""
    name = routing_class if isinstance(routing_class, str) else ""
    macro = MACRO_CLASS_OF_ROUTING_CLASS.get(name)
    if macro is None:
        raise EngineScoreError(
            "engine_score.unmapped_routing_class", repr(routing_class))
    return macro


def recency_weight(observed_at: object, *, now: object) -> float:
    """0.5 ** (age_days / 14): a fortnight-old mission counts half."""
    moment = _moment(observed_at, "observed_at")
    current = _moment(now, "now")
    age_days = max(
        0.0, (current - moment).total_seconds() / _SECONDS_PER_DAY)
    return 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)


# -- component readings ---------------------------------------------------
#
# Each reading answers "what did this one mission show?" and returns None
# when the mission carries no evidence for that component. The cell's raw
# component value is the recency-weighted mean of its readings, passed
# through the component's normalizer so that 1.0 is always best.


def _read_first_pass(observation: Mapping) -> float | None:
    value = observation.get("first_pass")
    if value is None:
        return None
    if not isinstance(value, bool):
        raise EngineScoreError(
            "engine_score.malformed_observation", f"first_pass={value!r}")
    return 1.0 if value else 0.0


def _read_review_findings(observation: Mapping) -> float | None:
    return _count(observation, "review_real_findings")


def _read_attributions(observation: Mapping) -> float | None:
    return _count(observation, "post_merge_attributions")


def _read_structural_pressure(observation: Mapping) -> float | None:
    refusals = _count(observation, "ratchet_refusals")
    growth = _count(observation, "near_clone_growth")
    if refusals is None and growth is None:
        return None
    candidates = _count(observation, "candidates")
    divisor = candidates if candidates is not None and candidates >= 1 else 1.0
    return ((refusals or 0.0) + (growth or 0.0)) / divisor


def _read_operator_toil(observation: Mapping) -> float | None:
    return _count(observation, "operator_corrective_replies")


def _rate(mean: float) -> float:
    """A reading already expressed as a best-is-one rate."""
    return min(1.0, max(0.0, mean))


def _inverted(mean: float) -> float:
    """A best-is-zero count folded into (0, 1] with 1 as best."""
    return 1.0 / (1.0 + max(0.0, mean))


_COMPONENT_TABLE: tuple[
    tuple[str, Callable[[Mapping], float | None], Callable[[float], float]],
    ...,
] = (
    ("first_pass_rate", _read_first_pass, _rate),
    ("review_finding_density", _read_review_findings, _inverted),
    ("post_merge_attribution", _read_attributions, _inverted),
    ("structural_pressure", _read_structural_pressure, _inverted),
    ("operator_toil", _read_operator_toil, _inverted),
)

#: Report order for the five components.
COMPONENTS = tuple(name for name, _reader, _normalize in _COMPONENT_TABLE)


# -- the pure scorer ------------------------------------------------------


def score_from_observations(
    observations: Iterable[Mapping], *, now: object,
) -> dict:
    """Score every (macro-class, engine) pair from per-mission records.

    Pure: the only time input is ``now``. Every float in the returned table
    is rounded, so replaying identical observations reproduces an identical
    canonical encoding and digest.
    """
    current = _moment(now, "now")
    parsed = [_parse_observation(item, current) for item in observations]
    engines = sorted({item["engine"] for item in parsed})
    rows: list[dict] = []
    for macro_class in MACRO_CLASSES:
        members = [item for item in parsed if item["macro_class"] == macro_class]
        cells = {
            engine: _cell(macro_class, engine,
                          [item for item in members if item["engine"] == engine])
            for engine in engines
        }
        pool_mean = _pool_mean(cells.values())
        for engine in engines:
            rows.append(_finish_row(cells[engine], pool_mean))
    body = {
        "schema": SCHEMA,
        "as_of": _iso(current),
        "macro_classes": list(MACRO_CLASSES),
        "engines": engines,
        "components": list(COMPONENTS),
        "component_weights": dict(COMPONENT_WEIGHTS),
        "recency_half_life_days": RECENCY_HALF_LIFE_DAYS,
        "shrinkage_prior_weight": SHRINKAGE_PRIOR_WEIGHT,
        "observation_count": len(parsed),
        "advisory_only": True,
        "routes_nothing": True,
        "rows": rows,
    }
    return {**body, "digest": content_digest(body)}


def canonical_json(table: Mapping) -> str:
    """The one byte-exact encoding of a score table."""
    return json.dumps(
        table, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _parse_observation(observation: Mapping, now: datetime) -> dict:
    if not isinstance(observation, Mapping):
        raise EngineScoreError(
            "engine_score.malformed_observation", repr(observation))
    engine = observation.get("engine")
    if not isinstance(engine, str) or not engine.strip():
        raise EngineScoreError(
            "engine_score.malformed_observation", f"engine={engine!r}")
    routing_class = observation.get("routing_class")
    return {
        "mission_id": str(observation.get("mission_id") or ""),
        "engine": engine.strip(),
        "routing_class": routing_class,
        "macro_class": macro_class_of(routing_class),
        "weight": recency_weight(observation.get("observed_at"), now=now),
        "readings": {
            name: reader(observation)
            for name, reader, _normalize in _COMPONENT_TABLE
        },
    }


def _cell(macro_class: str, engine: str, members: Sequence[Mapping]) -> dict:
    components: dict[str, dict] = {}
    for name, _reader, normalize in _COMPONENT_TABLE:
        evidenced = [item for item in members
                     if item["readings"][name] is not None]
        weight = math.fsum(item["weight"] for item in evidenced)
        if not evidenced or weight <= 0.0:
            continue
        mean = math.fsum(
            item["weight"] * item["readings"][name] for item in evidenced
        ) / weight
        components[name] = {
            "value": _round(normalize(mean)),
            "observed_mean": _round(mean),
            "mission_count": len(evidenced),
            "effective_weight": _round(weight),
        }
    contributing = [name for name in COMPONENTS if name in components]
    weight_total = math.fsum(COMPONENT_WEIGHTS[name] for name in contributing)
    raw_score = None if not contributing else math.fsum(
        COMPONENT_WEIGHTS[name] * components[name]["value"]
        for name in contributing) / weight_total
    effective_weight = math.fsum(item["weight"] for item in members)
    return {
        "macro_class": macro_class,
        "engine": engine,
        "mission_count": len(members),
        "effective_weight": _round(effective_weight),
        "components": components,
        "contributing_components": contributing,
        "missing_components": [name for name in COMPONENTS
                               if name not in components],
        "routing_classes": sorted({
            str(item["routing_class"]) for item in members}),
        "_raw": raw_score,
        "_weight": effective_weight if contributing else 0.0,
    }


def _pool_mean(cells: Iterable[Mapping]) -> float | None:
    evidenced = [cell for cell in cells if cell["_raw"] is not None]
    weight = math.fsum(cell["_weight"] for cell in evidenced)
    if not evidenced:
        return None
    if weight <= 0.0:
        return math.fsum(cell["_raw"] for cell in evidenced) / len(evidenced)
    return math.fsum(
        cell["_weight"] * cell["_raw"] for cell in evidenced) / weight


def _finish_row(cell: Mapping, pool_mean: float | None) -> dict:
    row = {key: value for key, value in cell.items()
           if not key.startswith("_")}
    raw_score = cell["_raw"]
    weight = cell["_weight"]
    if raw_score is None or pool_mean is None:
        return {
            **row,
            "status": "no_evidence",
            "evidence": (
                "no mission recorded for this engine in this macro-class"
                if not cell["mission_count"] else
                "recorded missions carry no scored component here"),
            "raw_score": None,
            "pool_mean": _round(pool_mean) if pool_mean is not None else None,
            "shrunk_score": None,
            "score": None,
        }
    shrunk = ((weight * raw_score + SHRINKAGE_PRIOR_WEIGHT * pool_mean)
              / (weight + SHRINKAGE_PRIOR_WEIGHT))
    return {
        **row,
        "status": "scored",
        "evidence": "recency-weighted components, shrunk toward the pool",
        "raw_score": _round(raw_score),
        "pool_mean": _round(pool_mean),
        "shrunk_score": _round(shrunk),
        "score": _round(shrunk),
    }


# -- the graph joiner -----------------------------------------------------


def build_score_table(
    graph: Graph, mission_rows: Sequence[Mapping], *, now: object,
) -> dict:
    """Derive observations from the graph, then score them."""
    return score_from_observations(
        observations_from_graph(graph, mission_rows), now=now)


def observations_from_graph(
    graph: Graph, mission_rows: Sequence[Mapping],
) -> list[dict]:
    """One observation per mission whose class, engine, and time are known.

    Reuses the recorded classification (``classification_of``) and the
    recorded failure/retry accounting (``advisory_analytics``). A mission
    whose routing class is not in the macro-class map is a real refusal,
    not a silent drop.
    """
    receipts = all_receipts_by_run(graph)
    collected: list[tuple[dict, MissionBundle, datetime]] = []
    event_rows: list[dict] = []
    for row in sorted(mission_rows,
                      key=lambda item: str(item.get("mission_id") or "")):
        mission_id = str(row.get("mission_id") or "")
        try:
            bundle = collect_mission_bundle(
                graph, mission_id, receipts_by_run=receipts)
        except GraphError:
            continue
        observed_at = (parse_timestamp(row.get("updated_at"))
                       or parse_timestamp(bundle.mission.created_at))
        if observed_at is None:
            continue
        rows_for_mission = _transition_rows(mission_id, bundle)
        event_rows.extend(rows_for_mission)
        collected.append((
            _mission_observation(row, bundle, rows_for_mission, observed_at),
            bundle, observed_at))
    attributions = _attribution_counts(collected, event_rows)
    observations = []
    for observation, bundle, _observed_at in collected:
        observation["post_merge_attributions"] = attributions.get(
            bundle.mission.id)
        observations.append(observation)
    return observations


def _mission_observation(
    row: Mapping, bundle: MissionBundle, transition_rows: Sequence[Mapping],
    observed_at: datetime,
) -> dict:
    payload = bundle.mission.payload
    state = str(row.get("state") or payload.get("state") or "").upper()
    economics = retry_economics(transition_rows)
    episodes = int(economics["episode_count"])
    settled = state in (
        SUCCESS_STATES | KNOWN_NON_SUCCESS_STATES | UNSETTLED_STATES)
    refusals, growth = _structural_readings(bundle)
    return {
        "mission_id": bundle.mission.id,
        "engine": str(payload.get("engine") or "unknown"),
        "routing_class": classification_of(payload)["class"],
        "observed_at": observed_at,
        "first_pass": (
            state in SUCCESS_STATES and episodes == 0) if settled else None,
        "review_real_findings": _review_findings(bundle),
        "ratchet_refusals": refusals,
        "near_clone_growth": growth,
        "candidates": len(bundle.runs) or None,
        "operator_corrective_replies": (
            sum(int(cell["n"]) for cell in economics["cells"]
                if str(cell["action"]).endswith("(command)"))
            if transition_rows else None),
    }


def _transition_rows(mission_id: str, bundle: MissionBundle) -> list[dict]:
    """The mission's workflow transitions in the row shape
    ``advisory_analytics`` reads."""
    rows = []
    for node in bundle.events:
        payload = node.payload
        if payload.get("kind") != "workflow.transition":
            continue
        rows.append({
            "epoch": 0, "event_id": node.id, "mission_id": mission_id,
            "event_kind": "workflow.transition",
            "state": payload.get("state"), "trigger": payload.get("trigger"),
            "created_at": str(node.created_at), "payload_json": payload,
        })
    return rows


def _review_findings(bundle: MissionBundle) -> int | None:
    """Blockers raised by binding, non-infrastructure reviews.

    A shadow verdict decided nothing and an infrastructure failure is not
    the engine's output quality, so neither is evidence here. A mission
    with no binding substantive review has no reading at all — which is
    not the same as a clean one.
    """
    findings = 0
    observed = False
    for run in bundle.runs:
        for review in run.reviews:
            payload = review.payload
            if is_shadow_review(payload) or review_is_infrastructure(payload):
                continue
            observed = True
            if payload.get("approve"):
                continue
            blockers = payload.get("blockers")
            findings += (len(blockers) if isinstance(blockers, list)
                         and blockers else 1)
    return findings if observed else None


def _structural_readings(
    bundle: MissionBundle,
) -> tuple[int | None, int | None]:
    """Structure-ratchet refusals and near-clone growth attempts.

    Read out of the mission's recorded verification Evidence with the same
    pattern the gate-red classifier uses, so a ratchet refusal counts here
    exactly when Brain would call it an unpaid toll.
    """
    if not bundle.runs:
        return None, None
    refusals = growth = 0
    for run in bundle.runs:
        for evidence in run.evidence:
            text = json.dumps(evidence.payload, sort_keys=True, default=str)
            for _subject, measure, _movement in (
                    RATCHET_MEASURE_RE.findall(text)):
                if measure.lower() == "near_clone_lines":
                    growth += 1
                else:
                    refusals += 1
    return refusals, growth


def _attribution_counts(
    collected: Sequence[tuple[Mapping, MissionBundle, datetime]],
    event_rows: Sequence[Mapping],
) -> dict[str, int | None]:
    """Later failure episodes that name a mission's own commits.

    A gate red or a fix mission whose blocked text quotes the commit this
    mission landed is post-merge attribution. A mission with no recorded
    commit has no reading, because absence of a citation would be an
    artifact of the missing sha rather than clean work.
    """
    episodes = failure_episodes(event_rows)
    counts: dict[str, int | None] = {}
    for _observation, bundle, observed_at in collected:
        commits = _mission_commits(bundle)
        if not commits:
            counts[bundle.mission.id] = None
            continue
        counts[bundle.mission.id] = sum(
            1 for episode in episodes
            if _cites(episode, bundle.mission.id, commits, observed_at))
    return counts


def _cites(
    episode: Mapping, mission_id: str, commits: frozenset[str],
    observed_at: datetime,
) -> bool:
    if str(episode.get("mission_id") or "") == mission_id:
        return False
    at = parse_timestamp(episode.get("at"))
    if at is not None and at <= observed_at:
        return False
    blocked = str(episode.get("blocked") or "")
    return any(commit in blocked for commit in commits)


_COMMIT_FIELDS = ("sha", "commit", "merge_commit_sha", "head_commit")


def _mission_commits(bundle: MissionBundle) -> frozenset[str]:
    commits: set[str] = set()
    payloads = [node.payload for node in bundle.receipts]
    payloads.extend(node.payload for run in bundle.runs
                    for node in run.pull_requests)
    for payload in payloads:
        for field in _COMMIT_FIELDS:
            value = payload.get(field)
            if isinstance(value, str) and len(value.strip()) >= 7:
                commits.add(value.strip())
    return frozenset(commits)


# -- helpers --------------------------------------------------------------


def _count(observation: Mapping, field: str) -> float | None:
    value = observation.get(field)
    if value is None:
        return None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        raise EngineScoreError(
            "engine_score.malformed_observation", f"{field}={value!r}")
    return float(value)


def _moment(value: object, field: str) -> datetime:
    if isinstance(value, datetime):
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
                else value.astimezone(timezone.utc))
    parsed = parse_timestamp(value)
    if parsed is None:
        raise EngineScoreError(
            "engine_score.malformed_observation", f"{field}={value!r}")
    return parsed


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _round(value: float) -> float:
    return round(float(value), _PRECISION)


def main(argv: Sequence[str] | None = None) -> int:
    """Print the canonical score table for the live graph."""
    del argv
    now = datetime.now(timezone.utc)
    graph_db = state_root() / "graph.sqlite3"
    from .storage.runtime import selected_config
    from .report_graph import open_report_graph
    if not graph_db.is_file() and selected_config(state_root()) is None:
        print(canonical_json(score_from_observations((), now=now)))
        return 0
    with open_report_graph(graph_db) as graph:
        rows = canonical_mission_rows(graph, tolerate_missing=True)
        table = build_score_table(graph, rows, now=now)
    print(canonical_json(table))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
