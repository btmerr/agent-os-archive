"""Why a verification command failed, from its recorded output alone.

One explicit rule table sorts each failed command into one category:

- ``platform``: Agent OS refused or blocked the check before it tested the
  change (candidate identity, hard-link or ignored-content refusals,
  sandbox denials in the verification copy, ``dependency.*`` errors).
- ``environment``: the network, a provider quota, or a missing tool.
- ``candidate``: any other non-zero exit. This is the default.
- ``unknown``: the command recorded no output.

Rules run in table order and the first match wins. The classifier is
deterministic and uses no model. Output shown to a reader is a bounded,
redacted tail of the tails already recorded on the verification Evidence;
this module never opens a run's output files.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from .flight_recorder import redact
from .runner.remote import redact_secret_material

TAIL_LINES = 40
PLATFORM, ENVIRONMENT, CANDIDATE, UNKNOWN = "platform", "environment", "candidate", "unknown"
PRIORITY = (PLATFORM, ENVIRONMENT, CANDIDATE, UNKNOWN)

# (category, reason, pattern). Order matters: specific refusals come first.
RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (category, reason, re.compile(pattern, re.IGNORECASE)) for category, reason, pattern in (
        (PLATFORM, "candidate has a hard-link alias", r"hard-link alias"),
        (PLATFORM, "candidate has ignored content outside HEAD",
         r"ignored content outside exact HEAD"),
        (PLATFORM, "candidate identity could not be bound",
         r"cannot (?:bind original|validate) candidate identity"),
        (PLATFORM, "sandbox denied an operation in the verification copy",
         r"(?:EPERM|operation not permitted)[^\n]*/verification/scratch-"),
        (PLATFORM, "verification containment was unavailable",
         r"verification containment unavailable|verification profile compilation failed"),
        (PLATFORM, "dependency preparation failed", r"\bdependency\.[a-z_]+"),
        (ENVIRONMENT, "network fetch failed",
         r"\bERROR\s+fetch failed|ERR_PNPM_[A-Z_]*FETCH|\bE(?:NOTFOUND|CONNREFUSED|CONNRESET"
         r"|TIMEDOUT|AI_AGAIN)\b|could not resolve host|temporary failure in name resolution"
         r"|network is unreachable"),
        (ENVIRONMENT, "provider usage limit reached",
         r"usage limit|spending limit|quota[_ ](?:exceeded|exhausted)|insufficient[_ ]quota"
         r"|rate[_ -]limit(?:ed)?\b|too many requests"),
        (ENVIRONMENT, "a required tool is missing",
         r"command not found|cannot resolve or attest|\bnot found in PATH\b"),
    ))

NEXT_STEPS = {
    PLATFORM: ("Agent OS stopped the check before it tested the change. Fix Agent OS, then "
               "retest the retained candidate; retry must produce fresh verification and "
               "review evidence."),
    ENVIRONMENT: ("The check could not use a network, provider, or tool it needs. Retry later "
                  "or run the Build on another engine."),
    CANDIDATE: ("This exact candidate already failed its verification commands. Repair the "
                "retained candidate or create a corrected specification before retrying "
                "the same checks."),
    UNKNOWN: ("The failed check recorded no output. Inspect the run's verification log before "
              "choosing a recovery."),
}


def _failed(observation: Mapping[str, Any]) -> bool:
    code = observation.get("exit_code")
    return observation.get("timed_out") is True or (isinstance(code, int) and code != 0)


def _text(observation: Mapping[str, Any]) -> str:
    receipt = observation.get("receipt")
    result = receipt.get("result") if isinstance(receipt, Mapping) else None
    error = result.get("receipt_error") if isinstance(result, Mapping) else None
    return "\n".join(str(part) for part in (
        observation.get("stderr_tail"), observation.get("stdout_tail"), error) if part)


def classify(observation: Mapping[str, Any]) -> tuple[str, str]:
    """The category and short reason for one failed command observation."""
    text = _text(observation)
    if not text.strip():
        return UNKNOWN, "no output recorded"
    if observation.get("exit_code") == 127:
        return ENVIRONMENT, "a required tool is missing"
    for category, reason, pattern in RULES:
        if pattern.search(text):
            return category, reason
    return CANDIDATE, "the check reported a failure"


def tail(text: object, lines: int = TAIL_LINES) -> str:
    """The last ``lines`` lines of recorded output, with secrets redacted."""
    kept = str(text or "").rstrip("\n").splitlines()[-lines:]
    return redact_secret_material(redact("\n".join(kept)))


def diagnose(observations: object) -> dict[str, Any]:
    """Every failed command with its category, plus one summary and next step."""
    failures = []
    for item in observations if isinstance(observations, list) else ():
        if not isinstance(item, Mapping) or not _failed(item):
            continue
        category, reason = classify(item)
        failures.append({
            "argv": [str(part) for part in item.get("argv") or []],
            "exit_code": item.get("exit_code"), "timed_out": item.get("timed_out") is True,
            "category": category, "reason": reason,
            "output": [{"stream": stream, "tail": tail(item.get(f"{stream}_tail"))}
                       for stream in ("stderr", "stdout") if str(item.get(f"{stream}_tail") or "").strip()],
        })
    lead = min(failures, key=lambda item: PRIORITY.index(item["category"]), default=None)
    category, reason = (lead["category"], lead["reason"]) if lead else (
        UNKNOWN, "no failed command was recorded")
    return {"category": category, "summary": f"Verification failed: {category} ({reason})",
            "next_step": NEXT_STEPS[category], "failures": failures}
