"""Typed, output-free engine-capacity observations from terminal CLI facts.

Provider output is untrusted data.  This module applies a small allowlist of
capacity signatures to bounded text and returns only normalized facts; it
never returns, persists, interpolates, or executes the matched text.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
import math
import re
import time
from typing import Iterable, Mapping


# --------------------------------------------------------------------------
# Versioned engine-signal envelope
#
# Every canary or quota observation carries this envelope so a later report
# can tell engine deterioration apart from probe or observation drift. The
# envelope is descriptive metadata only: nothing here selects, weights,
# admits, or quarantines an engine.
#
# The vocabulary lives here, the innermost module, because every quota
# observation is classified here — including the ones recorded by execution,
# Oracle, and overseer paths that never import engine_health.
# --------------------------------------------------------------------------
ENGINE_SIGNAL_SCHEMA_VERSION = "engine-signal.v1"
SIGNAL_CLASS_CANARY = "engine_canary"
SIGNAL_CLASS_QUOTA = "engine_quota"
SIGNAL_CLASSES = frozenset({SIGNAL_CLASS_CANARY, SIGNAL_CLASS_QUOTA})
# Placement is the observation site, never a routing fact. Local and remote
# observations are separate populations and never share one rate.
SIGNAL_PLACEMENT_LOCAL = "local_process"
SIGNAL_PLACEMENT_REMOTE = "remote_contained"
SIGNAL_PLACEMENTS = frozenset({SIGNAL_PLACEMENT_LOCAL, SIGNAL_PLACEMENT_REMOTE})
# Bump a probe version whenever the probe's prompt, argv, parser, or pass
# contract changes: windows across a bump are explicitly incomparable.
CANARY_PROBE_VERSION = "engine-canary-probe.v1"
QUOTA_PROBE_VERSION = "engine-quota-probe.v1"
SIGNAL_ELIGIBILITY_RULES = "engine-signal-eligibility.v1"
SIGNAL_OPPORTUNITY_CONTRACT = "one-observation-per-attempt.v1"
SIGNAL_OUTCOME_NOMINAL = "nominal"
SIGNAL_OUTCOME_ADVERSE = "adverse"
SIGNAL_OUTCOME_NOT_OBSERVED = "not_observed"
SIGNAL_OUTCOMES = frozenset({
    SIGNAL_OUTCOME_NOMINAL, SIGNAL_OUTCOME_ADVERSE,
    SIGNAL_OUTCOME_NOT_OBSERVED,
})
FAILURE_NONE = "none"
FAILURE_AUTH = "auth"
CODEX_AUTH_ERRORS = ("workspace routing discovery unauthorized (401)", "refresh_token_reused")
FAILURE_QUOTA = "quota"
FAILURE_EXECUTABLE_MISSING = "executable_missing"
FAILURE_TRANSPORT = "transport"
FAILURE_SCHEMA = "schema"
FAILURE_CANDIDATE = "candidate"
FAILURE_UNKNOWN = "unknown"
# Ordered, mutually exclusive taxonomy. Each adverse observation lands in
# exactly one bucket, so a reported adverse total always equals the sum of
# its taxonomy counts.
SIGNAL_FAILURE_TAXONOMY = (
    FAILURE_AUTH, FAILURE_QUOTA, FAILURE_EXECUTABLE_MISSING,
    FAILURE_TRANSPORT, FAILURE_SCHEMA, FAILURE_CANDIDATE, FAILURE_UNKNOWN,
)
SIGNAL_FAILURE_CATEGORIES = frozenset({FAILURE_NONE, *SIGNAL_FAILURE_TAXONOMY})


def build_engine_signal(
    *,
    signal_class: str,
    engine: str,
    probe_version: str,
    placement: str,
    observed_at: float,
    outcome: str,
    failure_category: str = FAILURE_NONE,
    eligible: bool = True,
    eligibility_reason: str = "probe_eligible",
    expected_observations: int = 1,
    opportunity_complete: bool = True,
    eligibility_rules: str = SIGNAL_ELIGIBILITY_RULES,
    opportunity_contract: str = SIGNAL_OPPORTUNITY_CONTRACT,
) -> dict[str, object]:
    """One versioned, closed-vocabulary engine-signal envelope."""
    engine_id = str(engine).strip().lower()
    if not engine_id:
        raise ValueError("engine signal requires an engine")
    if signal_class not in SIGNAL_CLASSES:
        raise ValueError(f"unknown engine signal class: {signal_class}")
    if placement not in SIGNAL_PLACEMENTS:
        raise ValueError(f"unknown engine signal placement: {placement}")
    if outcome not in SIGNAL_OUTCOMES:
        raise ValueError(f"unknown engine signal outcome: {outcome}")
    if failure_category not in SIGNAL_FAILURE_CATEGORIES:
        raise ValueError(
            f"unknown engine signal failure category: {failure_category}")
    adverse = outcome == SIGNAL_OUTCOME_ADVERSE
    if adverse and failure_category == FAILURE_NONE:
        raise ValueError("an adverse engine signal needs a failure category")
    if not adverse and failure_category != FAILURE_NONE:
        raise ValueError(
            "only an adverse engine signal carries a failure category")
    probe = str(probe_version).strip()
    rules = str(eligibility_rules).strip()
    contract = str(opportunity_contract).strip()
    if not probe or not rules or not contract:
        raise ValueError(
            "engine signal requires probe version, eligibility rules, and an "
            "observation-opportunity contract")
    at = float(observed_at)
    if not math.isfinite(at) or at < 0:
        raise ValueError("engine signal observed_at must be finite and nonnegative")
    expected = int(expected_observations)
    if expected < 0:
        raise ValueError("engine signal expected_observations must be >= 0")
    return {
        "schema_version": ENGINE_SIGNAL_SCHEMA_VERSION,
        "signal_class": signal_class,
        "engine": engine_id,
        "probe_version": probe,
        "placement": placement,
        "observed_at": at,
        "outcome": outcome,
        "failure_category": failure_category,
        "eligibility": {
            "rules": rules,
            "eligible": bool(eligible),
            "reason": str(eligibility_reason).strip() or "unspecified",
        },
        "opportunity": {
            "contract": contract,
            "expected_observations": expected,
            "complete": bool(opportunity_complete),
        },
    }


def validate_engine_signal(value: object) -> dict[str, object]:
    """Re-validate a stored envelope, rebuilding it through one contract."""
    if not isinstance(value, Mapping):
        raise ValueError("engine signal must be a mapping")
    if value.get("schema_version") != ENGINE_SIGNAL_SCHEMA_VERSION:
        raise ValueError("unknown engine signal schema version")
    eligibility = value.get("eligibility")
    opportunity = value.get("opportunity")
    if not isinstance(eligibility, Mapping) or not isinstance(
            opportunity, Mapping):
        raise ValueError("engine signal requires eligibility and opportunity")
    if type(eligibility.get("eligible")) is not bool:
        raise ValueError("engine signal eligibility must be Boolean")
    if type(opportunity.get("complete")) is not bool:
        raise ValueError("engine signal opportunity completeness must be Boolean")
    return build_engine_signal(
        signal_class=str(value.get("signal_class") or ""),
        engine=str(value.get("engine") or ""),
        probe_version=str(value.get("probe_version") or ""),
        placement=str(value.get("placement") or ""),
        observed_at=value.get("observed_at"),
        outcome=str(value.get("outcome") or ""),
        failure_category=str(value.get("failure_category") or FAILURE_NONE),
        eligible=eligibility["eligible"],
        eligibility_reason=str(eligibility.get("reason") or "unspecified"),
        expected_observations=opportunity.get("expected_observations"),
        opportunity_complete=opportunity["complete"],
        eligibility_rules=str(eligibility.get("rules") or ""),
        opportunity_contract=str(opportunity.get("contract") or ""),
    )


QUOTA_STATES = frozenset({"available", "exhausted", "cooldown"})
QUOTA_FAMILIES = frozenset({
    "terminal_success", "http_429", "rate_limit", "quota_exhausted",
    "usage_exhausted", "cooldown_hint",
})
QUOTA_SOURCES = frozenset({
    "canary.terminal", "canary.stderr", "canary.adapter_error",
    "execution.terminal", "execution.stderr", "execution.adapter_error",
})

# No observation remains current forever.  Failure-specific windows are
# deliberately shorter, so a provider message can park admission temporarily
# without becoming recovery policy or a permanent circuit breaker.
QUOTA_MAX_AGE_SECONDS = 24 * 60 * 60
QUOTA_EXHAUSTED_SECONDS = 60 * 60
QUOTA_DEFAULT_COOLDOWN_SECONDS = 5 * 60
QUOTA_MIN_COOLDOWN_SECONDS = 30
QUOTA_MAX_COOLDOWN_SECONDS = 60 * 60
QUOTA_TEXT_TAIL_CHARS = 8 * 1024
QUOTA_ERROR_FIELD_CHARS = 1024
QUOTA_MAX_ERROR_FIELDS = 8


_HTTP_429 = re.compile(
    r"(?i)(?:\bhttp(?:\s+status)?\s*[:=]?\s*429\b|"
    r"\b(?:status|code)(?:\s+code)?[\"']?\s*[:=]\s*429\b|"
    r"\b429\s+(?:too\s+many\s+requests|rate[_ -]?limit(?:ed)?)\b)"
)
_RATE_LIMIT = re.compile(
    r"(?i)\b(?:rate[_ -]?limit(?:ed|ing)?(?:[_ -]?(?:exceeded|reached|error))?"
    r"|too[_ -]+many[_ -]+requests)\b"
)
_QUOTA_EXHAUSTED = re.compile(
    r"(?i)\b(?:insufficient[_ -]?quota|quota[_ -]?exceeded|"
    r"quota[_ -]?exhausted|quota\s+has\s+been\s+(?:exceeded|exhausted)|"
    r"exceeded\s+(?:your|the)(?:\s+current)?\s+quota|resource_exhausted)\b"
)
_USAGE_EXHAUSTED = re.compile(
    r"(?i)\b(?:usage[_ -]?(?:limit|cap)[_ -]?(?:exceeded|reached)|"
    r"usage\s+(?:limit|cap)\s+has\s+been\s+(?:exceeded|reached)|"
    r"hit\s+(?:your|the)\s+usage\s+(?:limit|cap)|"
    r"your\s+workspace\s+has\s+reached\s+its\s+monthly\s+spending\s+limit|"
    # codex CLI's ChatGPT-plan usage-limit wording, pinned explicitly so it
    # keeps matching even if the generic "hit ... usage limit" alternative
    # above is ever narrowed.
    r"you(?:'|’)?ve\s+hit\s+your\s+usage\s+limit|"
    r"(?:weekly|daily|monthly)\s+(?:usage\s+)?limit\s+(?:exceeded|reached)|"
    r"(?:usage|spending)\s+(?:limit|cap)\s+(?:exceeded|reached)|"
    # Claude's paid-model refusal (2026-10-30, claude-fable-5-1).
    r"out\s+of\s+usage\s+credits|model[_ -]requires[_ -]usage[_ -]credits)\b"
)
_COOLDOWN_HINT = re.compile(
    r"(?i)\b(?:retry[_ -]?after|try\s+again\s+in|cooldown(?:[_ -]?period)?|"
    r"(?:reset|resets|available\s+again)\s+in|"
    r"temporarily\s+rate[_ -]?limited)\b"
)
_RETRY_DURATION = re.compile(
    r"(?i)\b(?:retry[_ -]?after|try\s+again\s+in|cooldown(?:[_ -]?for)?|"
    r"reset(?:s)?\s+in|available\s+again\s+in)"
    r"\s*[:=]?\s*(\d{1,6})(?:\.\d+)?\s*"
    r"(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b"
)
_RETRY_AFTER_SECONDS = re.compile(
    r"(?i)\bretry[_ -]?after\s*[:=]\s*(\d{1,6})(?:\.\d+)?\b"
)
# A provider-stated wall-clock reset time (ISO-8601), distinct from the
# relative durations _RETRY_DURATION/_RETRY_AFTER_SECONDS parse above.
_RESET_TIMESTAMP = re.compile(
    r"(?i)\b(?:resets?|available\s+again|try\s+again)(?:[_ ]at)?\s*[:=]?\s*"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)
# The codex CLI states resets in human wording — "try again at Aug 7th,
# 2026 10:36 PM" (the 2026-08-03 incident message verbatim) — not
# ISO-8601. Month name, ordinal day, year, optional 12-hour time.
_RESET_TIMESTAMP_HUMAN = re.compile(
    r"(?i)\b(?:resets?|available\s+again|try\s+again)(?:\s+at)?\s*[:=]?\s*"
    r"([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})"
    r"(?:\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*([AaPp])\.?[Mm]\.?)?"
)


@dataclass(frozen=True)
class EngineQuotaObservation:
    """A projection- and persistence-safe capacity fact."""

    engine: str
    state: str
    observed_at: float
    source: str
    family: str
    expires_at: float
    cooldown_until: float | None = None
    max_age_seconds: int = QUOTA_MAX_AGE_SECONDS
    placement: str = SIGNAL_PLACEMENT_LOCAL

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "engine": self.engine,
            "state": self.state,
            "observed_at": self.observed_at,
            "source": self.source,
            "family": self.family,
            "expires_at": self.expires_at,
            "max_age_seconds": self.max_age_seconds,
            "signal": quota_signal(
                engine=self.engine, state=self.state,
                observed_at=self.observed_at, placement=self.placement),
        }
        if self.cooldown_until is not None:
            out["cooldown_until"] = self.cooldown_until
        return out


def quota_signal(
    *, engine: str, state: str, observed_at: float,
    placement: str = SIGNAL_PLACEMENT_LOCAL,
) -> dict[str, object]:
    """The signal envelope for one capacity state. Exhaustion is adverse."""
    if state not in QUOTA_STATES:
        raise ValueError(f"unknown engine quota state: {state}")
    adverse = state != "available"
    return build_engine_signal(
        signal_class=SIGNAL_CLASS_QUOTA, engine=engine,
        probe_version=QUOTA_PROBE_VERSION, placement=placement,
        observed_at=observed_at,
        outcome=SIGNAL_OUTCOME_ADVERSE if adverse else SIGNAL_OUTCOME_NOMINAL,
        failure_category=FAILURE_QUOTA if adverse else FAILURE_NONE,
        eligibility_reason="capacity_observable",
    )


def _bounded_tail(value: object, limit: int) -> str:
    text = value if isinstance(value, str) else str(value or "")
    return text[-limit:]


def _bounded_error_fields(values: Iterable[object] | None) -> list[str]:
    if values is None:
        return []
    return [
        _bounded_tail(value, QUOTA_ERROR_FIELD_CHARS)
        for value in islice(iter(values), QUOTA_MAX_ERROR_FIELDS)
    ]


def _retry_seconds(text: str) -> int | None:
    match = _RETRY_DURATION.search(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).casefold()
        multiplier = 3600 if unit.startswith("h") else (
            60 if unit.startswith("m") else 1)
        value = amount * multiplier
    else:
        match = _RETRY_AFTER_SECONDS.search(text)
        if not match:
            return None
        value = int(match.group(1))
    return max(
        QUOTA_MIN_COOLDOWN_SECONDS,
        min(QUOTA_MAX_COOLDOWN_SECONDS, value),
    )


def _provider_reset_at(text: str) -> float | None:
    """The absolute epoch a provider explicitly stated it resets at, if any."""
    match = _RESET_TIMESTAMP.search(text)
    if match:
        try:
            parsed = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    match = _RESET_TIMESTAMP_HUMAN.search(text)
    if not match:
        return None
    month_name, day, year, hour, minute, ampm = match.groups()
    try:
        month = datetime.strptime(month_name[:3].title(), "%b").month
    except ValueError:
        return None
    hour_value = int(hour) if hour else 0
    if ampm:
        hour_value = hour_value % 12 + (12 if ampm.lower() == "p" else 0)
    try:
        parsed = datetime(int(year), month, int(day), hour_value,
                          int(minute) if minute else 0)
    except ValueError:
        return None
    # Naive human wording comes from a CLI rendering the user's LOCAL
    # wall clock; astimezone() on the naive value attaches that zone.
    return parsed.astimezone().timestamp()


def _family(text: str) -> str | None:
    # Exhaustion is more specific than the rate-limit prose providers often
    # append to it, so precedence is deterministic across adapters.
    if _QUOTA_EXHAUSTED.search(text):
        return "quota_exhausted"
    if _USAGE_EXHAUSTED.search(text):
        return "usage_exhausted"
    if _HTTP_429.search(text):
        return "http_429"
    if _RATE_LIMIT.search(text):
        return "rate_limit"
    if _COOLDOWN_HINT.search(text):
        return "cooldown_hint"
    return None


def classify_engine_quota(
    engine: str,
    *,
    succeeded: bool,
    exit_code: int | None,
    stderr_tail: object = "",
    error_fields: Iterable[object] | None = None,
    observed_at: float | None = None,
    source: str,
    placement: str = SIGNAL_PLACEMENT_LOCAL,
) -> dict[str, object] | None:
    """Classify one terminal CLI result without retaining provider text.

    ``source`` names the trusted boundary (``canary`` or ``execution``).
    ``placement`` names the observation site (local process or remote
    contained probe) and keeps the two populations separable in reports.
    A successful terminal result records availability.  A failed result only
    records evidence when an allowlisted capacity family matches; ordinary
    failures therefore leave the latest capacity observation untouched.
    """
    boundary = str(source).strip().lower()
    if boundary not in {"canary", "execution"}:
        raise ValueError("engine quota source must be canary or execution")
    clock = time.time() if observed_at is None else float(observed_at)
    if not math.isfinite(clock) or clock < 0:
        raise ValueError("engine quota observed_at must be finite and nonnegative")
    engine_id = str(engine).strip().lower()
    if not engine_id:
        raise ValueError("engine quota observation requires an engine")
    site = str(placement).strip().lower()
    if site not in SIGNAL_PLACEMENTS:
        raise ValueError(f"unknown engine quota placement: {placement}")

    if succeeded:
        return EngineQuotaObservation(
            engine=engine_id,
            state="available",
            observed_at=clock,
            source=f"{boundary}.terminal",
            family="terminal_success",
            expires_at=clock + QUOTA_MAX_AGE_SECONDS,
            placement=site,
        ).to_dict()

    # The exit status is an observed input even though signature matching is
    # decisive.  ``None`` covers adapter/supervisor failures whose parsed error
    # field is still an authoritative terminal observation.
    if exit_code is not None:
        try:
            int(exit_code)
        except (TypeError, ValueError):
            return None
    candidates = [
        (f"{boundary}.stderr", _bounded_tail(
            stderr_tail, QUOTA_TEXT_TAIL_CHARS)),
    ]
    candidates.extend(
        (f"{boundary}.adapter_error", value)
        for value in _bounded_error_fields(error_fields)
    )
    match: tuple[str, str, str] | None = None
    for candidate_source, text in candidates:
        family = _family(text)
        if family is not None:
            match = (candidate_source, family, text)
            break
    if match is None:
        return None

    matched_source, family, matched_text = match
    retry = _retry_seconds(matched_text)
    if family in {"quota_exhausted", "usage_exhausted"}:
        state = "exhausted"
        duration = retry or QUOTA_EXHAUSTED_SECONDS
    else:
        state = "cooldown"
        duration = retry or QUOTA_DEFAULT_COOLDOWN_SECONDS
    provider_reset_at = _provider_reset_at(matched_text)
    if provider_reset_at is not None and provider_reset_at > clock:
        # An explicit provider-stated reset time is more precise than our
        # conservative default window; still bounded by QUOTA_MAX_AGE_SECONDS
        # so it can never become a permanent circuit breaker (see module
        # docstring) even when a provider states a far-future reset.
        until = min(provider_reset_at, clock + QUOTA_MAX_AGE_SECONDS)
    else:
        duration = min(duration, QUOTA_MAX_COOLDOWN_SECONDS)
        until = clock + duration
    return EngineQuotaObservation(
        engine=engine_id,
        state=state,
        observed_at=clock,
        source=matched_source,
        family=family,
        expires_at=min(clock + QUOTA_MAX_AGE_SECONDS, until),
        cooldown_until=until,
        placement=site,
    ).to_dict()


# Compatibility-friendly short name for trusted callers and focused tests.
classify_quota = classify_engine_quota
