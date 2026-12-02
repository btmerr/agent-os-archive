"""Read-only review measurements with explicit coverage.

Decision payloads may carry ``review_assessment`` entries named ``correct``,
``critical``, ``missed`` and ``stale``. Each is ``{value: bool, evidence: str}``;
an absent assessment or empty evidence pointer is unknown. Criticality and
missed-item outcome need separate evidence. Nothing here records assessments.
Existing agentos withdrawal Answers also prove stale approvals when their
reason is ``authority_replaced`` or ``mission_missing``. An ordinary approval
does not prove freshness, and age never proves staleness or criticality.

The rolling window includes both endpoints. Decision creation selects the
cohort; owner.effort ``at`` selects active minutes. Effort is per Mission,
once, using only recorded review/approval minutes. All cohort Decisions on
that Mission must have the same known correctness; mixed correctness or
non-unique Mission attribution is unknown. This is a Mission measurement,
not an allocation of Mission effort to individual cards.

Population includes unassessed units; denominator includes measured eligible
units. Known ineligible units are excluded_count (noncritical items or
incorrect Missions). Coverage includes those exclusions. A rate is unknown
if any population member is unknown, or the denominator is zero.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping

from .attention import TIER_BLOCKED, TIER_FYI, TIER_NEEDS_YOU
from .owner_effort import KIND, MAX_MINUTES
from .storage.read_batch import batch, prefetch_neighbors
from .usage import parse_timestamp


def _assessment(node, field):
    assessment = node.payload.get("review_assessment")
    item = assessment.get(field) if isinstance(assessment, Mapping) else None
    if (isinstance(item, Mapping) and type(item.get("value")) is bool
            and isinstance(item.get("evidence"), str) and item["evidence"].strip()):
        return item["value"]
    return None


def _timestamp(value):
    parsed = parse_timestamp(value)
    return parsed.timestamp() if parsed else None


def _metric(definition, window, unit="fraction"):
    return {"population": 0, "population_definition": definition, "numerator": 0,
            "denominator": 0, "unknown_count": 0, "excluded_count": 0,
            "window": window, "unit": unit}


def _count(metric, value, *, excluded=False):
    metric["population"] += 1
    if value is None:
        metric["unknown_count"] += 1
    elif excluded:
        metric["excluded_count"] += 1
    else:
        metric["denominator"] += 1
        metric["numerator"] += value


def _finish(metric):
    population, denominator = metric["population"], metric["denominator"]
    metric["coverage"] = ((population - metric["unknown_count"]) / population
                          if population else None)
    metric["rate"] = (metric["numerator"] / denominator
                      if denominator and not metric["unknown_count"] else None)
    return metric


def _stale(graph, decision, now):
    recorded = _assessment(decision, "stale")
    withdrawals = {node.id: node for _, node in graph.neighbors(
        decision.id, edge_type="answers", direction="in") if node.type == "Answer"}
    for answer in withdrawals.values():
        at = _timestamp(answer.created_at)
        if (at is not None and at <= now and answer.payload.get("choice") == "withdrawn"
                and answer.payload.get("approver") == "agentos"
                and answer.payload.get("reason") in {"authority_replaced", "mission_missing"}):
            return None if recorded is False else True
    return recorded


def _minutes(graph, mission, start, end):
    events = {node.id: node for _, node in graph.neighbors(
        mission.id, edge_type="derived_from", direction="in")
        if node.type == "Event" and node.payload.get("kind") == KIND
        and node.payload.get("category") in {"review", "approval"}}
    total, recorded = 0, False
    for event in events.values():
        at = _timestamp(event.payload.get("at"))
        if at is None:
            return None
        if not start <= at <= end:
            continue
        targets = {node.id for _, node in graph.neighbors(
            event.id, edge_type="derived_from", direction="out")}
        minutes = event.payload.get("minutes")
        if (targets != {mission.id} or event.payload.get("mission_id") != mission.id
                or type(minutes) is not int or not 1 <= minutes <= MAX_MINUTES):
            return None
        total += minutes
        recorded = True
    return total if recorded else None


def _effort(graph, decisions, window):
    metric = _metric("Distinct Missions decided by cohort cards; each unattributable card is an unknown unit",
                     window, "recorded_active_minutes_per_correct_mission")
    metric["granularity"] = "Mission"
    metric["categories"] = ["review", "approval"]
    missions, ambiguous = defaultdict(dict), set()
    prefetch_neighbors(graph, decisions, "decides", directions=("out",))
    for decision in decisions:
        targets = {node.id: node for _, node in graph.neighbors(
            decision.id, edge_type="decides", direction="out")}
        if len(targets) != 1 or next(iter(targets.values())).type != "Mission":
            _count(metric, None)
            ambiguous.update(targets)
            continue
        mission = next(iter(targets.values()))
        missions[mission.id][decision.id] = decision
    mission_nodes = [graph.get(mission_id) for mission_id in missions]
    prefetch_neighbors(graph, mission_nodes, "derived_from", directions=("in",))
    events = {node.id: node for mission in mission_nodes for _, node in graph.neighbors(
        mission.id, edge_type="derived_from", direction="in")
        if node.type == "Event" and node.payload.get("kind") == KIND}
    prefetch_neighbors(graph, list(events.values()), "derived_from", directions=("out",))
    for mission_id, cards in missions.items():
        correctness = {_assessment(card, "correct") for card in cards.values()}
        dated = all(_timestamp(card.created_at) is not None for card in cards.values())
        minutes = _minutes(graph, graph.get(mission_id), window["start"], window["end"])
        if (mission_id in ambiguous or not dated or None in correctness
                or len(correctness) != 1 or minutes is None):
            _count(metric, None)
        else:
            _count(metric, minutes, excluded=correctness == {False})
    return _finish(metric)


def _backlog(rows, now):
    metric = _metric("Distinct unresolved cards in the supplied open queue; human review is BLOCKED or NEEDS-YOU",
                     {"kind": "snapshot", "at": now,
                      "definition": "All open cards as supplied at load time, regardless of age"})
    cards = defaultdict(list)
    for index, row in enumerate(rows):
        cards[row.get("decision_id") or ("unidentified", index)].append(row)
    for duplicates in cards.values():
        tiers = {row.get("consequence") for row in duplicates}
        if len(tiers) != 1 or not tiers <= {TIER_BLOCKED, TIER_NEEDS_YOU, TIER_FYI}:
            _count(metric, None)
        else:
            _count(metric, next(iter(tiers)) != TIER_FYI)
    return _finish(metric)


def calculate(graph, decisions, rows, *, now, window_days=7):
    """Measure supplied window candidates and open rows without changing either.

    ``decisions`` includes cards at/after the lower bound and undated cards;
    callers can stop their newest-first scan once it crosses that bound.
    Duplicate node/edge identities never multiply observations. Undated cards
    remain unknown; future cards are excluded. ``rows`` is the complete open
    queue, including old cards, rather than a page or the rolling cohort.
    """
    start = now - window_days * 86400
    window = {"kind": "rolling", "days": window_days, "start": start, "end": now,
              "bounds": "inclusive",
              "definition": "Decision created_at and effort at in [start, end]; undated cards are unknown"}
    cards = {node.id: node for node in decisions
             if _timestamp(node.created_at) is None or start <= _timestamp(node.created_at) <= now}
    missed = _metric("Cohort cards; denominator is assessed critical cards with assessed missed outcomes", window)
    stale = _metric("Cohort Mission approval cards offering approve; denominator is assessed approvals", window)
    with batch(graph):
        prefetch_neighbors(graph, cards.values(), "answers", directions=("in",))
        for card in cards.values():
            dated = _timestamp(card.created_at) is not None
            critical = _assessment(card, "critical") if dated else None
            value = _assessment(card, "missed") if critical is True else critical
            _count(missed, value, excluded=critical is False)
            if card.payload.get("kind") in (None, "mission_approval") and "approve" in card.payload.get("options", []):
                _count(stale, _stale(graph, card, now) if dated else None)
        effort = _effort(graph, list(cards.values()), window)
    return {"correct_decision_active_minutes": effort, "missed_critical_items": _finish(missed),
            "stale_approvals": _finish(stale), "review_backlog": _backlog(rows, now)}
