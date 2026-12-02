"""Agent OS terminal cockpit — pure logic, transport, and entry point.

This module is intentionally importable with the standard library plus the
core project dependencies only. The Textual widgets live in
``agentos.tui_app``, which is imported lazily by :func:`main` so that
``agentos tui`` degrades to a clean install hint when the granted optional
dependency (``textual``, see docs/DEPENDENCY_POLICY.md) is absent.

All decision logic the widgets render — connection resolution, the state
vocabulary, row projections, and action eligibility — lives here as pure
functions so the test suite covers it without a terminal or the dependency.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .paths import state_root

TAILNET_BASE = "https://agentos-core.example.ts.net"
AGENT_PREFIX = "/api/agent/v1/"
DEFAULT_ACTOR = "brian"
INSTALL_HINT = (
    "agentos tui needs the granted optional dependency 'textual'.\n"
    "Install it with: python3 -m pip install --user 'textual>=1.0'"
)


def resolve_base(explicit: str | None = None, environ=None) -> str:
    """Connection target: flag, then AGENTOS_TUI_BASE, then the tailnet."""
    env = os.environ if environ is None else environ
    base = explicit or env.get("AGENTOS_TUI_BASE") or TAILNET_BASE
    return base.rstrip("/")


def resolve_token(explicit: str | None = None, environ=None,
                  root: Path | None = None) -> str:
    """Bearer token: flag, then AGENTOS_AGENT_TOKEN, then the state root.

    The same resolution order every other agent-API client in the repo uses
    (tools/housekeeping.py, tools/mcpcall.py).
    """
    env = os.environ if environ is None else environ
    if explicit:
        return explicit.strip()
    from_env = env.get("AGENTOS_AGENT_TOKEN", "").strip()
    if from_env:
        return from_env
    token_file = (root if root is not None else state_root()) / "agent-token"
    try:
        return token_file.read_text().strip()
    except OSError:
        return ""


# -- State vocabulary ------------------------------------------------------
# Semantic roles per the Work/Builds direction (design authority 1.1.0):
# indigo = commitment/progress/ready-to-review, sage = finished truth only,
# amber = real Needs-you attention only (never derived from raw state alone),
# red = failure, dim = stopped/resting/unknown. Raw lifecycle tokens remain
# the row labels until the shared Build projection reaches the agent API —
# deliberately NOT a second mapping table (see the TUI alignment handoff).

STATE_STYLES: dict[str, tuple[str, str, str]] = {
    "DRAFT": ("●", "Draft", "dim"),
    "PLANNING": ("●", "Planning", "progress"),
    "SPEC_READY": ("■", "Approval needed", "progress"),
    "APPROVED": ("●", "Approved", "progress"),
    "QUEUED": ("●", "Queued", "dim"),
    "RUNNING": ("●", "Running", "progress"),
    "VERIFYING": ("●", "Verifying", "progress"),
    "REVIEWING": ("●", "Reviewing", "progress"),
    "WAITING": ("●", "Waiting", "dim"),
    "DRAFT_READY": ("◆", "Ready to review", "ready"),
    "MERGED": ("✓", "Finished", "finished"),
    "DONE": ("✓", "Finished", "finished"),
    "ALREADY_SATISFIED": ("✓", "Already satisfied", "finished"),
    "SUPERSEDED": ("●", "Superseded", "dim"),
    "CANCELLED": ("■", "Stopped", "dim"),
    "FAILED": ("✕", "Couldn't finish", "failed"),
    "RECOVERY_REQUIRED": ("✕", "Recovery choice", "failed"),
    "RECOMPOSE_BLOCKED": ("✕", "Reverify blocked", "failed"),
}

# Settled states live in History; actionable ones stay on Builds/Needs you.
HISTORY_STATES = frozenset({"MERGED", "DONE", "SUPERSEDED", "CANCELLED",
                            "FAILED"})
# Raw states that put a Build in the Needs-you tab. Presence here feeds the
# TAB only — the attention COUNT comes exclusively from open Decisions.
NEEDS_YOU_STATES = frozenset({"SPEC_READY", "RECOVERY_REQUIRED"})


def state_style(displayed: str | None) -> tuple[str, str, str]:
    """(glyph, token, css_class) for any displayed state — never crashes.

    Unknown, blank, or schema-invalid input renders neutral/dim and can
    never fall through to a finished or ready appearance.
    """
    raw = (displayed or "").upper()
    if raw in STATE_STYLES:
        return STATE_STYLES[raw]
    if not raw:
        return ("·", "Unknown", "dim")
    token = raw.replace("_", " ").capitalize()[:16]
    return ("·", token, "dim")


def is_history(mission: dict) -> bool:
    return str(mission.get("displayed_state") or "").upper() in HISTORY_STATES


def is_needs_you(mission: dict) -> bool:
    return (str(mission.get("displayed_state") or "").upper()
            in NEEDS_YOU_STATES)


def repo_name(root: str | None) -> str:
    return (root or "").rstrip("/").rsplit("/", 1)[-1] or "—"


def age_label(iso: str | None, now: datetime | None = None) -> str:
    """Coarse relative age; a raw ISO stamp never reaches the operator."""
    if not iso:
        return "—"
    try:
        then = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "—"
    current = now or datetime.now(timezone.utc)
    seconds = max(0, int((current - then).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def mission_row(mission: dict) -> tuple[str, str, str, str, str]:
    """One mission summary row: (state, goal, repo, engine, age)."""
    glyph, token, _ = state_style(mission.get("displayed_state"))
    goal = " ".join(str(mission.get("goal") or "").split())
    if len(goal) > 72:
        goal = goal[:71] + "…"
    return (
        f"{glyph} {token}",
        goal or "—",
        repo_name((mission.get("repository") or {}).get("root")),
        str(mission.get("engine") or "—"),
        age_label(mission.get("updated_at")),
    )


def decision_row(decision: dict) -> tuple[str, str, str]:
    title = " ".join(str(decision.get("title") or "").split())
    if len(title) > 64:
        title = title[:63] + "…"
    return (
        f"■ {title or 'Decision'}",
        " ".join(str(decision.get("mission_goal") or "").split())[:48] or "—",
        str(decision.get("age_label") or "—"),
    )


# Recovery retries the TUI may offer. Decision-oriented hint values
# (close_out / continue / replan) and anything else stay off this list.
_RETRY_ACTIONS = {
    "retry_run": ("Retry run", "retry-run"),
    "retry_pipeline": ("Resume pipeline", "retry-pipeline"),
    "retry_delivery": ("Retry delivery", "retry-delivery"),
}


def eligible_actions(detail: dict) -> list[dict]:
    """Truthful mission actions only (the iOS contract rules).

    Never fabricate an action the server did not make possible: approve needs
    the digest binding present, retries follow recovery_hint.recommended_action
    against a fixed allowlist, WAITING routes the operator to the blocking
    decision.
    """
    displayed = str(detail.get("displayed_state")
                    or detail.get("state") or "").upper()
    mission = detail.get("mission") or {}
    repository = (detail.get("repository") or mission.get("repository") or {})
    digest = detail.get("mission_digest") or mission.get("mission_digest")
    base_commit = repository.get("base_commit")
    actions: list[dict] = []
    if displayed == "SPEC_READY" and digest and base_commit:
        actions.append({
            "key": "a", "label": "Approve exact plan",
            "endpoint": f"missions/{detail.get('mission_id')}/approve",
            "body": {"digest": digest, "base_commit": base_commit,
                     "actor": DEFAULT_ACTOR},
            "confirm": True,
        })
    if displayed in ("FAILED", "RECOVERY_REQUIRED"):
        hint = detail.get("recovery_hint")
        recommended = (hint.get("recommended_action")
                       if isinstance(hint, dict) else None)
        retry = _RETRY_ACTIONS.get(recommended)
        if retry:
            label, slug = retry
            actions.append({
                "key": "r", "label": label,
                "endpoint": f"missions/{detail.get('mission_id')}/{slug}",
                "body": {}, "confirm": True,
            })
    if displayed == "WAITING":
        actions.append({"key": "d", "label": "Review decision",
                        "endpoint": None, "body": None, "confirm": False})
    if displayed in ("RUNNING", "VERIFYING", "REVIEWING", "APPROVED",
                     "SPEC_READY", "WAITING"):
        actions.append({
            "key": "x", "label": "Stop this Build",
            "endpoint": f"missions/{detail.get('mission_id')}/cancel",
            "body": {"reason": "stopped by owner from the terminal"},
            "confirm": True,
        })
    return actions


def burn_summary(burn: dict | None) -> str:
    """One status-bar line from GET /burn: last-5h cost per engine."""
    engines = (burn or {}).get("engines") or {}
    parts = []
    for name in sorted(engines):
        window = engines[name].get("last_5_hours") or {}
        cost = window.get("observed_cost_usd")
        tokens = window.get("observed_tokens")
        if cost:
            parts.append(f"{name} ${cost:.2f}")
        elif tokens:
            parts.append(f"{name} {tokens // 1000}k tok")
    return " · ".join(parts) if parts else "burn 5h: quiet"


def event_cursor(envelope: dict, previous: str | None) -> str | None:
    """Continuation cursor for the events long-poll (exclusive semantics)."""
    pagination = (envelope or {}).get("pagination") or {}
    return pagination.get("next_cursor") or previous


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def synthesize_cursor(now_ms: int) -> str:
    """A ULID lower bound for "events after now".

    An omitted `since` replays history from the oldest event; the
    established client pattern (the iOS store) is a synthesized ULID clock
    cursor: the 48-bit millisecond timestamp in Crockford base32 plus a
    zeroed random tail, which lexically precedes every real ULID minted at
    or after that millisecond.
    """
    stamp = ""
    value = now_ms
    for _ in range(10):
        stamp = _CROCKFORD[value & 0x1F] + stamp
        value >>= 5
    return stamp + "0" * 16


def backlog_row(idea: dict) -> tuple[str, str, str, str]:
    """(text, repo, age, idea_id) from a graph Idea node."""
    payload = idea.get("payload") or {}
    text = " ".join(str(payload.get("text") or idea.get("text") or "").split())
    if len(text) > 72:
        text = text[:71] + "…"
    return (
        text or "—",
        repo_name(payload.get("repository_root") or idea.get("repo_root")),
        age_label(idea.get("created_at")),
        str(idea.get("id") or idea.get("idea_id") or ""),
    )


class APIError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


class AgentAPI:
    """Thin async client over the agent API (httpx is a core project dep)."""

    def __init__(self, base: str, token: str):
        self.base = base.rstrip("/")
        self.token = token
        self._client = None

    def _ensure(self):
        import httpx
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base + AGENT_PREFIX,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=None,
            )
        return self._client

    async def get(self, path: str, **params):
        return await self._request("GET", path, params=params or None)

    async def get_product(self, path: str, **params):
        return await self._request(
            "GET", f"{self.base}/api/v1/{path.lstrip('/')}",
            params=params or None)

    async def post(self, path: str, body: dict | None = None):
        return await self._request("POST", path, body=body or {})

    async def _request(self, method: str, path: str, *, params=None,
                       body=None):
        import httpx
        client = self._ensure()
        try:
            response = await client.request(
                method, path, params=params,
                json=body if method == "POST" else None)
        except httpx.HTTPError as error:
            raise APIError("network", str(error)) from error
        if response.status_code >= 400:
            try:
                payload = response.json()
                raise APIError(str(payload.get("error") or response.status_code),
                               str(payload.get("detail") or ""))
            except (ValueError, KeyError):
                raise APIError(str(response.status_code),
                               response.text[:200]) from None
        try:
            return response.json()
        except ValueError as error:
            raise APIError("bad_json", str(error)) from error

    async def aclose(self):
        if self._client is not None:
            await self._client.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agentos tui",
        description="Terminal cockpit for Agent OS over the agent API.")
    parser.add_argument("--base", default=None,
                        help=f"API base URL (default: $AGENTOS_TUI_BASE or "
                             f"{TAILNET_BASE})")
    parser.add_argument("--token", default=None,
                        help="bearer token (default: $AGENTOS_AGENT_TOKEN or "
                             "<state-root>/agent-token)")
    args = parser.parse_args(argv)
    base = resolve_base(args.base)
    token = resolve_token(args.token)
    if not token:
        print("no agent token found: pass --token, set AGENTOS_AGENT_TOKEN, "
              "or place it at <state-root>/agent-token")
        return 1
    try:
        from .tui_app import AgentOSApp
    except ImportError as error:
        if "textual" in str(error):
            print(INSTALL_HINT)
            return 1
        raise
    app = AgentOSApp(AgentAPI(base, token))
    app.run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
