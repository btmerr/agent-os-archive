"""Shared token-usage parsing for engine adapters.

One canonical home for the usage-dict parsing that kimi, muse, and grok
previously carried as per-adapter copies. Adapters stay isolated in how
they *stream* events; how a usage dict becomes token numbers is one
contract, defined here.
"""

from __future__ import annotations


def numbers(value: object) -> int:
    """Recursive sum of every int in a nested dict; bools count as 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, dict):
        return sum(numbers(item) for item in value.values())
    return 0


def int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_totals(usage: dict) -> tuple[int | None, int | None, int | None]:
    """Parse one usage dict into (tokens, input_tokens, output_tokens).

    ``total_tokens`` is authoritative when present as an int (even 0 — a
    genuine zero-token turn stays a valid observation). Otherwise, an
    input/output split is preferred when either side parses; the token total
    is then derived from whichever side(s) are present. Failing both, the
    generic numeric sum over the dict is the documented aggregate fallback
    for shapes this parser does not otherwise recognize. Returns
    (None, None, None) when nothing numeric could be read at all.
    """
    total = int_or_none(usage.get("total_tokens"))
    input_tokens = int_or_none(usage.get("input_tokens"))
    output_tokens = int_or_none(usage.get("output_tokens"))
    if total is not None:
        return total, input_tokens, output_tokens
    if input_tokens is not None or output_tokens is not None:
        derived = (input_tokens or 0) + (output_tokens or 0)
        return derived, input_tokens, output_tokens
    fallback = numbers(usage)
    if fallback:
        return fallback, None, None
    return None, None, None


_CACHE_READ_KEYS = (
    "cached_input_tokens", "cache_read_input_tokens", "cached_tokens",
    "prompt_cache_hit_tokens",
)


def cache_read_tokens(usage: dict) -> int | None:
    """Provider-variant prompt-cache read count, or None when unreported.

    Providers name the field differently (OpenAI: cached_input_tokens or
    prompt_tokens_details.cached_tokens; Anthropic: cache_read_input_tokens;
    Moonshot: cached_tokens). Absence stays None — a record must never
    invent a zero the provider did not report.
    """
    for key in _CACHE_READ_KEYS:
        value = int_or_none(usage.get(key))
        if value is not None:
            return value
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        return int_or_none(details.get("cached_tokens"))
    return None
