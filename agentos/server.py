# vendored-in-spirit: agent-os agent_os/cockpit.py transport security —
# loopback bind, double-submit CSRF, Tailscale proxy identity check — over a
# new single-path controller. The old controller's guided/decision-artifact/
# goal-session sprawl is deliberately absent: one workflow only.
"""The web control surface.

Queries are provably read-only: GET handlers never call anything that
advances a mission. A background driver thread (not requests) polls RUNNING
missions; slow oracle turns run as background jobs the UI polls by id.
"""

from __future__ import annotations

import functools
import json
import hashlib
import os
import socket
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import threading
import time
import traceback
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

# Snapshot, retention, and scheduler behavior lives in agentos.backup; these
# re-exports preserve the server-facing names existing callers patch/import.
from .backup import (
    BACKUP_INTERVAL_SECONDS,
    BACKUP_RETAIN,
    BackupScheduler,
    start_backup_scheduler,
    completed_backups,
    create_backup,
)
from .governance_http import install as install_auth, options as auth_options
from .cooccurrence import schedule_rebuild, shutdown_rebuild
from .doctor import diagnose, shallow_diagnose, _github_quota, _legacy_engine_auth
from .engine_health import build_engine_capability_table, cached_auth_table
from .mission_queries import raw_node as _raw_node
from .graph import GraphError, Node, SCHEMA_VERSION
from .github_app import (
    GitHubAppError, GitHubWebhookReceiver, MAX_WEBHOOK_BYTES,
    WEBHOOK_SECRET_ENV, verify_webhook_signature, webhook_header_refusal,
)
from .idempotency import canonical_request_digest
from .mission import MissionError, engine_mix_request
from .ids import utc_now
from .oracle.jobs import Jobs, PERMANENTLY_INVALID_ERRORS
from .oracle.transport import OracleError
from .errors import lost_race_as_conflict
from . import attention, brain_autopilot, brain_delegation, brain_trust, delegations, portfolio, system_health
from . import policy as policy_api, result_acceptance, build_delivery, worker as worker_plane
from . import handoff_summary, owner_effort, progress_activity, questions, review_queue, review_threads
from . import code_swap, follow_through, incidents, project_plan, push, tool_interrupt_http
from .limit_policy import body_length
from .policy import (
    ERR_SAFETY_CEILING,
    ERR_SAFETY_FLOOR,
    ERR_TRANSACTION_FAILED,
    PolicyError,
)
from .policy_requeue import requeue, with_requeued
from .principals import (
    FULL_SCOPE, READ_ONLY_SCOPE, Principal, PrincipalError, PrincipalStore,
)
from .pulse import pulse_snapshot
from .trust_view import get_trust_json, get_trust_page
from .service import MissionPageError, MissionService, ServiceError
from .service import retry_advance_preparation, still_observed
from .roles import RolePresetError
from .push import PushRegistrationError, register_device
from . import __version__
from .runner.fly_exec import fly_housekeeping
from .gate_reissue import refresh_stale_specs
from . import stale_owner_cards
from .storage.db_cost import daily_check as database_cost_check
from .storage.pipeline_choice_service import reclaim_settled_redelivery_worktrees, retrying
from .nightly_gate import maybe_run as nightly_full_gate
from .cost_guard_nightly import maybe_run as nightly_cost_guard
from .main_auto_revert import maybe_run as nightly_auto_revert
from .runner.remote import diagnose_hosts
from .repositories import RepositoryError, RepositoryRegistry
from .brain_product import (
    BRAIN_STATUS_CACHE_SECONDS, BRAIN_THREAD_PAGE, _brain_thread_query_or_400,
    brain_status, brain_thread_query, combined_error,
)
from .brain_driver import BrainDriver, after_owner_message, prepare_operator_driver
from .brain_plane import ORIGIN_ENV, remote_last, request_wake
from .heap_report import HeapMonitor, apply_gc_posture, known_cache_sizes
from .build_product import BuildProduct, BuildProductError
from .library_product import LibraryProduct, LibraryProductError
from .library_materials import get_materials
from .findability_http import routes as findability_routes
from .review_http import routes as review_routes
from .library_review_http import get_reviews, post_review
from .work_product import WorkProduct, WorkProductError
from .visual_history import VisualHistory, VisualHistoryError

WEB_ROOT = Path(__file__).parent / "web"
CSRF_COOKIE = "agentos_csrf"
CSRF_HEADER = "X-Agentos-Csrf"
TS_LOGIN_HEADER = "Tailscale-User-Login"
AGENT_API_PREFIX = "/api/agent/v1"
AGENT_TOKEN_ENV = "AGENTOS_AGENT_TOKEN"
EVENT_LONG_POLL_SECONDS = 25.0
# Concurrent /events long-pollers admitted into the wait loop. Excess callers
# get an immediate empty batch (legal for clients) instead of parking a thread.
EVENT_LONG_POLL_MAX_CONCURRENT = 32
# Per-connection read/write deadline. Long-poll wait is sleep-based (no socket
# I/O), so this bound does not cut short idle pollers; it only bounds stalled
# peer reads/writes, including webhook body intake.
SOCKET_TIMEOUT_SECONDS = 30.0
# Self-contained cockpit CSP: first-party only. 'unsafe-inline' is required
# for settings.html/brain.html which ship inline <script> and <style>.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS = (
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
)
COCKPIT_CHANGE_WAIT_MAX_SECONDS = 25.0
COCKPIT_RESOURCES = (
    "director", "jobs", "backlog", "conversations", "decisions",
    "missions", "activity", "fleet",
)
BUILD_COMMIT_ENV = "AGENTOS_BUILD_COMMIT"
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
# Written by containers/core/Dockerfile from a clean checkout; read only when git is absent.
IMAGE_BUILD_STAMP = "build-stamp.json"
# Public process identity, not a credential. A restart invalidates an in-flight probe.
_SERVED_INSTANCE_ID = secrets.token_hex(16)

# Admission counter for /events long-poll waiters (process-wide).
_event_long_poll_active = 0
_event_long_poll_lock = threading.Lock()


def _try_enter_event_long_poll() -> bool:
    """Admit one long-poll waiter if under the configured bound."""
    global _event_long_poll_active
    with _event_long_poll_lock:
        if _event_long_poll_active >= EVENT_LONG_POLL_MAX_CONCURRENT:
            return False
        _event_long_poll_active += 1
        return True


def _leave_event_long_poll() -> None:
    global _event_long_poll_active
    with _event_long_poll_lock:
        if _event_long_poll_active > 0:
            _event_long_poll_active -= 1


def _safe_external_href(value: object) -> str:
    """Allowlist http(s) absolute URLs for external anchors.

    Rejects non-http schemes (javascript:, data:, file:, …), scheme-relative
    URLs, and relative paths. Callers that render external anchors must use
    this (or an equivalent client allowlist) and always emit
    rel="noopener noreferrer".
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    if not parts.netloc:
        return ""
    # Rebuild from parsed parts so whitespace/control noise cannot slip through.
    return parts.geturl()


def _get_work_page(request, _service, _parsed, _match) -> None:
    request._send_file("work.html", "text/html; charset=utf-8")


def _get_cockpit_page(request, _service, _parsed, _match) -> None:
    request._send_file("index.html", "text/html; charset=utf-8")


def _get_settings_page(request, _service, _parsed, _match) -> None:
    request._send_file("settings.html", "text/html; charset=utf-8")


def _get_status_page(request, _service, _parsed, _match) -> None:
    request._send_file("status.html", "text/html; charset=utf-8")


def _get_pulse_page(request, _service, _parsed, _match) -> None:
    request._send_file("pulse.html", "text/html; charset=utf-8")


def _get_pulse_snapshot(request, service, _parsed, _match) -> None:
    request._send_json(pulse_snapshot(service.state_root))


def _worker_driver_health(heartbeat, now):
    tick = heartbeat.get("driver_last_tick_at")
    return {
        "driver_tick_age_seconds": round(now - tick) if tick is not None else None,
        "active_build_count": heartbeat.get("active_build_count") if tick is not None else None,
    }


def _get_infra_status(request, service, _parsed, _match) -> None:
    """Health summary for /status: the independent watchdog's last tick
    (tools/infra_watchdog.py writes status.json) merged with deploy and
    worker state. File reads only — this endpoint must stay cheap."""
    state_root = Path(service.state_root)
    now = time.time()

    def read_json(path):
        try:
            with open(path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    watchdog = read_json(state_root / "infra-watchdog" / "status.json")
    deploy = read_json(state_root / "continuous-deploy.json") or {}
    heartbeat = read_json(state_root / "worker-heartbeat.json") or {}
    failed_candidate = deploy.get("failed_candidate") or None
    request._send_json({
        "watchdog": watchdog,
        "watchdog_age_seconds": (
            round(now - watchdog["at"]) if watchdog and "at" in watchdog
            else None),
        "deploy": {
            "deployed_commit": deploy.get("deployed_commit"),
            "failed_candidate": failed_candidate,
            "failed_age_seconds": (
                round(now - failed_candidate["failed_at"])
                if failed_candidate and "failed_at" in failed_candidate
                else None),
        },
        "worker": {
            "pid": heartbeat.get("pid"),
            "heartbeat_age_seconds": (
                round(now - heartbeat["at"]) if "at" in heartbeat else None),
            "verifying_reviewing": heartbeat.get("verifying_reviewing", []),
            **_worker_driver_health(heartbeat, now),
        },
        "incidents": incidents.open_incidents(state_root, now=now)[:20],
    })


def _get_monitors(request, service, _parsed, _match) -> None:
    """The four-question monitor audit for the Brain page: file reads plus
    two bounded graph reads (engine canaries, placement parks)."""
    from .monitor_registry import audit
    request._send_json(audit(service.state_root, graph=getattr(service, "graph", None)))


def _get_javascript(request, _service, parsed, _match) -> None:
    request._send_file(
        parsed.path.lstrip("/"), "text/javascript; charset=utf-8")


def _get_work_module(request, _service, parsed, _match) -> None:
    route = parsed.path
    if re.fullmatch(r"/work-[A-Za-z0-9-]+\.js", route):
        request._send_file(
            route.lstrip("/"), "text/javascript; charset=utf-8")


def _get_manifest(request, _service, _parsed, _match) -> None:
    request._send_file(
        "manifest.webmanifest", "application/manifest+json")


def _get_icon(request, _service, parsed, _match) -> None:
    request._send_file(parsed.path.lstrip("/"), "image/png")


def _get_stylesheet(request, _service, parsed, _match) -> None:
    request._send_file(
        parsed.path.lstrip("/"), "text/css; charset=utf-8")


def _get_font(request, _service, parsed, _match) -> None:
    request._send_file(parsed.path.lstrip("/"), "font/woff2")


def _get_force_graph(request, _service, _parsed, _match) -> None:
    request._send_file(
        "vendor/force-graph.min.js",
        "text/javascript; charset=utf-8",
        cache="public, max-age=31536000, immutable")


def _get_work_list(request, service, parsed, _match) -> None:
    from .storage.database import StorageError
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        request._send_json(WorkProduct(service).list(
            limit=(query.get("limit") or [None])[0],
            cursor=(query.get("cursor") or [None])[0]))
    except WorkProductError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail}, status=400)
    except StorageError as exc:
        if str(exc) == 'storage.work_projection_pending':
            return request._send_json({'error': 'work_refresh_pending'}, status=503)
        if str(exc) == 'storage.work_snapshot_invalid':
            return request._send_json({'error': 'work.cursor_invalid'}, status=400)
        raise


def _get_build_list(request, service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        request._send_json(BuildProduct(service).list(
            limit=(query.get("limit") or [None])[0],
            cursor=(query.get("cursor") or [None])[0]))
    except BuildProductError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail}, status=400)


def _get_library_knowledge(request, service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        request._send_json(LibraryProduct(service).list_knowledge(
            limit=(query.get("limit") or [None])[0],
            repo_root=(query.get("repo_root") or [None])[0]))
    except LibraryProductError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail}, status=400)


def _get_conversation_readiness(request, service, _parsed, match) -> None:
    """The readiness-correction record of one planning conversation, newest
    first: what blocked each proposal, what the correction turn was told,
    what the restore put back, and whether the result was accepted."""
    from .intent_trace import _conversation_revisions
    from .storage.node_reads import iter_select
    conversation_id = unquote(match.group(1))
    # Every reply publishes a new Conversation head that supersedes the old
    # one, and a correction records the head it corrected; the record is
    # read across the whole chain so the id a caller holds (the root, or
    # any head) finds all of it.
    conversation = service.graph.get(conversation_id)
    revisions = _conversation_revisions(service.graph, conversation) or []
    chain = [node.id for node in revisions] or [conversation_id]
    corrections = []
    for revision_id in chain:
        for node in iter_select(service.graph, "Event", payload={
                "kind": "oracle.readiness_correction", "conversation_id": revision_id}):
            payload = node.payload
            corrections.append({
                "event_id": node.id, "at": node.created_at, "engine": payload.get("engine"),
                "conversation_id": revision_id,
                "planning_job_id": payload.get("planning_job_id"),
                "blocking_check_ids": payload.get("blocking_check_ids"),
                "blocking": payload.get("blocking"),
                "corrective_reply": payload.get("corrective_reply"),
                "restored": payload.get("restored"), "accepted": payload.get("accepted"),
                "outcome": payload.get("outcome")})
    corrections.sort(key=lambda row: row["event_id"], reverse=True)
    request._send_json({"conversation_id": conversation_id, "chain": chain,
                        "corrections": corrections[:20]})


def _get_build_detail(request, service, _parsed, match) -> None:
    try:
        view = BuildProduct(service).get(unquote(match.group(1)))
        _resolve_build_source_work(service, view)
        request._send_json(view)
    except BuildProductError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail}, status=404)


def _resolve_build_source_work(service, view) -> None:
    """Use the same stable Work identity as the Work collection."""
    from .intent_trace import resolve_work_origin_idea, resolve_planning_conversation
    mission = service.graph.get(view["id"])
    if mission is None:
        return
    source = resolve_work_origin_idea(service.graph, mission)
    recorded = view.get("source_work") or {}
    if source is None and not recorded:
        source = resolve_planning_conversation(service.graph, mission)
    work_id = recorded.get("id")
    if source is not None:
        kind = "idea" if source.type == "Idea" else "conversation"
        work_id = f"{kind}-{source.id}"
    if work_id:
        try:
            work = WorkProduct(service).get(work_id)
        except WorkProductError as exc:
            if exc.code != "work.not_found":
                raise
            view["source_work"] = {**recorded, "id": work_id,
                                   "available": False, "href": None}
            return
        view["source_work"] = {
            **recorded,
            "id": work["work_id"],
            "title": work["title"],
        }


def _send_build_read(request, service, match, read) -> None:
    try:
        request._send_json(read(service, unquote(match.group(1))))
    except BuildProductError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail}, status=404)


def _get_build_explanation(request, service, _parsed, match) -> None:
    from .build_explanation import explain_build
    _send_build_read(request, service, match, explain_build)


def _get_build_authority(request, service, _parsed, match) -> None:
    _send_build_read(request, service, match, delegations.explain_authority)


def _get_work_detail(request, service, _parsed, match) -> None:
    try:
        request._send_json(
            WorkProduct(service).get(unquote(match.group(1))))
    except WorkProductError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail}, status=404)


def _visual_history_status(exc: VisualHistoryError) -> int:
    if exc.code in {
        "visual_history.work_not_found",
        "visual_history.version_not_found",
        "visual_history.artifact_not_found",
    }:
        return 404
    if exc.code in {
        "visual_history.not_code_restorable",
        "visual_history.source_unavailable",
        "visual_history.restore_already_recorded",
    }:
        return 409
    if exc.code in {
        "visual_history.restore_failed",
        "visual_history.artifact_corrupt",
    }:
        return 503
    return 400


def _get_visual_versions(request, service, _parsed, match) -> None:
    try:
        request._send_json(
            VisualHistory(service).list(unquote(match.group(1))))
    except VisualHistoryError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=_visual_history_status(exc))


def _get_visual_artifact(request, service, _parsed, match) -> None:
    try:
        body, mime_type = VisualHistory(service).artifact(match.group(1))
        request._send_blob(
            body, mime_type, cache="private, max-age=31536000, immutable")
    except VisualHistoryError as exc:
        request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=_visual_history_status(exc))


# Auth classes for the declarative GET table. Every GET still passes the
# shared identity gate in do_GET; "agent" adds bearer scope on top.
_AUTH_AGENT = "agent"
_AUTH_BROWSER = "browser"


def _route_deps(request):
    """Closure-bound helpers attached by make_handler onto the Handler class."""
    return type(request).route_deps


def _wake_brain(request) -> None:
    """Promptly re-sense after a successful external state mutation.

    Waking is a follow-up notification, not part of the mutation's authority.
    A runtime fault must not turn an approval or answer already recorded in the
    graph into an apparent request failure.
    """
    deps = _route_deps(request)
    try:
        if deps.brain_runtime is not None:
            deps.brain_runtime.wake_up()
    except Exception:
        traceback.print_exc()


def _owner_actor(request) -> str:
    """The person behind a browser route: bearer principal, else Tailscale
    identity, else the loopback owner. A body ``actor`` never counts."""
    return str(getattr(_post_ctx(request), "bearer_actor", None)
               or getattr(request, '_native_browser_actor', None)
               or _route_deps(request).ts_identity or "brian")


def _queue_idea(request, service, body, actor: str) -> dict:
    result = service.queue_idea(
        str(body.get("text", "")),
        _route_deps(request).canonical_repo_root(body.get("repo_root", "")),
        actor, tags=body.get("tags"),
        # Only a request that records requirements passes them on.
        **({"requirements": body["requirements"]} if body.get("requirements") is not None else {}))
    _wake_brain(request)
    return result


def _create_work(request, service, body, actor: str) -> dict:
    result = WorkProduct(service).create(
        text=body.get("text"),
        repo_root=_route_deps(request).canonical_repo_root(
            body.get("repo_root")),
        actor=actor, tags=body.get("tags"))
    _wake_brain(request)
    return result


def _get_agent_missions(request, service, parsed, _match) -> None:
    deps = _route_deps(request)
    query = parse_qs(parsed.query, keep_blank_values=True)
    projection = (query.get("projection") or ["default"])[0]
    fields = (query.get("fields") or [None])[0]
    if fields not in (None, "summary"):
        raise MissionPageError(
            "mission_page.fields_invalid",
            "fields must be summary")
    page = service.mission_summary_page
    if projection == "execution":
        page = service.mission_execution_page
    elif projection not in ("default", "compact"):
        raise MissionPageError(
            "mission_page.projection_invalid",
            "projection must be default, compact, or execution")
    result = page(
        limit=(query.get("limit") or [None])[0],
        cursor=(query.get("cursor") or [None])[0],
        repository_root=deps.canonical_repo_root(
            (query.get("repo_root") or [""])[0]) or None)
    request._send_json(
        lean_mission_page(result) if fields == "summary"
        else compact_mission_page(result)
        if projection == "compact" else result)


def _get_roles(request, service, _parsed, _match) -> None:
    request._send_json(service.role_presets())


def _get_engine_mix(request, service, _parsed, _match) -> None:
    request._send_json(service.engine_mix_options())


def _get_agent_evidence_pack(request, service, _parsed, match) -> None:
    request._send_json(service.evidence_pack(match.group(1)))


def _get_agent_replay(request, service, _parsed, match) -> None:
    request._send_json(service.replay(match.group(1)))


def _get_agent_project(request, service, _parsed, match) -> None:
    """One project's progress; the Agent API route and its browser twin."""
    try:
        request._send_json(service.project_progress(unquote(match.group(1))))
    except ServiceError as exc:
        if exc.code != "project.not_found":
            raise
        # The same 404 on both routes; a browser route would otherwise read 500.
        request._send_json({"error": "not_found", "detail": str(exc.detail)[:1000],
                            "service_code": exc.code}, status=404)


def _get_agent_stream(request, service, parsed, match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    request._send_json(service.run_stream(
        match.group(1), limit=_int_param(query, "limit", 40)))


def _get_agent_mission(request, service, parsed, match) -> None:
    mode = parse_qs(parsed.query, keep_blank_values=True).get("view", ["full"])[0]
    if mode not in ("summary", "full"):
        return request._agent_error(400, "invalid_view", "view must be summary or full")
    detail = (request._agent_mission(match.group(1)) if mode == "full"
              else service.mission_status(match.group(1)))
    request._send_json(detail)


def _get_scoreboard(request, service, _parsed, _match) -> None:
    from .storage.database import StorageError
    try:
        report = service.scoreboard()
    except StorageError as exc:
        if str(exc) != 'storage.scoreboard_pending':
            raise
        return request._send_json({'error': 'scoreboard_pending', 'detail': exc.observation.get('state'),
                                   'observation': exc.observation}, status=503)
    request._send_json(report)


def _get_agent_impact(request, service, _parsed, match) -> None:
    from .impact import artifact_impact
    request._send_json(artifact_impact(service.graph, match.group(1)))


def _get_agent_diff(request, service, parsed, match) -> None:
    from .impact import artifact_diff
    query = parse_qs(parsed.query, keep_blank_values=True)
    against = (query.get("against") or [""])[0]
    if not against or service.graph.get(against) is None:
        return request._agent_error(
            400, "invalid_against",
            "against must name an existing artifact node")
    request._send_json(artifact_diff(
        service.graph, match.group(1), against))


def _get_agent_decisions(request, _service, _parsed, _match) -> None:
    request._send_json(request._agent_decisions())


def _get_agent_decision_packet(request, service, _parsed, match) -> None:
    """Roadmap E10: the risk packet beside one open decision."""
    from .decision_packet import build_packet
    decision_id = unquote(match.group(1))
    row = next((row for row in service.open_decisions() if row.get("decision_id") == decision_id), None)
    if row is None:
        return request._send_json({"error": "decision_detail_unavailable",
                                   "detail": "Decision is missing or no longer open."}, status=404)
    request._send_json(build_packet(service.graph, row))


def _get_ratification_grants(request, service, _parsed, _match) -> None:
    request._send_json({"grants": brain_trust.ratification_grants(service.graph)})


def _get_delegations(request, service, _parsed, _match) -> None:
    request._send_json(delegations.listing(service))


def _get_questions(request, service, parsed, _match) -> None:
    """Every open question, stamped as the viewer's own answer route would
    treat it: the channel that route records and whether it admits writes."""
    if parsed.path.startswith(AGENT_API_PREFIX + "/"):
        principal = request._agent_principal
        channel = brain_delegation.owner_channel_for(principal)
        writable = principal is not None and principal.scope == FULL_SCOPE
    else:
        channel, writable = _browser_answer_channel(request), _browser_writable(request)
    request._send_json(questions.listing(service, channel=channel, writable=writable))


def _browser_answer_channel(request) -> str | None:
    """The channel a browser-route answer records: the owner's browser, or
    nothing for the Brain's own browser identity or a non-owner principal."""
    return None if getattr(request, '_native_browser_owner', True) is False else brain_delegation.OWNER_CHANNEL


def _browser_writable(request) -> bool:
    """Whether a browser-route answer would be admitted: a bearer principal
    needs full scope, as browser_request_identity asks."""
    if not request.headers.get("Authorization"):
        return True
    return request._agent_auth(required_scope=FULL_SCOPE)[1] is None


def _get_agent_backlog(request, service, _parsed, _match) -> None:
    request._send_json(service.raw_queued_ideas())


def _get_jobs_list(request, _service, _parsed, _match) -> None:
    request._send_json(_route_deps(request).job_views())


def _get_agent_job(request, _service, parsed, match) -> None:
    deps = _route_deps(request)
    from .storage.job_http import detail, JobCursorError
    try:
        job = deps.job_view(detail(deps.jobs, match.group(1), parsed.query))
    except JobCursorError as exc:
        return request._send_json({"error": exc.code}, status=400)
    if job:
        request._send_json(job)
    else:
        request._agent_error(404, "planning.job_not_found", match.group(1))


def _get_agent_memories(request, service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    request._send_json(service.raw_memories(
        repo_root=(query.get("repo_root") or [""])[0] or None,
        limit=_int_param(query, "limit", 100)))


def _get_doctor(request, service, _parsed, _match) -> None:
    request._send_json(agent_doctor_projection(service))


def _get_agent_burn(request, service, _parsed, _match) -> None:
    from .storage.usage_observation import send_burn
    send_burn(request, service.graph)


def _get_policy(request, service, _parsed, _match) -> None:
    request._send_json(policy_projection(service))


def _disabled_brain_status(*, mode: str | None = None,
                           error: str | None = None) -> dict:
    """One role-shaped disabled contract for every HTTP composition."""
    from .brain import BRAIN_EPOCH
    mode = mode or policy_api.get_enum("brain.mode")
    operator = brain_status(mode=mode, error=error)
    return {
        "enabled": False, "brain_epoch": BRAIN_EPOCH,
        "mode": mode, "error": error,
        "roles": {
            "assistant": {
                "enabled": False, "role": "assistant",
                "last": {"status": "off"},
            },
            "operator": {**operator, "role": "operator"},
        },
    }


def _disabled_brain_thread(
    *, assistant_entries: list | None = None,
    operator_entries: list | None = None,
    previous_entries: list | None = None,
    previous_count: int | None = None,
    assistant_error: str | None = None,
    operator_error: str | None = None,
    previous_error: str | None = None,
) -> dict:
    """One role-shaped read-only thread contract while Brain is off."""
    from .brain import BRAIN_EPOCH
    previous = list(previous_entries or [])
    return {
        "enabled": False, "brain_epoch": BRAIN_EPOCH,
        "roles": {
            "assistant": {
                "entries": list(assistant_entries or []),
                "error": assistant_error,
            },
            "operator": {
                "entries": list(operator_entries or []),
                "goal": None,
                "error": operator_error,
            },
        },
        "previous": {
            "count": len(previous) if previous_count is None else previous_count,
            "entries": previous,
            "error": previous_error,
        },
    }


def _get_agent_brain_status(request, _service, _parsed, _match) -> None:
    brain_runtime = _route_deps(request).brain_runtime
    if brain_runtime is None:
        return request._send_json(_disabled_brain_status())
    request._send_json(
        brain_runtime.status())


def _get_agent_brain_thread(request, _service, parsed, _match) -> None:
    brain_runtime = _route_deps(request).brain_runtime
    if (query := _brain_thread_query_or_400(request, parsed)) is None:
        return
    request._send_json(
        brain_runtime.thread(**query) if brain_runtime is not None
        else _disabled_brain_thread())


def _get_agent_brain_grades(request, service, _parsed, _match) -> None:
    request._send_json({"grades": brain_trust.weekly_grades(service.graph)})


def _get_repos(request, service, _parsed, _match) -> None:
    request._send_json(_route_deps(request).repositories.list(
        discovered=service.known_repositories()))


def _get_repos_github(request, _service, _parsed, _match) -> None:
    request._send_json(_route_deps(request).repositories.github_repositories())


def _get_repo_job(request, _service, _parsed, match) -> None:
    job = _route_deps(request).repositories.job(match.group(1))
    request._send_json(
        job or {"error": "repository.job_not_found"},
        status=200 if job else 404)


def _get_agent_events(request, _service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    since = (query.get("since") or [""])[0]
    raw_limit = (query.get("limit") or
                 [str(EVENT_PAGE_DEFAULT)])[0]
    try:
        limit = int(raw_limit)
    except ValueError:
        return request._agent_error(
            400, "invalid_limit",
            f"limit must be 1..{EVENT_PAGE_MAX}")
    if not 1 <= limit <= EVENT_PAGE_MAX:
        return request._agent_error(
            400, "invalid_limit",
            f"limit must be 1..{EVENT_PAGE_MAX}")
    mission_id = (query.get("mission_id") or [""])[0] or None
    kind = (query.get("kind") or [""])[0] or None
    # Bound concurrent waiters: over the cap, return an
    # empty envelope immediately (clients already treat
    # empty + cursor as a legal poll result) instead of
    # parking another thread in the wait loop.
    if not _try_enter_event_long_poll():
        return request._send_json({
            "events": [],
            "pagination": {
                "limit": limit,
                "returned": 0,
                "has_more": False,
                "next_cursor": since or None,
                "truncated": False,
            },
        })
    try:
        deadline = (
            time.monotonic() + EVENT_LONG_POLL_SECONDS)
        wait_seconds = 0.1
        while True:
            page = request._agent_events(
                since, limit=limit,
                mission_id=mission_id, kind=kind)
            if page["events"]:
                return request._send_json(page)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return request._send_json(page)
            time.sleep(min(wait_seconds, remaining))
            wait_seconds = min(wait_seconds * 2, 1.0)
    finally:
        _leave_event_long_poll()


def _get_progress_activity(request, service, parsed, match) -> None:
    # Its since waits share the /events waiter cap.
    progress_activity.http_get(
        request, service, parsed, match, enter=_try_enter_event_long_poll,
        leave=_leave_event_long_poll, wait_seconds=EVENT_LONG_POLL_SECONDS)


def _get_agent_debug_threads(request, _service, _parsed, _match) -> None:
    # Live thread stacks: the diagnostic that would have
    # turned this week's multi-hour spin/wedge hunts into
    # a five-minute read. Read-only, bearer-gated.
    import traceback as _traceback
    frames = sys._current_frames()
    stacks = {
        str(thread_id): "".join(
            _traceback.format_stack(frame))
        for thread_id, frame in frames.items()
    }
    request._send_json({
        "thread_count": len(stacks), "stacks": stacks})


def _get_readiness(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    readiness_started = time.perf_counter()
    try:
        current_policy = policy_identity(service.state_root)
    except (OSError, ValueError, PolicyError):
        current_policy = {
            "status": "unavailable", "digest": None,
        }
    readiness = readiness_projection(
        service,
        build=deps.served_build,
        policy=current_policy,
        canaries=_canary_dependency(service),
        started_at=readiness_started,
        probe=getattr(deps, "readiness_probe", None),
    )
    readiness["worker_startup"] = worker_plane.worker_startup_report(service)  # hot-restart step 5
    request._send_json(
        readiness,
        status=(200 if readiness["status"] == "ready" else 503),
    )


def _get_browser_brain_status(request, _service, _parsed, _match) -> None:
    deps = _route_deps(request)
    if deps.brain_runtime is not None:
        return request._send_json(deps.brain_runtime.status())
    request._send_json(_disabled_brain_status())


def _get_browser_brain_thread(request, service, parsed, _match) -> None:
    deps = _route_deps(request)
    if deps.brain_runtime is not None:
        if (query := _brain_thread_query_or_400(request, parsed)) is not None:
            request._send_json(deps.brain_runtime.thread(**query))
        return
    request._send_json(_disabled_brain_thread())


def _get_browser_missions(request, service, parsed, _match) -> None:
    deps = _route_deps(request)
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        request._send_json(service.mission_summary_page(
            limit=(query.get("limit") or [None])[0],
            cursor=(query.get("cursor") or [None])[0],
            repository_root=deps.canonical_repo_root(
                (query.get("repo_root") or [""])[0]) or None))
    except (MissionPageError, RepositoryError) as exc:
        request._send_json(
            {"error": exc.code,
             "detail": str(exc.detail if exc.detail is not None else exc)},
            status=400)


def _get_cockpit_fleet(request, service, _parsed, _match) -> None:
    request._send_json(cockpit_fleet_projection(service))


def _get_cockpit_snapshot(request, _service, _parsed, _match) -> None:
    request._send_json(_route_deps(request).cockpit_snapshot())


def _get_cockpit_changes(request, _service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    cursor = str((query.get("cursor") or [""])[0])
    try:
        wait = float((query.get("wait") or [
            str(COCKPIT_CHANGE_WAIT_MAX_SECONDS)])[0])
    except ValueError:
        wait = COCKPIT_CHANGE_WAIT_MAX_SECONDS
    wait = max(0.0, min(
        wait, COCKPIT_CHANGE_WAIT_MAX_SECONDS))
    request._send_json(_route_deps(request).cockpit_changes(cursor, wait))


def _get_browser_notification_target(request, service, _parsed, match) -> None:
    from .decision_packet import notification_target
    try:
        target = notification_target(service.graph, match.group(1), unquote(match.group(2)))
    except ServiceError as exc:
        return request._send_json({"error": exc.code, "detail": exc.detail}, status=404)
    request._send_json(target)


def _get_browser_decision_detail(request, service, _parsed, match) -> None:
    from .decision_packet import build_packet, settlement
    decision_id = unquote(match.group(1))
    decision = next(
        (row for row in service.open_decisions()
         if row.get("decision_id") == decision_id),
        None,
    )
    if decision is None:
        settled = settlement(service.graph, decision_id)
        if settled is not None:
            return request._send_json({"decision_id": decision_id, "open": False,
                                       "settlement": settled})
        return request._send_json(
            {"error": "decision_detail_unavailable",
             "detail": "Decision is missing or no longer open."},
            status=404,
        )
    request._send_json({**decision, "open": True, "packet": build_packet(service.graph, decision)})


def _get_browser_history(request, service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    search = (query.get("q") or [""])[0]
    try:
        limit = int((query.get("limit") or ["50"])[0])
    except ValueError:
        limit = 50
    request._send_json(service.history(search, limit=limit))


def _get_browser_stream(request, service, _parsed, match) -> None:
    request._send_json(service.run_stream(match.group(1)))


def _get_browser_evidence_pack(request, service, parsed, match) -> None:
    pack = service.evidence_pack(match.group(1))
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (query.get("format") or [""])[0] == "markdown":
        from .evidence import render_markdown
        return request._send_text(
            render_markdown(pack),
            "text/markdown; charset=utf-8")
    request._send_json(pack)


def _get_browser_mission(request, service, _parsed, match) -> None:
    request._send_json(service.show(match.group(1)))


def _get_graph_window(request, service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)

    def _first(name: str, default: str = "") -> str:
        return (query.get(name) or [default])[0]

    try:
        limit = int(_first("limit", "1500"))
    except ValueError:
        limit = 1500
    types_raw = [t for t in _first("types").split(",") if t]
    request._send_json(service.queries.graph_window(
        since=_first("since"), until=_first("until"),
        types=types_raw or None,
        kinds=_first("kinds", "asserted"),
        q=_first("q"), limit=limit,
        edges=_first("edges", "within")))


def _get_subgraph(request, service, parsed, _match) -> None:
    node_id = parsed.path.rsplit("/", 1)[-1]
    request._send_json(service.queries.subgraph(node_id))


def _get_browser_decisions(request, service, _parsed, _match) -> None:
    from .storage.read_batch import batch
    with batch(service.graph):
        request._send_json(review_queue.order(service, service.open_decisions()))


def _get_browser_review_load(request, service, _parsed, _match) -> None:
    with review_queue.listing(service):
        request._send_json(review_queue.load(service, review_queue.order(service, service.open_decisions())))


def _get_browser_decision_groups(request, service, _parsed, _match) -> None:
    with review_queue.listing(service):
        request._send_json(review_queue.groups(service, review_queue.order(service, service.open_decisions())))


def _get_conversations(request, service, _parsed, _match) -> None:
    request._send_json(service.open_conversations())


def _get_activity(request, service, _parsed, _match) -> None:
    request._send_json(service.activity())


def _get_browser_backlog(request, service, _parsed, _match) -> None:
    request._send_json(service.queued_ideas())


def _get_browser_memories(request, service, parsed, _match) -> None:
    query = parse_qs(parsed.query, keep_blank_values=True)
    request._send_json(service.memories(
        repo_root=(query.get("repo_root") or [""])[0] or None,
        limit=_int_param(query, "limit", 100)))


def _get_conversation_detail(request, service, parsed, _match) -> None:
    conversation_id = parsed.path.rsplit("/", 1)[-1]
    node = service.graph.head_of(conversation_id)
    request._send_json(
        {"conversation_id": node.id, "payload": dict(node.payload)}
    )


def _get_lineage(request, service, parsed, _match) -> None:
    node_id = parsed.path.rsplit("/", 1)[-1]
    request._send_json(service.lineage(node_id))


def _get_browser_job(request, _service, parsed, _match) -> None:
    deps = _route_deps(request)
    from .storage.job_http import detail, JobCursorError
    try:
        job = deps.job_view(detail(deps.jobs, parsed.path.rsplit("/", 1)[-1], parsed.query))
    except JobCursorError as exc:
        return request._send_json({"error": exc.code}, status=400)
    if job:
        request._send_json(job)
    else:
        request._send_json(
            {"error": {"code": "planning.job_not_found",
                       "detail": "Planning job does not exist"}}, status=404)


# Declarative GET table: (method, pattern, handler, auth_class).
# Order within each auth class is significant for overlapping patterns.
_GET_ROUTES = (
    ("GET", "/api/v1/brain/ratification-grants", _get_ratification_grants, _AUTH_BROWSER),
    ("GET", AGENT_API_PREFIX + "/brain/ratification-grants", _get_ratification_grants, _AUTH_AGENT),
    ("GET", "/api/v1/delegations", _get_delegations, _AUTH_BROWSER),
    ("GET", AGENT_API_PREFIX + "/delegations", _get_delegations, _AUTH_AGENT),
    ("GET", "/api/v1/questions", _get_questions, _AUTH_BROWSER),
    ("GET", AGENT_API_PREFIX + "/questions", _get_questions, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/decisions/([^/]+)"),
     _get_browser_decision_detail, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/notification-targets/(decision|build)/([^/]+)"),
     _get_browser_notification_target, _AUTH_AGENT),
    # -- agent API (bearer after identity) ---------------------------------
    ("GET", AGENT_API_PREFIX + "/missions", _get_agent_missions, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/portfolio", portfolio.http_get, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/roles", _get_roles, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/engine-mix", _get_engine_mix, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/projects", project_plan.http_list, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/projects/([^/]+)"),
     _get_agent_project, _AUTH_AGENT),
    ("GET", re.compile(
        AGENT_API_PREFIX + r"/missions/([^/]+)/evidence-pack"),
     _get_agent_evidence_pack, _AUTH_AGENT),
    ("GET", re.compile(
        AGENT_API_PREFIX + r"/missions/([^/]+)/replay"),
     _get_agent_replay, _AUTH_AGENT),
    ("GET", re.compile(
        AGENT_API_PREFIX + r"/missions/([^/]+)/stream"),
     _get_agent_stream, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/tool-interrupts", tool_interrupt_http.http_get, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/runs/([^/]+)/tool-interrupts/stream"), tool_interrupt_http.http_stream, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/handoff", handoff_summary.http_get, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/progress/activity", _get_progress_activity, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/owner-effort"), owner_effort.http_get, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/escaped-defects"), owner_effort.http_get_escaped_defects, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/false-blocks"), owner_effort.http_get_false_blocks, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/review-threads"), review_threads.http_get, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/review-drafts"), review_threads.http_drafts, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)"), _get_agent_mission, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/explanation"),
     _get_build_explanation, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/authority"),
     _get_build_authority, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/builds", _get_build_list, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)"),
     _get_build_detail, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/work", _get_work_list, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/work/([^/]+)"),
     _get_work_detail, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/scoreboard", _get_scoreboard, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/nodes/([^/]+)/impact"),
     _get_agent_impact, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/nodes/([^/]+)/diff"),
     _get_agent_diff, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/decisions", _get_agent_decisions, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/decisions/([^/]+)/packet"),
     _get_agent_decision_packet, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/backlog", _get_agent_backlog, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/jobs", _get_jobs_list, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/jobs/([^/]+)"),
     _get_agent_job, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/memories", _get_agent_memories, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/doctor", _get_doctor, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/burn", _get_agent_burn, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/policy", _get_policy, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/notifications/preferences", push.get_preferences, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/conversations/([^/]+)/readiness"),
     _get_conversation_readiness, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/brain/status",
     _get_agent_brain_status, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/brain/thread",
     _get_agent_brain_thread, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/brain/grades",
     _get_agent_brain_grades, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/repos", _get_repos, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/repos/github",
     _get_repos_github, _AUTH_AGENT),
    ("GET", re.compile(AGENT_API_PREFIX + r"/repo-jobs/([^/]+)"),
     _get_repo_job, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/events", _get_agent_events, _AUTH_AGENT),
    ("GET", AGENT_API_PREFIX + "/debug/threads",
     _get_agent_debug_threads, _AUTH_AGENT),
    # -- browser / static (identity only) ----------------------------------
    ("GET", re.compile(r"/(?:|work/?|work-preview)"),
     _get_work_page, _AUTH_BROWSER),
    ("GET", re.compile(r"/(?:operator/?|index\.html|brain)"),
     _get_cockpit_page, _AUTH_BROWSER),
    ("GET", "/settings", _get_settings_page, _AUTH_BROWSER),
    ("GET", "/status", _get_status_page, _AUTH_BROWSER),
    ("GET", "/pulse", _get_pulse_page, _AUTH_BROWSER),
    ("GET", "/trust", get_trust_page, _AUTH_BROWSER),
    ("GET", "/api/v1/trust", get_trust_json, _AUTH_BROWSER),
    ("GET", re.compile(r"/(?:app|brain|graph-time-lapse|pulse|shared|work)\.js"),
     _get_javascript, _AUTH_BROWSER),
    ("GET", re.compile(r"/work-[A-Za-z0-9-]+\.js"),
     _get_work_module, _AUTH_BROWSER),
    ("GET", "/manifest.webmanifest", _get_manifest, _AUTH_BROWSER),
    ("GET", re.compile(r"/icon-(?:180|512)\.png"), _get_icon, _AUTH_BROWSER),
    ("GET", re.compile(r"/(?:pulse|style|work|work-materials)\.css"),
     _get_stylesheet, _AUTH_BROWSER),
    ("GET", re.compile(r"/fonts/[A-Za-z0-9-]+\.woff2"),
     _get_font, _AUTH_BROWSER),
    ("GET", "/vendor/force-graph.min.js", _get_force_graph, _AUTH_BROWSER),
    ("GET", "/api/v1/work", _get_work_list, _AUTH_BROWSER),
    ("GET", "/api/v1/builds", _get_build_list, _AUTH_BROWSER),
    ("GET", "/api/v1/projects", project_plan.http_list, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/projects/([^/]+)"), _get_agent_project, _AUTH_BROWSER),
    ("GET", "/api/v1/library/knowledge",
     _get_library_knowledge, _AUTH_BROWSER),
    ("GET", "/api/v1/library/materials", get_materials, _AUTH_BROWSER),
    *review_routes('GET'),
    *findability_routes('GET'),
    ("GET", "/api/v1/library/links", get_reviews, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/library/materials/([0-9a-f]{32})/(?:reviews|idea-draft(?:/(?:matches|promotion))?)"),
     get_reviews, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/library/materials/([0-9a-f]{32})"),
     get_materials, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/work/([^/]+)/visual-versions"),
     _get_visual_versions, _AUTH_BROWSER),
    ("GET", re.compile(
        r"/api/v1/visual-artifacts/(sha256:[0-9a-f]{64})"),
     _get_visual_artifact, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/builds/([^/]+)/explanation"),
     _get_build_explanation, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/builds/([^/]+)/authority"),
     _get_build_authority, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/builds/([^/]+)"),
     _get_build_detail, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/work/([^/]+)"),
     _get_work_detail, _AUTH_BROWSER),
    ("GET", "/api/v1/readiness", _get_readiness, _AUTH_BROWSER),
    ("GET", "/api/v1/infra-status", _get_infra_status, _AUTH_BROWSER),
    ("GET", "/api/v1/monitors", _get_monitors, _AUTH_BROWSER),
    ("GET", "/api/v1/pulse", _get_pulse_snapshot, _AUTH_BROWSER),
    ("GET", "/api/v1/brain/status",
     _get_browser_brain_status, _AUTH_BROWSER),
    ("GET", "/api/v1/brain/thread",
     _get_browser_brain_thread, _AUTH_BROWSER),
    ("GET", "/api/v1/missions", _get_browser_missions, _AUTH_BROWSER),
    ("GET", "/api/v1/portfolio", portfolio.http_get, _AUTH_BROWSER),
    ("GET", "/api/v1/cockpit/fleet", _get_cockpit_fleet, _AUTH_BROWSER),
    ("GET", "/api/v1/cockpit/snapshot",
     _get_cockpit_snapshot, _AUTH_BROWSER),
    ("GET", "/api/v1/cockpit/changes",
     _get_cockpit_changes, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/decisions/([^/]+)"),
     _get_browser_decision_detail, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/notification-targets/(decision|build)/([^/]+)"),
     _get_browser_notification_target, _AUTH_BROWSER),
    ("GET", "/api/v1/roles", _get_roles, _AUTH_BROWSER),
    ("GET", "/api/v1/engine-mix", _get_engine_mix, _AUTH_BROWSER),
    ("GET", "/api/v1/history", _get_browser_history, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/missions/([^/]+)/stream"),
     _get_browser_stream, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/missions/([^/]+)/evidence-pack"),
     _get_browser_evidence_pack, _AUTH_BROWSER),
    ("GET", "/api/v1/tool-interrupts", tool_interrupt_http.http_get, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/runs/([^/]+)/tool-interrupts/stream"), tool_interrupt_http.http_stream, _AUTH_BROWSER),
    ("GET", "/api/v1/handoff", handoff_summary.http_get, _AUTH_BROWSER),
    ("GET", "/api/v1/progress/activity", _get_progress_activity, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/missions/([^/]+)/owner-effort"), owner_effort.http_get, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/builds/([^/]+)/review-threads"), review_threads.http_get, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/builds/([^/]+)/review-drafts"), review_threads.http_drafts, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/missions/([^/]+)"),
     _get_browser_mission, _AUTH_BROWSER),
    ("GET", "/api/v1/graph", _get_graph_window, _AUTH_BROWSER),
    ("GET", "/api/v1/scoreboard", _get_scoreboard, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/subgraph/.*"),
     _get_subgraph, _AUTH_BROWSER),
    ("GET", "/api/v1/decisions", _get_browser_decisions, _AUTH_BROWSER),
    ("GET", "/api/v1/review-load", _get_browser_review_load, _AUTH_BROWSER),
    ("GET", "/api/v1/decision-groups", _get_browser_decision_groups, _AUTH_BROWSER),
    ("GET", "/api/v1/conversations", _get_conversations, _AUTH_BROWSER),
    ("GET", "/api/v1/jobs", _get_jobs_list, _AUTH_BROWSER),
    ("GET", "/api/v1/activity", _get_activity, _AUTH_BROWSER),
    ("GET", "/api/v1/backlog", _get_browser_backlog, _AUTH_BROWSER),
    ("GET", "/api/v1/memories", _get_browser_memories, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/conversations/.*"),
     _get_conversation_detail, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/lineage/.*"),
     _get_lineage, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/jobs/.*"),
     _get_browser_job, _AUTH_BROWSER),
    ("GET", "/api/v1/repos", _get_repos, _AUTH_BROWSER),
    ("GET", "/api/v1/repos/github", _get_repos_github, _AUTH_BROWSER),
    ("GET", re.compile(r"/api/v1/repo-jobs/([^/]+)"),
     _get_repo_job, _AUTH_BROWSER),
    ("GET", "/api/v1/doctor", _get_doctor, _AUTH_BROWSER),
    ("GET", "/api/v1/burn", _get_agent_burn, _AUTH_BROWSER),
    ("GET", "/api/v1/policy", _get_policy, _AUTH_BROWSER),
    ("GET", "/api/v1/notifications/preferences", push.get_preferences, _AUTH_BROWSER),
)

def _service_error_status(exc, conflict_codes=(), missing_codes=(), default=400) -> int:
    """Map a typed service exception to HTTP status via per-route code sets.

    conflict_codes -> 409, missing_codes -> 404, else default (usually 400).
    """
    code = getattr(exc, "code", None)
    if code in conflict_codes:
        return 409
    if code in missing_codes:
        return 404
    return default


def _policy_error_status(exc: PolicyError) -> int:
    if exc.code == ERR_TRANSACTION_FAILED:
        return 500
    if exc.code in {ERR_SAFETY_CEILING, ERR_SAFETY_FLOOR}:
        return 403
    return 400


# Per-route WorkProduct conflict / missing declarations (shared agent+browser).
_WORK_REVISE_CONFLICT = frozenset({
    "work.revision_conflict", "work.read_only", "work.repository_immutable",
})
_WORK_ACCEPT_CONFLICT = frozenset({
    "work.revision_conflict", "work.read_only",
})
_WORK_ACCEPT_MISSING = frozenset({
    "work.not_found", "work.suggestion_not_found",
})
_WORK_UNDO_CONFLICT = frozenset({
    "work.revision_conflict", "work.read_only", "work.undo_unavailable",
})
_WORK_UNDO_MISSING = frozenset({"work.not_found"})
_WORK_HANDLE_MISSING = frozenset({"work.not_found"})


class _PathSuffix:
    """Browser-legacy matcher: path.endswith(suffix) and contains in path."""

    __slots__ = ("suffix", "contains")

    def __init__(self, suffix: str, contains: str) -> None:
        self.suffix = suffix
        self.contains = contains

    def matches(self, route: str) -> bool:
        return route.endswith(self.suffix) and self.contains in route


def _post_ctx(request):
    return request._post_ctx


def _match_route_pattern(pattern, route: str):
    """Return (matched: bool, match_or_None)."""
    if isinstance(pattern, re.Pattern):
        match = pattern.fullmatch(route)
        return (match is not None, match)
    if isinstance(pattern, _PathSuffix):
        return (pattern.matches(route), None)
    return (route == pattern, None)


def _dispatch_route_table(request, service, parsed, auth: str, routes) -> bool:
    """Match one route of the given auth class from routes; True if handled."""
    route = parsed.path
    for method, pattern, handler, route_auth in routes:
        if method != request.command or route_auth != auth:
            continue
        matched, match = _match_route_pattern(pattern, route)
        if matched:
            handler(request, service, parsed, match)
            return True
    return False


def _dispatch_get_route(request, service, parsed, auth: str) -> bool:
    """Match one GET route of the given auth class; return True if handled."""
    return _dispatch_route_table(request, service, parsed, auth, _GET_ROUTES)


def _dispatch_post_route(request, service, parsed, auth: str) -> bool:
    """Match one POST route of the given auth class; return True if handled."""
    return _dispatch_route_table(request, service, parsed, auth, _POST_ROUTES)


# -- POST handlers (module-level; do_POST is the thin envelope) --------------

def _refuse_github_webhook(request, deps, reason: str, *, body_read: bool) -> None:
    """Record an authentication refusal, then answer without processing."""
    if not body_read:
        # The unauthenticated body stays unread, so the connection cannot
        # carry another request.
        request.close_connection = True
    deps.github_webhooks.refuse(
        reason, delivery=request.headers.get("X-GitHub-Delivery"),
        event=request.headers.get("X-GitHub-Event"))
    if reason == "secret_unavailable":
        return request._deny(HTTPStatus.SERVICE_UNAVAILABLE,
                             "github_webhook_not_configured")
    return request._deny(HTTPStatus.UNAUTHORIZED,
                         "github_webhook_signature_invalid")


def _post_github_webhook(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    secret = os.environ.get(WEBHOOK_SECRET_ENV, "")
    supplied = request.headers.get("X-Hub-Signature-256")
    refusal = webhook_header_refusal(secret, supplied)
    if refusal is not None:
        return _refuse_github_webhook(request, deps, refusal, body_read=False)
    length_header = request.headers.get("Content-Length")
    try:
        if length_header is None or not length_header.isdigit():
            raise ValueError
        length = int(length_header)
        if length <= 0 or length > MAX_WEBHOOK_BYTES:
            raise ValueError
    except ValueError:
        return request._deny(HTTPStatus.BAD_REQUEST,
                             "github_webhook_body_invalid")
    try:
        raw = request.rfile.read(length)
    except (TimeoutError, socket.timeout, OSError, BrokenPipeError):
        # Socket deadline or peer stall: never hang a thread.
        return request._deny(HTTPStatus.BAD_REQUEST,
                             "github_webhook_body_invalid")
    if len(raw) != length:
        return request._deny(HTTPStatus.BAD_REQUEST,
                             "github_webhook_body_invalid")
    if not verify_webhook_signature(secret, raw, supplied):
        return _refuse_github_webhook(
            request, deps, "signature_mismatch", body_read=True)
    try:
        result = deps.github_webhooks.accept(
            delivery=request.headers.get("X-GitHub-Delivery", ""),
            event=request.headers.get("X-GitHub-Event", ""), raw=raw)
        return request._send_json(result)
    except GitHubAppError as exc:
        return request._deny(HTTPStatus.BAD_REQUEST, exc.code)


_ACT_STATUS_BY_OUTCOME = {
    "unknown": 404,
    "disabled": 404,
    "expired": 410,
    "already_answered": 409,
    "stale_digest": 409,
    "stale_state": 409,
    "wrong_choice": 422,
}


def _post_act_capability(request, service, _parsed, match) -> None:
    """POST /act/<nonce> — before identity/CSRF: the nonce is the auth.

    Possession of the unguessable, single-use nonce is the sole authority
    here (mirroring the push-registration bearer exception); a notification
    tap has no Tailscale proxy identity or CSRF cookie to present. An empty
    body answers with the nonce-bound choice; a supplied choice must match
    it exactly.
    """
    nonce = match.group(1)
    choice = None
    length = int(request.headers.get("Content-Length") or 0)
    if length:
        if length > 4096:
            return request._send_json(
                {"outcome": "unknown"}, status=400)
        try:
            body = json.loads(request.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return request._send_json({"outcome": "unknown"}, status=400)
        if isinstance(body, dict) and body.get("choice") is not None:
            choice = str(body["choice"])
    result = attention.consume_notification_action(
        service.graph, service.state_root / "operational.db", service,
        nonce=nonce, choice=choice)
    if result["ok"]:
        _wake_brain(request)
    status = 200 if result["ok"] else _ACT_STATUS_BY_OUTCOME.get(
        result["outcome"], 409)
    response = {"outcome": result["outcome"]}
    if result.get("result") is not None:
        response["result"] = result["result"]
    return request._send_json(response, status=status)


def _post_push_devices(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    principal, auth_error = request._agent_auth(required_scope=FULL_SCOPE)
    if auth_error:
        return request._send_json(auth_error[1], status=auth_error[0])
    route = urlsplit(request.path).path
    key = request.headers.get("Idempotency-Key")
    try:
        length = int(request.headers.get("Content-Length") or 0)
        if length <= 0 or length > 4096:
            raise PushRegistrationError("JSON body is required")
        body = json.loads(
            request.rfile.read(length).decode("utf-8"),
            parse_constant=_reject_json_constant)
        if not isinstance(body, dict):
            raise PushRegistrationError("JSON body must be an object")
    except (PushRegistrationError, json.JSONDecodeError,
            UnicodeDecodeError, ValueError) as exc:
        detail = (str(exc) if isinstance(exc, PushRegistrationError)
                  else "request body is invalid")
        return request._send_json(
            {"error": "invalid_push_registration", "detail": detail},
            status=400)
    reservation = request._agent_begin(principal.principal_id, key, route, body)
    if reservation is deps.idempotency_handled:
        return None
    try:
        result = register_device(
            service.graph, body,
            operational_path=service.state_root / "operational.db",
            actor="ios")
        return request._agent_complete(reservation, route, result)
    except PushRegistrationError as exc:
        return request._agent_complete(
            reservation, route,
            {"error": "invalid_push_registration", "detail": str(exc)}, 400)


def _agent_finish(request, value, status: int = 200) -> None:
    ctx = _post_ctx(request)
    request._agent_complete(ctx.reservation, ctx.route, value, status)
    ctx.finished = True


def _post_agent_brain_message(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    if deps.brain_runtime is None:
        raise ServiceError("brain.disabled")
    message = str(body.get("message") or "").strip()
    if not message:
        raise ValueError("message is required")
    agent_role = str(body.get("agent_role") or "")
    if agent_role not in {"assistant", "operator"}:
        raise ValueError("agent_role must be assistant or operator")
    ctx.result = deps.brain_runtime.message(
        message, mode=str(body.get("mode") or "message"),
        parent_turn_id=body.get("parent_turn_id"), agent_role=agent_role)


def _post_agent_brain_mission_grade(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    delegated_by = body.get("delegated_by")
    if not isinstance(delegated_by, str):
        delegated_by = ""
    actor = f"{ctx.actor}, delegated by {delegated_by.strip()} (grading)"
    try:
        grade = brain_trust.record_mission_grade(
            service.graph, unquote(match.group(1)), body.get("verdict"),
            actor, body.get("reasoning"))
    except brain_trust.MissionGradeError as exc:
        status = {
            "brain.grade.actor_not_delegated": 403,
            "brain.grade.mission_not_found": 404,
            "brain.grade.mission_not_terminal": 409,
        }.get(exc.code, 400)
        return _agent_finish(
            request, {"error": exc.code, "detail": exc.detail}, status)
    ctx.result = {
        "grade_id": grade.id, **brain_trust.mission_grade_view(grade)}


def _post_agent_repos_link(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    ctx.result = deps.repositories.start_link(
        body.get("slug"), defaults=body.get("defaults"))


def _post_agent_ideas(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not body.get("text") or not body.get("repo_root"):
        raise ValueError("text and repo_root are required")
    idea_repo_root = deps.canonical_repo_root(body["repo_root"])
    idea_observation = deps.repositories.observe_submission_base(
        idea_repo_root)
    req = {"idea_text": str(body["text"]),
           "repo_root": idea_repo_root,
           "engine": str(body.get("engine", "codex")),
           "execution_engine": body.get("execution_engine"),
           "review_engine": body.get("review_engine"),
           "role": body.get("role"),
           "actor": actor}
    service.check_engine_mix(
        engine=req["engine"],
        execution_engine=req["execution_engine"],
        review_engine=req["review_engine"])
    job_id = deps.jobs.submit(kind="new_idea", request=req,
        meta={"idea": str(body["text"])[:140],
              "engine": req["engine"], "actor": req["actor"],
              "engine_mix": _mix_meta(req)},
        stream_dir=service.state_root / "oracle-streams", launch=False)
    ctx.pending_job_id = job_id
    result = {"job_id": job_id, "status": "queued"}
    if idea_observation.get("staleness_unknown"):
        result = {**result, "staleness_unknown": True}
    ctx.result = result


def _post_agent_specs(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    spec = body.get("spec")
    if not isinstance(spec, dict) or not body.get("repo_root"):
        raise ValueError(
            "spec (object) and repo_root are required")
    if ("allow_stale_base" in body
            and not isinstance(
                body["allow_stale_base"], bool)):
        raise ValueError("allow_stale_base must be a boolean")
    repo_root = deps.canonical_repo_root(body["repo_root"])
    spec_observation = deps.repositories.observe_submission_base(
        repo_root,
        allow_stale=body.get("allow_stale_base") is True,
    )
    result = service.submit_spec(
        spec=spec,
        repo_root=repo_root,
        actor=actor,
        role=body.get("role"),
        execution_engine=body.get("execution_engine"),
        review_engine=body.get("review_engine"),
        origin_idea=body.get("origin_idea"),
    )
    if spec_observation.get("staleness_unknown"):
        result = {**result, "staleness_unknown": True}
    ctx.result = result


def _post_agent_backlog(request, service, _parsed, _match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    if not body.get("text") or not body.get("repo_root"):
        raise ValueError("text and repo_root are required")
    tags = body.get("tags")
    if tags is not None and (not isinstance(tags, list) or
                             not all(isinstance(tag, str) for tag in tags)):
        raise ValueError("tags must be an array of strings")
    ctx.result = _queue_idea(request, service, body, ctx.actor)


def _post_agent_work(request, service, _parsed, _match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    text = body.get("text")
    repo_root = body.get("repo_root")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text is required")
    if (not isinstance(repo_root, str)
            or not repo_root.strip()):
        raise ValueError("repo_root is required")
    tags = body.get("tags")
    if tags is not None and (
            not isinstance(tags, list)
            or not all(isinstance(tag, str)
                       for tag in tags)):
        raise ValueError("tags must be an array of strings")
    ctx.result = _create_work(request, service, body, ctx.actor)
    ctx.result_status = 201


def _post_agent_work_revisions(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    try:
        ctx.result = WorkProduct(service).revise(
            unquote(match.group(1)),
            base_revision_digest=body.get(
                "base_revision_digest"),
            title=body.get("title"),
            content=body.get("content"),
            actor=actor)
    except WorkProductError as exc:
        status = _service_error_status(
            exc, _WORK_REVISE_CONFLICT, ())
        return _agent_finish(
            request,
            {"error": exc.code, "detail": exc.detail,
             "service_code": exc.code},
            status)
    ctx.result_status = 201


def _post_agent_work_accept(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    try:
        ctx.result = WorkProduct(service).accept_suggestion(
            unquote(match.group(1)),
            unquote(match.group(2)),
            base_revision_digest=body.get(
                "base_revision_digest"),
            actor=actor)
    except WorkProductError as exc:
        status = _service_error_status(
            exc, _WORK_ACCEPT_CONFLICT, _WORK_ACCEPT_MISSING)
        return _agent_finish(
            request,
            {"error": exc.code, "detail": exc.detail,
             "service_code": exc.code},
            status)
    ctx.result_status = 201


def _post_agent_work_undo(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    try:
        ctx.result = WorkProduct(service).undo(
            unquote(match.group(1)),
            base_revision_digest=body.get(
                "base_revision_digest"),
            actor=actor)
    except WorkProductError as exc:
        status = _service_error_status(
            exc, _WORK_UNDO_CONFLICT, _WORK_UNDO_MISSING)
        return _agent_finish(
            request,
            {"error": exc.code, "detail": exc.detail,
             "service_code": exc.code},
            status)
    ctx.result_status = 201


def _post_agent_memories(request, service, _parsed, _match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not body.get("statement") or not body.get("repo_root"):
        raise ValueError(
            "statement and repo_root are required")
    tags = body.get("tags")
    if tags is not None and (not isinstance(tags, list) or
                             not all(isinstance(tag, str)
                                     for tag in tags)):
        raise ValueError("tags must be an array of strings")
    ctx.result = service.record_memory(
        statement=str(body["statement"]),
        repo_root=str(body["repo_root"]),
        kind=str(body.get("kind", "constraint")),
        detail=str(body.get("detail", "")),
        tags=tags, slug=body.get("slug"),
        source_node_id=body.get("source_node_id"),
        mission_id=body.get("mission_id"),
        supersedes=body.get("supersedes"),
        actor=actor)


def _post_agent_landing_records(request, service, _parsed, _match) -> None:
    """A landing host hands over its green release record (owner ruling
    2026-10-13: a commit is gated once; the release gate runs the rest)."""
    from .release_checks import store_landing_record
    ctx = _post_ctx(request)
    ctx.result = store_landing_record(service.state_root, ctx.body.get("record"))


def _post_agent_backlog_plan(request, service, _parsed, match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not body.get("engine"):
        raise ValueError("engine is required")
    idea_id = unquote(match.group(1))
    req = {"idea_id": idea_id, "engine": str(body["engine"]),
           "execution_engine": body.get("execution_engine"),
           "review_engine": body.get("review_engine"),
           "role": body.get("role"),
           "actor": actor}
    service.check_engine_mix(
        engine=req["engine"],
        execution_engine=req["execution_engine"],
        review_engine=req["review_engine"])
    from .storage.job_service import submit_queued
    job_id = submit_queued(service, deps.jobs, req,
        {"idea_id": idea_id, "engine": req["engine"], "actor": req["actor"], "engine_mix": _mix_meta(req)})
    ctx.pending_job_id = job_id
    ctx.result = {"job_id": job_id, "status": "queued"}


def _post_agent_backlog_retire(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not isinstance(body.get("reason"), str) or not body["reason"].strip():
        raise ValueError("reason is required")
    ctx.result = service.retire_idea(
        unquote(match.group(1)), body["reason"],
        actor=actor)


def _post_agent_backlog_defer(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    if not isinstance(body.get("requirements"), list) or not body["requirements"]:
        raise ValueError("requirements is required")
    if not isinstance(body.get("reason"), str) or not body["reason"].strip():
        raise ValueError("reason is required")
    ctx.result = service.defer_requirements(
        unquote(match.group(1)), [str(item) for item in body["requirements"]],
        body["reason"], actor=ctx.actor)


def _post_agent_projects(request, service, _parsed, _match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    ctx.result = service.queue_project(
        brief=str(body.get("brief") or ""),
        repo_root=_route_deps(request).canonical_repo_root(body.get("repo_root", "")),
        actor=ctx.actor, requirements=body.get("requirements"),
        groups=body.get("groups"), tags=body.get("tags"))
    _wake_brain(request)


def _post_agent_host_requalify(request, service, _parsed, match) -> None:
    """Release one durable (host, engine) park so the next placement runs
    its canary again; the registry identity stays the current hosts.json."""
    ctx = _post_ctx(request)
    ctx.result = service.requalify_remote_pool(
        unquote(match.group(1)), unquote(match.group(2)))


def _post_agent_conversation_reply(request, service, _parsed, match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not body.get("message"):
        raise ValueError("message is required")
    req = {"conversation_id": match.group(1),
           "message": str(body["message"]),
           "actor": actor}
    if 'amendments' in body:
        from .planning_amendments import validate_request
        req.update(amendments=validate_request(body['amendments'], body.get('expected_conversation_id')),
                   expected_conversation_id=body['expected_conversation_id'])
    job_id = deps.jobs.submit(kind="reply", request=req,
        meta={"idea": str(body["message"])[:140], "engine": "codex",
              "actor": req["actor"],
              "conversation_id": match.group(1)},
        stream_dir=service.state_root / "oracle-streams", launch=False)
    ctx.pending_job_id = job_id
    ctx.result = {"job_id": job_id, "status": "queued"}


def _post_agent_job_retry(request, service, _parsed, match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    result = deps.retry_job(match.group(1))
    if result is None:
        return _agent_finish(request, {
            "error": "planning.job_not_found",
            "detail": match.group(1)}, 404)
    ctx.pending_job_id = match.group(1)
    ctx.result = result


def _post_agent_job_dismiss(request, service, _parsed, match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    result = deps.dismiss_job(match.group(1))
    if result is None:
        return _agent_finish(request, {
            "error": "planning.job_not_found",
            "detail": match.group(1)}, 404)
    ctx.result = result


def _post_agent_job_reconcile(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    ctx.result = _route_deps(request).jobs.reconcile_job(
        match.group(1), expected_version=ctx.body.get('expected_version'))


def _post_agent_mission_approve(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not body.get("digest") or not body.get("base_commit"):
        raise ValueError("digest and base_commit are required")
    ctx.result = service.approve(
        mission_id=match.group(1), digest=str(body.get("digest", "")),
        base_commit=str(body.get("base_commit", "")),
        approver=actor,
        override_preflight=body.get("override_preflight") is True,
        preflight_override_reason=body.get("preflight_override_reason"))
    _wake_brain(request)


def _post_agent_mission_command(request, service, _parsed, match) -> None:
    result_acceptance.dispatch_command(request, service, match)
    _wake_brain(request)


# Both answer routes: the body's choice, optional ``note`` and preflight
# override. A refused note is a 400 and, refused before anything is recorded,
# leaves the card open. A pipeline resume runs in the background on both
# routes: an inline resume held the response past the client's timeout (HTTP
# 000 with the answer recorded, 2026-10-28, mission 01M606N8).
def _answer_decision_from_body(service, body, **answer) -> tuple[dict, int]:
    try:
        return service.answer_decision(
            choice=str(body.get("choice", "")), note=body.get("note"),
            override_preflight=body.get("override_preflight") is True,
            preflight_override_reason=body.get("preflight_override_reason"),
            background_resume=True, **answer), 200
    except ServiceError as exc:
        if exc.code not in ("decision.note_invalid", "decision.note_unsupported"):
            raise
        return {"error": exc.code, "detail": exc.detail}, 400


def _post_agent_decision_answer(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if not body.get("choice"):
        raise ValueError("choice is required")
    channel = brain_delegation.owner_channel_for(getattr(ctx, "principal", None))
    decision = service.graph.require(match.group(1))
    refusal = questions.answer_refusal(decision.payload.get("kind"), channel, True)
    if refusal is not None and refusal["code"] == questions.REFUSAL_BROWSER_ONLY:
        # Goal ratification is the owner's browser call; a marked device is
        # refused before anything is recorded, and the card stays open.
        ctx.result, ctx.result_status = {
            "error": refusal["code"], "detail": refusal["reason"],
            "answer_at": refusal["answer_at"]}, 403
        return
    ctx.result, ctx.result_status = _answer_decision_from_body(
        service, body, decision_id=match.group(1), approver=actor, channel=channel)
    _wake_brain(request)


def _post_agent_question(request, service, _parsed, _match) -> None:
    ctx = _post_ctx(request)
    try:
        ctx.result = questions.raise_question(service, ctx.body, actor=ctx.actor)
        ctx.result_status = 201
    except ServiceError as exc:
        if exc.code != "owner_question.invalid":
            raise
        ctx.result, ctx.result_status = {"error": exc.code, "detail": exc.detail}, 400


def _post_agent_policy(request, service, _parsed, match) -> None:
    deps = _route_deps(request)
    ctx = _post_ctx(request)
    body = ctx.body
    actor = ctx.actor
    if "value" not in body:
        raise ValueError("value is required")
    policy_key = unquote(match.group(1))
    from .approval_binding import stranded_by_policy_change, voided_by_policy_change
    voided = voided_by_policy_change(
        [service.graph.require(str(row["decision_id"])) for row in service.open_decisions()], policy_key)
    stranded = stranded_by_policy_change(service, policy_key)
    if (voided or stranded) and body.get("void_open_cards") is not True:
        return _agent_finish(request, {"error": "policy.voids_open_cards", "detail": {
            "cards": voided, "missions": stranded,
            "remedy": "resolve the listed cards and missions first, or repeat with void_open_cards true"}}, 409)
    try:
        policy_api.set_value(
            policy_key, body["value"],
            actor,
            graph=service.graph)
    except PolicyError as exc:
        return _agent_finish(
            request,
            {"error": exc.code,
             "detail": exc.detail or ""},
            _policy_error_status(exc))
    requeued = requeue(service, stranded, policy_key=policy_key, actor=actor)
    result = with_requeued(policy_projection(service)[policy_key], requeued)
    if (deps.brain_runtime is not None
            and policy_key.startswith("brain.")):
        deps.brain_runtime.reconfigure(force=True)
    ctx.result = result


# -- browser POST handlers ---------------------------------------------------

def _post_browser_brain_message(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    body = _post_ctx(request).body
    brain_runtime = deps.brain_runtime
    if brain_runtime is not None:
        message = str(body.get("message", "")).strip()
        if not message:
            return request._send_json(
                {"error": "invalid_request",
                 "detail": "message is required"}, status=400)
        agent_role = str(body.get("agent_role") or "")
        if agent_role not in {"assistant", "operator"}:
            return request._send_json(
                {"error": "invalid_request",
                 "detail": "agent_role must be assistant or operator"},
                status=400)
        return request._send_json(
            brain_runtime.message(
                message, mode=str(body.get("mode") or "message"),
                parent_turn_id=body.get("parent_turn_id"),
                agent_role=agent_role),
            status=202)
    return request._send_json(
        {"error": "brain_disabled",
         "detail": "Enable Brain in Settings before sending a message."},
        status=503)


def _post_browser_repos_link(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    body = _post_ctx(request).body
    return request._send_json(deps.repositories.start_link(
        body.get("slug"), defaults=body.get("defaults")),
        status=202)


def _post_browser_work(request, service, _parsed, _match) -> None:
    return request._send_json(_create_work(
        request, service, _post_ctx(request).body, _owner_actor(request)),
        status=201)


def _post_browser_visual_known_good(request, service, _parsed, match) -> None:
    try:
        result = VisualHistory(service).mark_known_good(
            unquote(match.group(1)), unquote(match.group(2)),
            actor=_owner_actor(request))
    except VisualHistoryError as exc:
        return request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=_visual_history_status(exc))
    return request._send_json(result, status=201)


def _post_browser_visual_restore(request, service, _parsed, match) -> None:
    body = _post_ctx(request).body
    try:
        result = VisualHistory(service).restore(
            unquote(match.group(1)), unquote(match.group(2)),
            restore_token=body.get("restore_token"),
            actor=_owner_actor(request))
    except VisualHistoryError as exc:
        return request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=_visual_history_status(exc))
    return request._send_json(result, status=201)


def _post_browser_visual_capture(request, service, _parsed, match) -> None:
    body = _post_ctx(request).body
    try:
        result = VisualHistory(service).capture(
            unquote(match.group(1)),
            title=body.get("title"),
            summary=body.get("summary"),
            source=body.get("source"),
            view=body.get("view"),
            preview=body.get("preview"),
            runtime=body.get("runtime"),
            attribution=body.get("attribution"),
            structure=body.get("structure"),
            actor=_owner_actor(request),
        )
    except VisualHistoryError as exc:
        return request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=_visual_history_status(exc))
    return request._send_json(result, status=201)


def _post_browser_work_revisions(request, service, _parsed, match) -> None:
    body = _post_ctx(request).body
    try:
        result = WorkProduct(service).revise(
            unquote(match.group(1)),
            base_revision_digest=body.get(
                "base_revision_digest"),
            title=body.get("title"),
            content=body.get("content"),
            actor=_owner_actor(request))
    except WorkProductError as exc:
        status = _service_error_status(
            exc, _WORK_REVISE_CONFLICT, ())
        return request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=status)
    return request._send_json(result, status=201)


def _post_browser_work_accept(request, service, _parsed, match) -> None:
    body = _post_ctx(request).body
    try:
        result = WorkProduct(service).accept_suggestion(
            unquote(match.group(1)), unquote(match.group(2)),
            base_revision_digest=body.get(
                "base_revision_digest"),
            actor=_owner_actor(request))
    except WorkProductError as exc:
        status = _service_error_status(
            exc, _WORK_ACCEPT_CONFLICT, _WORK_ACCEPT_MISSING)
        return request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=status)
    return request._send_json(result, status=201)


def _post_browser_work_undo(request, service, _parsed, match) -> None:
    body = _post_ctx(request).body
    try:
        result = WorkProduct(service).undo(
            unquote(match.group(1)),
            base_revision_digest=body.get(
                "base_revision_digest"),
            actor=_owner_actor(request))
    except WorkProductError as exc:
        status = _service_error_status(
            exc, _WORK_UNDO_CONFLICT, _WORK_UNDO_MISSING)
        return request._send_json(
            {"error": exc.code, "detail": exc.detail},
            status=status)
    return request._send_json(result, status=201)


def _work_handle(request, service, work_id: str, body: dict,
                 actor: str) -> tuple[int, dict, str | None]:
    """Hand Work off once for the browser and Agent API twins.

    Returns (status, payload, job_id); a planning job is started unlaunched
    so each caller launches it only after its response is committed."""
    deps = _route_deps(request)
    try:
        target = WorkProduct(service).handle_target(
            work_id,
            revision_digest=body.get("revision_digest"))
        if target["kind"] == "plan_queued_idea":
            service.assert_idea_plannable(
                str(target["idea_id"]))
    except WorkProductError as exc:
        status = _service_error_status(
            exc, (), _WORK_HANDLE_MISSING, default=409)
        return status, {"error": exc.code, "detail": exc.detail}, None
    if target["kind"] == "build":
        return 200, {
            "work_id": target.get("work_id", work_id),
            "build": target["build"]}, None
    if target["kind"] == "planning":
        return 200, {
            "status": "already_planning",
            "work_id": target["work_id"],
            "conversation_id": target["conversation_id"],
            **({"job_id": target["job_id"]}
               if target.get("job_id") else {}),
        }, None
    idea_id = str(target["idea_id"])
    engine = (str(body.get("engine") or "").strip()
              or default_planning_engine(service))
    queued = next((item for item in service.queued_ideas()
                   if item["idea_id"] == idea_id), None)
    submitted = str((queued or {}).get("text", ""))
    selected_root = str(
        (queued or {}).get("repository_root") or "")
    try:
        managed_source = (
            deps.repositories.has_managed_planning_source(
                selected_root))
    except RepositoryError as exc:
        return 503, {"error": exc.code, "detail": exc.detail}, None
    mix = {"execution_engine": body.get("execution_engine"),
           "review_engine": body.get("review_engine")}
    service.check_engine_mix(engine=engine, **mix)
    try:
        _, current_head, _ = service.idea_lifecycle(idea_id)
        if current_head.digest != target["revision"]["digest"]:
            return 409, {
                "error": "work.revision_conflict",
                "detail": {
                    "revision_id": current_head.id,
                    "revision_digest": current_head.digest,
                },
            }, None
        service.assert_idea_plannable(idea_id)
        job = deps.jobs.start(
            service.plan_queued_idea,
            kind="planning",
            meta={
                "idea_id": idea_id,
                "submitted_text": submitted,
                "source_kind": "work_handle",
                "engine": engine,
                "actor": actor,
                "engine_mix": _mix_meta({
                    "engine": engine, **mix}),
            },
            stream_dir=(
                service.state_root / "oracle-streams"),
            launch=False,
            idea_id=idea_id,
            engine=engine,
            role=body.get("role"),
            actor=actor,
            managed_planning_source=managed_source,
            expected_revision_digest=target['revision']['digest'],
            **mix,
        )
    except ServiceError:
        return 409, {
            "error": "work.handle_not_actionable",
            "detail": "This Work has no available action",
        }, None
    return 202, {"status": "planning_requested", "job_id": job,
                 "work_id": target["work_id"],
                 "revision": target["revision"]}, job


def _post_browser_work_handle(request, service, _parsed, match) -> None:
    status, payload, job = _work_handle(
        request, service, unquote(match.group(1)),
        _post_ctx(request).body, _owner_actor(request))
    request._send_json(payload, status=status)
    if job:
        _route_deps(request).jobs.launch(job)


def _post_agent_work_handle(request, service, _parsed, match) -> None:
    ctx = _post_ctx(request)
    status, payload, job = _work_handle(
        request, service, unquote(match.group(1)), ctx.body, ctx.actor)
    if "error" in payload:
        return _agent_finish(
            request, {**payload, "service_code": payload["error"]}, status)
    ctx.result, ctx.result_status, ctx.pending_job_id = payload, status, job


def _post_browser_ideas(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    body = _post_ctx(request).body
    engine = str(body.get("engine", "codex"))
    submitted = str(body.get("text", ""))
    mix = {"execution_engine": body.get("execution_engine"),
           "review_engine": body.get("review_engine")}
    # Reject at the control locus: the cockpit gets a specific
    # correction now instead of a failed job minutes later.
    service.check_engine_mix(engine=engine, **mix)
    job = deps.jobs.start(
        service.new_idea,
        kind="planning",
        meta={"submitted_text": submitted,
              "source_kind": "new_idea", "engine": engine,
              "actor": _owner_actor(request),
              "engine_mix": _mix_meta({"engine": engine, **mix})},
        stream_dir=service.state_root / "oracle-streams",
        launch=False,
        idea_text=str(body.get("text", "")),
        repo_root=deps.canonical_repo_root(
            body.get("repo_root", "")),
        engine=engine,
        role=body.get("role"),
        actor=_owner_actor(request),
        **mix,
    )
    request._send_json({"job_id": job}, status=202)
    deps.jobs.launch(job)
    return None


def _post_browser_backlog(request, service, _parsed, _match) -> None:
    return request._send_json(_queue_idea(
        request, service, _post_ctx(request).body, _owner_actor(request)))


def _post_browser_backlog_retire(request, service, _parsed, _match) -> None:
    body = _post_ctx(request).body
    route = urlsplit(request.path).path
    idea_id = unquote(route.split("/")[-2])
    if not isinstance(body.get("reason"), str) or not body["reason"].strip():
        raise ValueError("reason is required")
    return request._send_json(service.retire_idea(
        idea_id, body["reason"],
        actor=_owner_actor(request)))


def _post_browser_backlog_plan(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    body = _post_ctx(request).body
    route = urlsplit(request.path).path
    idea_id = unquote(route.split("/")[-2])
    engine = str(body.get("engine", "codex"))
    queued = next((item for item in service.queued_ideas()
                   if item["idea_id"] == idea_id), None)
    submitted = str((queued or {}).get("text", ""))
    mix = {"execution_engine": body.get("execution_engine"),
           "review_engine": body.get("review_engine")}
    service.check_engine_mix(engine=engine, **mix)
    from .storage.job_service import submit_queued
    job = submit_queued(service, deps.jobs,
        {"idea_id": idea_id, "engine": engine, "role": body.get("role"), "actor": _owner_actor(request), **mix},
        {"idea_id": idea_id, "submitted_text": submitted, "source_kind": "backlog", "engine": engine,
         "actor": _owner_actor(request), "engine_mix": _mix_meta({"engine": engine, **mix})})
    request._send_json({"job_id": job}, status=202)
    deps.jobs.launch(job)
    return None


def _post_browser_conversation_reply(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    body = _post_ctx(request).body
    route = urlsplit(request.path).path
    conversation_id = route.split("/")[-2]
    conversation = service.graph.head_of(conversation_id)
    engine = str(conversation.payload.get("engine") or "codex")
    submitted = str(body.get("message", ""))
    amendment = {}
    if 'amendments' in body:
        from .planning_amendments import validate_request
        amendment = {'amendments': validate_request(body['amendments'], body.get('expected_conversation_id')),
                     'expected_conversation_id': body['expected_conversation_id']}
    job = deps.jobs.start(
        service.reply,
        kind="reply",
        meta={"submitted_text": submitted,
              "source_kind": "reply",
              "conversation_id": conversation.id,
              "engine": engine,
              "actor": _owner_actor(request)},
        stream_dir=service.state_root / "oracle-streams",
        launch=False,
        conversation_id=conversation_id,
        message=str(body.get("message", "")),
        actor=_owner_actor(request),
        **amendment,
    )
    request._send_json({"job_id": job}, status=202)
    deps.jobs.launch(job)
    return None


def _post_browser_job_retry(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    route = urlsplit(request.path).path
    job_id = route.split("/")[-2]
    job = deps.retry_job(job_id)
    request._send_json(job or {
        "error": {"code": "planning.job_not_found", "detail": ""}},
        status=202 if job else 404)
    if job:
        deps.jobs.launch(job_id)
    return None


def _post_browser_job_dismiss(request, service, _parsed, _match) -> None:
    deps = _route_deps(request)
    route = urlsplit(request.path).path
    job_id = route.split("/")[-2]
    job = deps.dismiss_job(job_id)
    return request._send_json(job or {
        "error": {"code": "planning.job_not_found", "detail": ""}},
        status=200 if job else 404)


def _post_browser_mission_approve(request, service, _parsed, _match) -> None:
    body = _post_ctx(request).body
    mission_id = urlsplit(request.path).path.split("/")[-2]
    result = service.approve(
        mission_id=mission_id,
        digest=str(body.get("digest", "")),
        base_commit=str(body.get("base_commit", "")),
        approver=_owner_actor(request),
        override_preflight=body.get("override_preflight") is True,
        preflight_override_reason=body.get("preflight_override_reason"),
    )
    _wake_brain(request)
    return request._send_json(result)


def _post_browser_decision_answer(request, service, _parsed, _match) -> None:
    result, status = _answer_decision_from_body(
        service, _post_ctx(request).body, decision_id=urlsplit(request.path).path.split("/")[-2],
        approver=_owner_actor(request), channel=_browser_answer_channel(request))
    _wake_brain(request)
    return request._send_json(result, status=status)


def _post_browser_decision_group_answer(request, service, _parsed, _match) -> None:
    body = _post_ctx(request).body
    result, status = review_queue.answer_group(
        service, body.get("group_id"), body.get("answers"),
        approver=_owner_actor(request), channel=_browser_answer_channel(request))
    if result.get("answered"):
        _wake_brain(request)
    return request._send_json(result, status=status)


def _post_browser_mission_run(request, service, _parsed, _match) -> None:
    route = urlsplit(request.path).path
    mission_id = route.split("/")[-2]
    result = service.start_run(mission_id=mission_id)
    _wake_brain(request)
    return request._send_json(result)


def _post_browser_mission_cancel(request, service, _parsed, _match) -> None:
    body = _post_ctx(request).body
    route = urlsplit(request.path).path
    mission_id = route.split("/")[-2]
    result = service.cancel(
        mission_id, superseded_by=body.get("superseded_by"),
        reason=body.get("reason"))
    _wake_brain(request)
    return request._send_json(result)


def _post_browser_mission_retry_delivery(request, service, _parsed, _match) -> None:
    route = urlsplit(request.path).path
    mission_id = route.split("/")[-2]
    result = service.retry_delivery(mission_id)
    _wake_brain(request)
    return request._send_json(result)


def _post_browser_mission_retry_pipeline(request, service, _parsed, _match) -> None:
    route = urlsplit(request.path).path
    mission_id = route.split("/")[-2]
    from .storage.failed_pipeline import route as retry_pipeline
    result = retry_pipeline(service, mission_id)
    _wake_brain(request)
    return request._send_json(result)


def _post_browser_mission_retry_run(request, service, _parsed, _match) -> None:
    route = urlsplit(request.path).path
    mission_id = route.split("/")[-2]
    result = service.retry_run(mission_id)
    _wake_brain(request)
    return request._send_json(result)


def _post_browser_merge_delegation(request, service, _parsed, _match) -> None:
    body = _post_ctx(request).body
    return request._send_json(service.merge_grants.set(
        active=bool(body.get("active")),
        scope=str(body.get("scope", "")),
        granted_by=_owner_actor(request),
        repos=[str(r) for r in body.get("repos") or []],
    ))


def _post_revoke_ratification_grant(request, service, _parsed, match) -> None:
    if not getattr(request, '_native_browser_owner', True):
        return request._send_json({"error": "brain.owner_required"}, status=403)
    try:
        result = brain_trust.revoke_ratification_grant(
            service.graph, unquote(match.group(1)), _owner_actor(request))
    except brain_trust.MissionGradeError as exc:
        return request._send_json({"error": exc.code, "detail": exc.detail},
                                  status=404 if exc.code.endswith("grant_not_found") else 400)
    request._send_json(result)


def _post_prepare_recommendation(request, service, _parsed, match) -> None:
    """Bind one current delegation recommendation to an owner Decision card;
    answering it goes through the ordinary decision answer routes."""
    body = _post_ctx(request).body
    result = delegations.prepare_recommendation(
        service, unquote(match.group(1)), actor=_owner_actor(request), proposal=body.get("recommendation"))
    request._send_json(result, status=201 if result["created"] else 200)


def _post_browser_policy(request, service, _parsed, match) -> None:
    deps = _route_deps(request)
    body = _post_ctx(request).body
    if "value" not in body:
        return request._send_json(
            {"error": "invalid_request",
             "detail": "value is required"}, status=400)
    policy_key = unquote(match.group(1))
    actor = request.headers.get(TS_LOGIN_HEADER) or "web"
    from .approval_binding import stranded_by_policy_change
    stranded = stranded_by_policy_change(service, policy_key)
    try:
        policy_api.set_value(
            policy_key, body["value"], actor,
            graph=service.graph)
    except PolicyError as exc:
        return request._send_json(
            {"error": exc.code,
             "detail": exc.detail or ""},
            status=_policy_error_status(exc))
    requeued = requeue(service, stranded, policy_key=policy_key, actor=actor)
    if deps.brain_runtime is not None and policy_key.startswith("brain."):
        deps.brain_runtime.reconfigure(force=True)
    return request._send_json(with_requeued(policy_projection(service)[policy_key], requeued))


def _post_browser_mission_merge(request, service, _parsed, _match) -> None:
    route = urlsplit(request.path).path
    mission_id = route.split("/")[-2]
    result = service.merge_delivered(
        mission_id,
        delegated_by=_owner_actor(request),
    )
    _wake_brain(request)
    return request._send_json(result)


# Auth classes for webhook / push (identity-gated elsewhere).
_AUTH_WEBHOOK = "webhook"
_AUTH_PUSH = "push"
_AUTH_ACT = "act"

# Declarative POST table: (method, pattern, handler, auth_class).
# Order within each auth class is significant for overlapping patterns.
_POST_ROUTES = (
    ("POST", re.compile(r"/api/v1/brain/ratification-grants/([^/]+)/revoke"),
     _post_revoke_ratification_grant, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/delegations/recommendations/([^/]+)/prepare"),
     _post_prepare_recommendation, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/deliver"), build_delivery.post, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/missions/([^/]+)/deliver"), build_delivery.post, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/tool-interrupts/([^/]+)/answer"), tool_interrupt_http.http_post, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/tool-interrupts/([^/]+)/answer"), tool_interrupt_http.http_post, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/tool-interrupts/([^/]+)/submit"), tool_interrupt_http.http_submit, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/tool-interrupts/([^/]+)/submit"), tool_interrupt_http.http_submit, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/owner-effort"), owner_effort.http_post, _AUTH_AGENT),
    ("POST", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/escaped-defects"), owner_effort.http_post_escaped_defect, _AUTH_AGENT),
    ("POST", re.compile(AGENT_API_PREFIX + r"/missions/([^/]+)/false-blocks"), owner_effort.http_post_false_block, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/missions/([^/]+)/owner-effort"), owner_effort.http_post, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/review-threads"), review_threads.http_post, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/builds/([^/]+)/review-threads"), review_threads.http_post, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/review-threads/([^/]+)/mark"), review_threads.http_post, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/builds/([^/]+)/review-threads/([^/]+)/mark"), review_threads.http_post, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/review-(drafts|feedback)"), review_threads.http_drafts, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/builds/([^/]+)/review-(drafts|feedback)"), review_threads.http_drafts, _AUTH_BROWSER),
    ("POST", re.compile(AGENT_API_PREFIX + r"/builds/([^/]+)/review-drafts/([^/]+)/(submit|discard)"),
     review_threads.http_drafts, _AUTH_AGENT),
    ("POST", re.compile(r"/api/v1/builds/([^/]+)/review-drafts/([^/]+)/(submit|discard)"),
     review_threads.http_drafts, _AUTH_BROWSER),
    # -- public webhook (HMAC; no cockpit identity) ------------------------
    ("POST", "/api/v1/github/webhook", _post_github_webhook, _AUTH_WEBHOOK),
    # -- notification-action capability (the nonce itself is the auth) -----
    ("POST", re.compile(r"/act/([^/]+)"), _post_act_capability, _AUTH_ACT),
    # -- push registration (bearer FULL_SCOPE after identity) --------------
    ("POST", "/api/v1/push/devices", _post_push_devices, _AUTH_PUSH),
    # -- agent API (bearer FULL_SCOPE + idempotency envelope) --------------
    ("POST", AGENT_API_PREFIX + "/brain/message",
     _post_agent_brain_message, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/brain/missions/([^/]+)/grade"),
     _post_agent_brain_mission_grade, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/repos/link",
     _post_agent_repos_link, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/ideas",
     _post_agent_ideas, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/specs",
     _post_agent_specs, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/backlog",
     _post_agent_backlog, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/work",
     _post_agent_work, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/work/([^/]+)/revisions"),
     _post_agent_work_revisions, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX
        + r"/work/([^/]+)/suggestions/([^/]+)/accept"),
     _post_agent_work_accept, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/work/([^/]+)/undo"),
     _post_agent_work_undo, _AUTH_AGENT),
    ("POST", re.compile(AGENT_API_PREFIX + r"/work/([^/]+)/handle"),
     _post_agent_work_handle, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/hosts/([^/]+)/engines/([^/]+)/requalify"),
     _post_agent_host_requalify, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/memories",
     _post_agent_memories, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/landing-records",
     _post_agent_landing_records, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/backlog/([^/]+)/plan"),
     _post_agent_backlog_plan, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/backlog/([^/]+)/retire"),
     _post_agent_backlog_retire, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/backlog/([^/]+)/defer"),
     _post_agent_backlog_defer, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/projects", _post_agent_projects, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/attention", system_health.http_post, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/questions", _post_agent_question, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/conversations/([^/]+)/reply"),
     _post_agent_conversation_reply, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/jobs/([^/]+)/retry"),
     _post_agent_job_retry, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/jobs/([^/]+)/dismiss"),
     _post_agent_job_dismiss, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/jobs/([^/]+)/reconcile"),
     _post_agent_job_reconcile, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/missions/([^/]+)/approve"),
     _post_agent_mission_approve, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX
        + r"/missions/([^/]+)/(run|cancel|retry-run|retry-pipeline|retry-delivery|accept-result)"),
     _post_agent_mission_command, _AUTH_AGENT),
    ("POST", re.compile(
        AGENT_API_PREFIX + r"/decisions/([^/]+)/answer"),
     _post_agent_decision_answer, _AUTH_AGENT),
    ("POST", re.compile(AGENT_API_PREFIX + r"/policy/([^/]+)"),
     _post_agent_policy, _AUTH_AGENT),
    ("POST", AGENT_API_PREFIX + "/notifications/preferences", push.post_preferences, _AUTH_AGENT),
    ("POST", "/api/v1/notifications/preferences", push.post_preferences, _AUTH_BROWSER),
    # -- browser / CSRF (identity + CSRF; work/handle may use bearer) ------
    ("POST", "/api/v1/brain/message",
     _post_browser_brain_message, _AUTH_BROWSER),
    ("POST", "/api/v1/repos/link",
     _post_browser_repos_link, _AUTH_BROWSER),
    ("POST", "/api/v1/work", _post_browser_work, _AUTH_BROWSER),
    ("POST", re.compile(
        r"/api/v1/work/([^/]+)/visual-versions/"
        r"([^/]+)/known-good"),
     _post_browser_visual_known_good, _AUTH_BROWSER),
    ("POST", re.compile(
        r"/api/v1/work/([^/]+)/visual-versions/"
        r"([^/]+)/restore"),
     _post_browser_visual_restore, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/work/([^/]+)/visual-versions"),
     _post_browser_visual_capture, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/work/([^/]+)/revisions"),
     _post_browser_work_revisions, _AUTH_BROWSER),
    ("POST", re.compile(
        r"/api/v1/work/([^/]+)/suggestions/([^/]+)/accept"),
     _post_browser_work_accept, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/work/([^/]+)/undo"),
     _post_browser_work_undo, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/work/([^/]+)/handle"),
     _post_browser_work_handle, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/library/materials/([0-9a-f]{32})/(?:reviews|idea-draft(?:/(?:link-existing|promotion))?)"),
     post_review, _AUTH_BROWSER),
    *review_routes('POST'),
    ("POST", "/api/v1/ideas", _post_browser_ideas, _AUTH_BROWSER),
    ("POST", "/api/v1/backlog", _post_browser_backlog, _AUTH_BROWSER),
    ("POST", _PathSuffix("/retire", "/api/v1/backlog/"),
     _post_browser_backlog_retire, _AUTH_BROWSER),
    ("POST", _PathSuffix("/plan", "/api/v1/backlog/"),
     _post_browser_backlog_plan, _AUTH_BROWSER),
    ("POST", _PathSuffix("/reply", "/conversations/"),
     _post_browser_conversation_reply, _AUTH_BROWSER),
    ("POST", _PathSuffix("/retry", "/api/v1/jobs/"),
     _post_browser_job_retry, _AUTH_BROWSER),
    ("POST", _PathSuffix("/dismiss", "/api/v1/jobs/"),
     _post_browser_job_dismiss, _AUTH_BROWSER),
    ("POST", _PathSuffix("/approve", "/missions/"),
     _post_browser_mission_approve, _AUTH_BROWSER),
    ("POST", "/api/v1/decision-groups/answer",
     _post_browser_decision_group_answer, _AUTH_BROWSER),
    ("POST", _PathSuffix("/answer", "/decisions/"),
     _post_browser_decision_answer, _AUTH_BROWSER),
    ("POST", _PathSuffix("/run", "/missions/"),
     _post_browser_mission_run, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/missions/([^/]+)/accept-result"), result_acceptance.post, _AUTH_BROWSER),
    ("POST", _PathSuffix("/cancel", "/missions/"),
     _post_browser_mission_cancel, _AUTH_BROWSER),
    ("POST", _PathSuffix("/retry-delivery", "/missions/"),
     _post_browser_mission_retry_delivery, _AUTH_BROWSER),
    ("POST", _PathSuffix("/retry-pipeline", "/missions/"),
     _post_browser_mission_retry_pipeline, _AUTH_BROWSER),
    ("POST", _PathSuffix("/retry-run", "/missions/"),
     _post_browser_mission_retry_run, _AUTH_BROWSER),
    ("POST", "/api/v1/settings/merge-delegation",
     _post_browser_merge_delegation, _AUTH_BROWSER),
    ("POST", re.compile(r"/api/v1/policy/([^/]+)"),
     _post_browser_policy, _AUTH_BROWSER),
    ("POST", _PathSuffix("/merge", "/missions/"),
     _post_browser_mission_merge, _AUTH_BROWSER),
)


def _bounded_text(value: object, limit: int) -> str | None:
    if value is None:
        return None
    return str(value)[:limit]


def compact_mission_page(page: dict) -> dict:
    """Phone-sized rows while preserving the canonical page envelope."""
    rows = []
    for source in page["missions"]:
        admission = source.get("admission")
        if isinstance(admission, dict):
            admission = {
                key: admission.get(key) for key in (
                    "status", "kind", "provisional", "position", "entered_at",
                    "wait_age_seconds", "holder_ref")
                if admission.get(key) is not None
            } | {"reason": _bounded_text(admission.get("reason"), 240)}
        mission_ref = source.get("mission_ref")
        if isinstance(mission_ref, dict):
            mission_ref = {
                **mission_ref,
                "label": _bounded_text(mission_ref.get("label"), 160),
            }
        recovery = source.get("recovery_hint")
        if isinstance(recovery, dict):
            recovery = {
                "recommended_action": recovery.get("recommended_action"),
                "reason": _bounded_text(recovery.get("reason"), 240),
            }
        repository = source.get("repository") or {}
        rows.append({
            "mission_id": source.get("mission_id"),
            "mission_ref": mission_ref,
            "state": source.get("state"),
            "displayed_state": source.get("displayed_state"),
            "superseded_by": source.get("superseded_by"),
            "merged": source.get("merged"),
            "blocked_reason": _bounded_text(source.get("blocked_reason"), 240),
            "goal": _bounded_text(source.get("goal"), 160),
            "repository": {
                "root": _bounded_text(repository.get("root"), 240) or "",
                "slug": _bounded_text(repository.get("slug"), 80) or "",
            },
            "engine": source.get("engine"),
            "execution_host": source.get("execution_host"),
            "execution_role": source.get("execution_role"),
            "admission": admission,
            "event_count": source.get("event_count"),
            "updated_at": source.get("updated_at"),
            "recovery_hint": recovery,
        })
    return {**page, "missions": rows}


def lean_mission_page(page: dict) -> dict:
    """Minimal mission rows for bandwidth-constrained collection clients."""
    rows = []
    for source in page["missions"]:
        displayed_state = source.get("displayed_state")
        mission_ref = source.get("mission_ref")
        if isinstance(mission_ref, dict):
            mission_ref = {
                **mission_ref,
                "label": _bounded_text(mission_ref.get("label"), 40),
            }
        rows.append({
            "mission_id": source.get("mission_id"),
            "mission_ref": mission_ref,
            "goal": _bounded_text(source.get("goal"), 40),
            "state": source.get("state"),
            "displayed_state": displayed_state,
            "engine": source.get("engine"),
            "updated_at": source.get("updated_at"),
            "needs_you": str(displayed_state or "").upper()
                in {"SPEC_READY", "RECOVERY_REQUIRED"},
        })
    return {**page, "missions": rows}


def agent_doctor_projection(service: MissionService) -> dict:
    """One bounded local/cached projection shared by both doctor APIs."""
    configured = set(getattr(service, "engines", {})) | set(
        getattr(service, "transports", {})
    )
    inventory = getattr(service, "engine_inventory", frozenset(configured))
    if not getattr(service, "_engine_inventory_explicit", False):
        inventory = frozenset(set(inventory) | configured)
    now = time.time()
    # MissionService.engine_capabilities() may hydrate its canary cache from
    # every historical Event on first use. Shallow doctor instead reuses the
    # same pure capability policy with bounded in-memory auth observations and
    # an explicit unobserved canary state.
    capabilities = build_engine_capability_table(
        configured_engines=configured,
        discovered_engines=inventory,
        disabled_engines=getattr(service, "disabled_engines", frozenset()),
        startup_observed_at=getattr(
            service, "engine_inventory_observed_at", now,
        ),
        auth_observations=cached_auth_table(service.graph, now=now),
        canary_observations={},
        quota_observations=getattr(
            service, "_engine_quota_observations", {},
        ),
        now=now,
    )
    return shallow_diagnose(
        service.graph,
        root=service.state_root,
        engine_capabilities=capabilities,
    )


def compact_cockpit_decision(decision: dict) -> dict:
    """The complete, deliberately narrow card-answering decision contract."""
    return {
        "decision_id": decision.get("decision_id"),
        "kind": decision.get("kind"),
        "title": _bounded_text(decision.get("title"), 160),
        "why_now": _bounded_text(decision.get("why_now"), 200),
        "options": list(decision.get("options") or []),
        "option_labels": {
            str(key): _bounded_text(value, 80)
            for key, value in (decision.get("option_labels") or {}).items()
        },
        "option_effects": {
            str(key): _bounded_text(value, 160)
            for key, value in (decision.get("option_effects") or {}).items()
        },
        "default": _bounded_text(decision.get("default"), 120),
        "consequence_if_ignored": _bounded_text(
            decision.get("consequence_if_ignored"), 160),
        "mission_id": decision.get("mission_id"),
        "mission_goal": _bounded_text(decision.get("mission_goal"), 120),
        "pr_number": decision.get("pr_number"),
        "pr_url": decision.get("pr_url"),
        # fix_exhausted_disposition cards are answerable only with the
        # recorded recovery action; dropping it made them dead ends
        # (review round five). Compact form, same bounds as missions.
        "recovery_hint": (
            {
                "recommended_action": hint.get("recommended_action"),
                "reason": _bounded_text(hint.get("reason"), 240),
            }
            if isinstance((hint := decision.get("recovery_hint")), dict)
            else None
        ),
        "created_at": decision.get("created_at"),
    }


def compact_cockpit_backlog(idea: dict) -> dict:
    """The complete, deliberately narrow queued-Idea snapshot contract."""
    return {
        "idea_id": idea.get("idea_id"),
        "text": _bounded_text(idea.get("text"), 200),
        "status": idea.get("status"),
        "repository_root": _bounded_text(idea.get("repository_root"), 120),
        "tags": list(idea.get("tags") or []),
        "created_at": idea.get("created_at"),
    }


def _fleet_hosts(service: MissionService) -> dict:
    """Project held pair evidence without a transport: never probes a host."""
    return diagnose_hosts(
        service.state_root, None, graph=service.graph,
        bindings=getattr(service, "_remote_canary_bindings", {}),
        parking=getattr(service, "_remote_parking", {}))


def fleet_doctor_projection(
    service: MissionService, capabilities: dict[str, dict],
) -> dict:
    """Compact cached Fleet health; never invokes full doctor or a probe."""
    from .storage.runtime_health import descriptor
    graph_db = descriptor(service)
    graph_ok = graph_db['canonical'] and graph_db['exists']
    quota = _github_quota(service.graph, time.time())
    findings = []
    if not graph_ok:
        findings.append({
            "code": "graph.degraded", "severity": "error",
            "detail": "Canonical graph storage is missing or non-canonical.",
        })
    for engine, capability in sorted(capabilities.items()):
        eligibility = capability.get("eligibility") or {}
        if not eligibility.get("admission"):
            reason = (
                eligibility.get("reason")
                or capability.get("reason_code")
                or capability.get("reason")
                or capability.get("state")
                or "cached capability does not permit admission"
            )
            findings.append({
                "code": "engine.unavailable", "severity": "warning",
                "detail": f"{engine}: {str(reason)[:200]}",
            })
    if quota.get("status") in {"degraded", "exhausted", "deferred"}:
        findings.append({
            "code": "github.quota", "severity": "warning",
            "detail": str(
                quota.get("reason")
                or "GitHub work is constrained by the last cached quota observation"
            )[:240],
        })
    parked = getattr(service, "_remote_parking", {}) or {}
    for (host, engine), reason in list(parked.items())[:10]:
        findings.append({
            "code": "host.parked", "severity": "warning",
            "detail": f"{host}/{engine}: {str(reason)[:180]}",
        })
    findings = findings[:20]
    compact = {
        "healthy": not findings,
        "findings": findings,
        "usage": {"observed_cost_usd": 0.0, "observed_tokens": 0},
        "github_quota": quota,
    }
    # Fleet is a separate, explicitly stable endpoint. Keep its pre-existing
    # base projection rather than inheriting browser/agent shallow semantics.
    root = service.state_root
    executables = {}
    for name, fallbacks in {
        "codex": ("~/.local/bin/codex",),
        "claude": ("~/.local/bin/claude",),
        "opencode": ("~/.opencode/bin/opencode",),
        "kimi": ("~/.kimi-code/bin/kimi",),
        "muse": ("~/.local/bin/muse",),
        "gh": ("/opt/homebrew/bin/gh", "/usr/local/bin/gh"),
        "git": ("/usr/bin/git",),
    }.items():
        found = shutil.which(
            name,
            path="/usr/local/bin:/opt/homebrew/bin:" + os.environ.get("PATH", ""),
        )
        executables[name] = found or next(
            (
                str(Path(path).expanduser())
                for path in fallbacks
                if Path(path).expanduser().is_file()
            ),
            None,
        )
    fleet_base = {
        "version": __version__,
        "package_path": Path(__file__).resolve().parent.as_posix(),
        "state_root": root.as_posix(),
        "state_root_exists": root.is_dir(),
        "executables": executables,
        "graph_db": graph_db,
        "github_quota": quota,
        "hosts": _fleet_hosts(service),
        "chain": {
            "status": "deferred",
            "healthy": None,
            "detail": "full integrity verification deferred",
        },
        "integrity_deferred": True,
    }
    return {
        **fleet_base,
        **compact,
        "engine_capabilities": capabilities,
        "engine_auth": _legacy_engine_auth(capabilities),
    }


def _served_build() -> dict[str, object]:
    configured = os.environ.get(BUILD_COMMIT_ENV, "").strip().lower() or None
    repository = Path(__file__).resolve().parents[1]
    try:
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=repository, check=True, text=True,
                capture_output=True,
            ).stdout.strip().lower()

        commit = git("rev-parse", "HEAD")
        tree = git("show", "-s", "--format=%T", "HEAD")
        dirty = bool(git(
            "status", "--porcelain", "--untracked-files=all",
            "--ignored=matching",
        ))
    except (OSError, subprocess.SubprocessError):
        return _image_build(repository, configured)
    valid = bool(_COMMIT_RE.fullmatch(commit) and _COMMIT_RE.fullmatch(tree))
    expected_match = configured is None or configured == commit
    exact = valid and not dirty and expected_match
    reason = None
    if not valid:
        reason = "git_identity_invalid"
    elif dirty:
        reason = "checkout_dirty"
    elif not expected_match:
        reason = "expected_commit_mismatch"
    return {
        "commit": commit if valid else None,
        "tree": tree if valid else None,
        "exact": exact,
        "expected_match": expected_match,
        "reason": reason,
    }


def _image_build(repository: Path, configured: str | None) -> dict[str, object]:
    """A hosted image has no git checkout; its build stamp names the clean commit it was built from."""
    unavailable = {"commit": None, "tree": None, "exact": False,
                   "reason": "git_identity_unavailable"}
    try:
        stamp = json.loads((repository / IMAGE_BUILD_STAMP).read_text())
    except (OSError, ValueError):
        return unavailable
    stamp = stamp if isinstance(stamp, dict) else {}
    commit = str(stamp.get("commit") or "").lower()
    tree = str(stamp.get("tree") or "").lower()
    if not (_COMMIT_RE.fullmatch(commit) and _COMMIT_RE.fullmatch(tree)):
        return {**unavailable, "reason": "image_stamp_invalid"}
    expected_match = configured is None or configured == commit
    return {"commit": commit, "tree": tree, "exact": expected_match,
            "expected_match": expected_match, "source": "image_stamp",
            "reason": None if expected_match else "expected_commit_mismatch"}


def _served_deployment(build: dict) -> dict | None:
    image = re.fullmatch(r"\S+@(sha256:[0-9a-f]{64})", os.environ.get("FLY_IMAGE_REF", ""))
    machine = os.environ.get("FLY_MACHINE_ID", "")
    if (build.get("exact") is not True or build.get("expected_match") is not True
            or not all(_COMMIT_RE.fullmatch(str(build.get(key, ""))) for key in ("commit", "tree"))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", machine) or image is None):
        return None
    return {"commit": build["commit"], "tree": build["tree"],
            "image_digest": image[1], "machine_id": machine,
            "instance_id": _SERVED_INSTANCE_ID}


def policy_identity(root: Path | None = None) -> dict[str, object]:
    """Digest effective values and every declared enforcement semantic."""
    store = (
        policy_api.PolicyStore(policy_api.policy_path(root))
        if root is not None else policy_api._store()
    )
    entries: dict[str, object] = {}
    for key, entry in sorted(policy_api.REGISTRY.items()):
        entries[key] = {
            "type": entry.type,
            "default": entry.default,
            "effective": store.get_raw(key),
            "bounds": _policy_bounds_json(entry.bounds),
            "category": entry.category,
            "description": entry.description,
            "risk_note": entry.risk_note,
            "requires_restart": entry.requires_restart,
            "safety_floor": entry.safety_floor,
        }
    encoded = json.dumps(
        {"schema_version": 1, "entries": entries},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return {
        "status": "ready",
        "digest": "sha256:" + hashlib.sha256(encoded).hexdigest(),
    }


def default_planning_engine(service: MissionService) -> str:
    """A live planning engine for requests that name none.

    The web Build handoff used to hardcode codex, which routed every
    creator Build into a dead engine whenever codex was out of credits
    (dogfood 2026-07-27). Preference follows the owner's vendor order
    (2026-10-07): claude first when its canary passes, then codex, grok,
    muse, kimi; the first canary-live planner wins. With no live canary
    information the fallback is claude when it is configured, else codex.
    """
    from .engine_health import cached_canary_table, canary_is_stale

    engines = getattr(service, "engines", {}) or {}
    fallback = "claude" if "claude" in engines else "codex"
    try:
        table = cached_canary_table(service.graph)
    except Exception:
        return fallback
    for name in ("claude", "codex", "grok", "muse", "kimi"):
        if name not in engines:
            continue
        canary = dict(table.get(name) or {})
        if bool(canary.get("passed")) and not canary_is_stale(canary):
            return name
    return fallback


def _canary_dependency(service: MissionService) -> dict[str, object]:
    from .engine_health import (
        readiness_canary_table, canary_passed, readiness_targets, startup_gated,
        CANARY_ENGINE_IDS, canary_is_stale,
    )

    targets = readiness_targets(service)
    for engine in sorted(CANARY_ENGINE_IDS.intersection(getattr(service, "engines", {}) or {})):
        targets.setdefault(engine, "unavailable")
    availability_observed_at = time.time()
    if not targets:
        return {
            "status": "not_configured", "configured": 0, "failed": 0,
            "healthy_execution_engines": 0, "engines": [],
        }
    if startup_gated(service, targets):
        return {
            "status": "starting", "configured": len(targets), "failed": 0,
            "healthy_execution_engines": 0,
            "engines": [
                {"engine": engine, "state": "unobserved"} for engine in targets
            ],
        }
    table = readiness_canary_table(service.graph)
    def provider_row(engine, canary):
        provider_passed = bool(canary.get("passed")) and not canary_is_stale(canary)
        row = {
            "engine": engine,
            "state": "healthy" if provider_passed else "unhealthy",
            "passed": provider_passed,
            "latency_ms": max(0, int(canary.get("latency_ms") or 0)),
            "observed_at": canary.get("observed_at"),
            "readiness_source": "engine_canary",
        }
        if not provider_passed:
            row["failure_kind"] = str(
                canary.get("failure_kind") or
                ("stale" if canary else "unobserved")
            )[:40]
            row["error"] = str(
                canary.get("error") or
                ("canary observation is stale" if canary
                 else "canary has no observation")
            )[:240]
        return row
    def registry_row(engine, passed, provider):
        row = {"engine": engine, "state": "healthy" if passed else "unhealthy",
               "passed": passed, "readiness_source": "fly_host_registry",
               "availability_state": targets[engine],
               "availability_observed_at": availability_observed_at,
               "observed_at": None, "latency_ms": None, "canary_observation": provider}
        if not passed:
            row.update(failure_kind="fly_host_unavailable", error="no available unparked Fly host")
        return row
    rows = []
    healthy = 0
    for engine in sorted(targets):
        canary = dict(table.get(engine) or {})
        passed = canary_passed(service, engine, canary, targets[engine])
        if passed:
            healthy += 1
        row = provider_row(engine, canary)
        if targets[engine] is not None:
            row = registry_row(engine, passed, row)
        rows.append(row)
    failed = len(targets) - healthy
    return {
        "status": "healthy" if failed == 0 else "degraded",
        "configured": len(targets),
        "failed": failed,
        "healthy_execution_engines": healthy,
        "engines": rows,
    }


def readiness_projection(
    service: MissionService, *, build: dict[str, object],
    policy: dict[str, object], canaries: dict[str, object],
    started_at: float | None = None, probe=None,
) -> dict[str, object]:
    """Bounded local release identity; never invokes doctor or remote probes."""
    started = time.perf_counter() if started_at is None else started_at
    from .engine_health import (_cache_key, _canary_cache, _canary_cache_fresh,
                                _canary_lock, canary_is_stale, CANARY_CACHE_REFRESH_SECONDS)
    from .storage.runtime_health import readiness_reads
    # The dependency already read observations. Only inspect cache provenance
    # here; a second durable read could disagree and double the query budget.
    key = _cache_key(service.graph)
    with _canary_lock:
        cache_state = "fresh" if (_canary_cache_fresh(key, time.time())
                                  and _canary_cache.get(key)) else "stale"
    def present_registry(observation):
        row = {**observation, "cache_state": "not_applicable", "observed_at": None,
               "latency_ms": None, "canary_observation": present_canary(
                   observation.get("canary_observation") or {})}
        observed = row.get("availability_observed_at")
        fresh = type(observed) in (int, float) and not canary_is_stale(
            {"observed_at": observed}, max_age=CANARY_CACHE_REFRESH_SECONDS)
        if not fresh or row.get("availability_state") != "available":
            row.update(state="unhealthy", passed=False)
        if not fresh:
            row.update(failure_kind="unobserved", error="no fresh Fly host availability observation")
        return row
    def present_canary(observation):
        if observation.get("readiness_source") == "fly_host_registry":
            return present_registry(observation)
        row = {**observation, "cache_state": cache_state}
        if canary_is_stale(row):
            row.update(state="unobserved", passed=False,
                       failure_kind="unobserved", error="no fresh canary observation is available")
        elif row.get("failure_kind") == "stale":
            row["failure_kind"] = "unknown"
        if row.get("error") == "canary observation is stale":
            row["error"] = "canary failed"
        return row
    engine_rows = list(map(present_canary, canaries.get("engines") or []))
    graph_status, actual_schema, expected_schema, admission, freshness = readiness_reads(service, probe)
    state_compatible = graph_status == "ready" and actual_schema == expected_schema
    def healthy_count(rows):
        return sum(row.get("state") == "healthy" and row.get("passed") is True for row in rows)
    def capacity_summary():
        status = str(canaries.get("status") or "unknown")
        healthy = healthy_count(engine_rows)
        supplied = canaries.get("healthy_execution_engines")
        if type(supplied) is not int or supplied != healthy_count(canaries.get("engines") or []) or (status == "not_configured" and engine_rows):
            status = "unavailable"
        elif status in {"healthy", "degraded"}:
            status = "healthy" if engine_rows and healthy == len(engine_rows) else "degraded"
        return healthy, status
    healthy_execution_engines, canary_status = capacity_summary()
    has_capacity = (canary_status == "not_configured"
                    or type(healthy_execution_engines) is int and healthy_execution_engines > 0)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    within_budget = elapsed_ms <= 100
    ready = all((build.get("exact") is True, state_compatible,
                 policy.get("status") == "ready",
                 canary_status in {"healthy", "degraded", "not_configured"},
                 has_capacity, within_budget, freshness["fresh"]))
    return {
        "status": "ready" if ready else "not_ready",
        "observed_at": utc_now(), **admission, "probe": freshness,
        "build": build, "deployment": _served_deployment(build), "policy": policy,
        "state": {"status": graph_status, "compatible": state_compatible,
                  "schema_version": actual_schema, "expected_schema_version": expected_schema},
        "critical_dependencies": {
            "graph": graph_status,
            "policy": "ready" if policy.get("status") == "ready" else "unavailable",
            "startup_canaries": "starting" if canary_status == "starting" else "complete",
            "engine_canaries": canary_status, "probe": freshness["status"],
        },
        "healthy_execution_engines": healthy_execution_engines, "engine_canaries": engine_rows,
        "elapsed_ms": elapsed_ms, "latency_slo": "met" if within_budget else "failed",
    }
EVENT_PAGE_DEFAULT = 100
EVENT_PAGE_MAX = 500
FAST_CLEANUP_INTERVAL_SECONDS = 300.0
DRAFT_OBSERVE_FAILURE_THRESHOLD = 3


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant {value} is not allowed")


def _policy_bounds_json(bounds: object) -> object:
    """JSON-safe form of a Policy.bounds value (tuple/frozenset → list)."""
    if bounds is None:
        return None
    if isinstance(bounds, frozenset):
        return sorted(bounds)
    if isinstance(bounds, tuple):
        return list(bounds)
    return bounds


def policy_projection(service: MissionService) -> dict:
    """Full typed policy registry: value, metadata, modified, last_changed.

    ``last_changed`` is ``{actor, at, old}`` from the newest
    ``policy.changed`` Event for that key, or ``null`` when never changed.
    """
    store = policy_api._store()
    diagnostics = store.diagnostics()
    last_by_key: dict[str, dict] = {}
    from .storage.node_reads import latest_policy_changes
    changes = latest_policy_changes(service.graph)
    for node in changes:
        payload = node.payload or {}
        if payload.get("kind") != policy_api.EVENT_KIND:
            continue
        key = payload.get("key")
        if not isinstance(key, str) or key in last_by_key:
            continue
        last_by_key[key] = {
            "actor": payload.get("actor"),
            "at": node.created_at,
            "old": payload.get("old"),
        }
    out: dict[str, dict] = {}
    for key, entry in policy_api.REGISTRY.items():
        value = store.get_raw(key)
        diagnostic = diagnostics.get(key)
        default = entry.default
        if isinstance(default, list):
            default = list(default)
        risk_note = entry.risk_note
        if diagnostic is not None:
            risk_note = (
                f"{risk_note} Rejected override: "
                f"{diagnostic['code']}:{diagnostic['detail']}."
            ).strip()
        out[key] = {
            "value": value,
            "default": default,
            "type": entry.type,
            "bounds": _policy_bounds_json(entry.bounds),
            "category": entry.category,
            "description": entry.description,
            "risk_note": risk_note,
            "requires_restart": entry.requires_restart,
            "safety_floor": entry.safety_floor,
            "modified": value != default,
            "last_changed": last_by_key.get(key),
        }
    return out


def cockpit_fleet_projection(service: MissionService) -> dict:
    """Truthful, read-only command-center projection of execution capacity.

    A lease-holding RUNNING, VERIFYING, or REVIEWING mission consumes one
    slot. Attribution follows the canonical Mission.engine value, with the
    recorded execution mix as a compatibility fallback; absence is explicit
    instead of silently becoming ``codex``. The service's
    ``engine-capability.v1`` table is the sole health and eligibility
    authority. Existing flattened health/canary fields remain wire-compatible
    projections of that record.
    """
    slot_consumers = service.list_missions(
        states=("RUNNING", "VERIFYING", "REVIEWING"))
    attributed = []
    used_by_engine: dict[str, int] = {}
    for row in slot_consumers:
        node = service.graph.require(str(row["mission_id"]))
        payload = node.payload
        engine = payload.get("engine")
        if not engine:
            engine = (payload.get("engine_mix") or {}).get("execution")
        engine = str(engine or "unknown")
        used_by_engine[engine] = used_by_engine.get(engine, 0) + 1
        attributed.append({
            "mission_id": row["mission_id"], "goal": row.get("goal", ""),
            "engine": engine, "state": row.get("state"),
            "stage": str(row.get("phase") or row.get("stage") or "RUN").upper(),
        })
    engine_names = set(service.engines) | set(service.engine_slots) | set(used_by_engine)
    capabilities = service.engine_capabilities()
    engines = []
    for engine in sorted(engine_names):
        configured = engine in service.engines
        capacity = (
            service._admission_controller()._engine_slot_cap(engine, record_degradation=False) if configured else 0)
        used = used_by_engine.get(engine, 0)
        capability = capabilities.get(engine) or {}
        capability_state = str(
            capability.get("state") or
            ("unavailable" if not configured else "unobserved"))
        health = {
            "available": "available",
            "unhealthy": "unhealthy",
            "cooldown": "unhealthy",
            "unobserved": "unobserved",
            "disabled": "unavailable",
            "unavailable": "unavailable",
        }.get(capability_state, "unknown")
        admitted = bool(
            (capability.get("eligibility") or {}).get("admission"))
        canary = dict(capability.get("canary") or {})
        row = {
            "engine": engine,
            "health": health,
            "used_slots": used,
            "available_slots": (
                max(0, capacity - used) if admitted else 0),
            "capacity": capacity,
        }
        if canary and canary.get("state") not in {
                "not_applicable", "unobserved"}:
            row["canary_latency_ms"] = canary.get("latency_ms")
            row["canary_observed_at"] = canary.get("observed_at")
            row["canary_passed"] = canary.get("state") == "passed"
            if canary.get("error"):
                row["canary_error"] = canary.get("error")
            if canary.get("failure_kind"):
                row["canary_failure_kind"] = canary.get("failure_kind")
        engines.append(row)
    report = fleet_doctor_projection(service, capabilities)
    usage = report["usage"]
    return {
        "engines": engines, "running_missions": attributed,
        "used_slots": len(slot_consumers),
        "available_slots": sum(row["available_slots"] for row in engines),
        "stages": ["RUN", "VERIFY", "REVIEW", "DELIVER"],
        "autonomy": "active" if slot_consumers else "idle",
        "burn": usage, "doctor": report,
        "github_quota": report.get("github_quota"),
    }


def _mix_meta(request: dict) -> dict[str, str]:
    """The requested mix as job-projection display context, so an in-flight
    planning card names the same three phases the approval card will."""
    return engine_mix_request(
        planning=str(request.get("engine") or "codex"),
        execution=request.get("execution_engine"),
        review=request.get("review_engine"),
    )


def _int_param(query: dict, name: str, default: int) -> int:
    try:
        return int((query.get(name) or [str(default)])[0])
    except ValueError:
        return default


def _housekeeping(service) -> dict:
    """The 5-minute step: the once-a-day database cost check and nightly
    full gate decision, settled Builds' redelivery worktrees, stale SPEC_READY
    spec refreshes, withdrawal of Mission approval cards that can no longer
    be answered, then the Fly Machines."""
    try:
        database_cost_check(service)
    except Exception:
        traceback.print_exc()
    try:
        nightly_full_gate(service)
    except Exception:
        traceback.print_exc()
    try:
        nightly_cost_guard(service)
    except Exception:
        traceback.print_exc()
    try:
        nightly_auto_revert(service)
    except Exception:
        traceback.print_exc()
    try:
        reclaim_settled_redelivery_worktrees(service)
    except Exception:
        traceback.print_exc()
    try:
        refresh_stale_specs(service)
    except Exception:
        traceback.print_exc()
    try:
        stale_owner_cards.withdraw_unanswerable(service)
    except Exception:
        traceback.print_exc()
    return fly_housekeeping(service)


class Driver(threading.Thread):
    """Server-side poller: drives RUNNING missions from observed facts so
    that HTTP GETs never mutate anything."""

    # Wall-clock time the latest loop pass began its advance step, which is
    # also when the previous pass ended; None until the first pass.
    last_tick_at: float | None = None
    # Stands in for the tick until the first pass, so a Driver wedged before
    # its first advance still ages from the moment its thread started.
    thread_started_at: float | None = None

    def __init__(self, service: MissionService, interval: float | None = None) -> None:
        super().__init__(daemon=True)
        self.service = service
        if interval is None:
            from .policy import get_float
            interval = get_float("driver.poll_seconds")
        self.interval = interval
        self._stop_event = threading.Event()
        self._next_fast_cleanup_at = (
            time.monotonic() + FAST_CLEANUP_INTERVAL_SECONDS)
        self._draft_observe_failures: dict[str, int] = {}
        self._advancing: dict[str, threading.Thread] = {}
        self._advanced_at: dict[str, float] = {}

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                fast_path = policy_api.fast_path_enabled()
                cleanup_due = time.monotonic() >= self._next_fast_cleanup_at
                if cleanup_due:
                    self._next_fast_cleanup_at = (
                        time.monotonic() + FAST_CLEANUP_INTERVAL_SECONDS)
                states = (
                    ("APPROVED", "RUNNING", "VERIFYING", "REVIEWING")
                    if fast_path
                    else ("APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
                          "DRAFT_READY")
                )
                views = self.service.list_missions(states=states)
                # The retro close-out sweep (merged DRAFT_READY → finalized)
                # runs only in a quiet window: every close-out bumps
                # updated_at, and doing that while missions are live would
                # churn the updated_at-ordered Work/History surfaces.
                quiet = not any(
                    view["state"] in ("RUNNING", "VERIFYING", "REVIEWING")
                    for view in views)
                for view in self._advance_concurrently(views):
                    if view["state"] == "RUNNING":
                        self.service.poll(mission_id=view["mission_id"])
                    elif view["state"] == "DRAFT_READY":
                        if not view.get("merged"):
                            self.service.observe_draft_ready(view["mission_id"])
                            self.service.nudge_draft_aging(view["mission_id"])
                        elif quiet:
                            # Local-only: hits the already-merged early
                            # return inside observe_draft_ready, which
                            # finalizes without any GitHub call.
                            self.service.observe_draft_ready(view["mission_id"])
                if fast_path and cleanup_due:
                    draft_views = self.service.list_missions(
                        states=("DRAFT_READY",))
                    for view in draft_views:
                        try:
                            if not view.get("merged"):
                                self.service.observe_draft_ready(
                                    view["mission_id"], settlement_only=True)
                            elif quiet:
                                self.service.observe_draft_ready(
                                    view["mission_id"], settlement_only=True)
                        except Exception as exc:
                            traceback.print_exc()
                            self._record_draft_observe_failure(
                                view["mission_id"], exc)
                        else:
                            self._draft_observe_failures.pop(
                                view["mission_id"], None)
                # Closed until startup canaries finish; fail closed when the attribute
                # is missing. The daily canary refresh is non-blocking (one in-flight
                # refresh per stale engine), housekeeping (with the idle Fly Machine
                # stop) runs on the 5-minute cadence, digests flush every tick, and
                # each step is guarded on its own so one busy step never skips the rest.
                admit = (any(view["state"] == "APPROVED" for view in views)
                         and getattr(self.service, "startup_canaries_ready", False))
                for due, step in ((True, self.service.maybe_schedule_canary_refresh),
                                  (admit, self.service.dispatch_queued),
                                  (cleanup_due, self.service.reconcile_supersession_cleanup),
                                  (cleanup_due, self.service.retire_stale_recovery_decisions),
                                  (cleanup_due, lambda: _housekeeping(self.service)),
                                  (True, self.service.delivery.drive_github_deferrals),
                                  (True, self.service.notifier.flush_due_digests)):
                    try:
                        if due:
                            step()
                    except Exception:
                        traceback.print_exc()
            except Exception:
                traceback.print_exc()
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()

    def record_driver_thread_start(self) -> None:
        self.thread_started_at = time.time()

    def driver_tick_at(self) -> float | None:
        """The latest pass's tick, or the thread's start before the first."""
        return self.thread_started_at if self.last_tick_at is None else self.last_tick_at

    def _record_driver_tick(self) -> None:
        self.last_tick_at = time.time()

    def _advance_concurrently(self, views: list[dict]) -> list[dict]:
        """Start RUNNING missions on their own threads when
        ``driver.pipeline_concurrency`` is above 1: the longest unadvanced
        first, never two for one mission, at most that many at once. Returns
        the views left for the inline loop.

        One advance can run a Build's whole post-run work (collection,
        verification, review, delivery gate), so inline polling made a
        finished run wait behind every Build ahead of it (63 and 78 minutes
        on 2026-10-30). Merge gates stay one at a time through the
        candidate-gate lock. Handed-off pipelines start first and share the cap.
        """
        from .policy import get_int
        self._record_driver_tick()
        self._start_handoffs(views)
        limit = get_int("driver.pipeline_concurrency")
        # An active hand-off occupies the inline poller's only slot.
        if limit <= 1 and not self._live_advances():
            return views
        # Views arrive newest-updated first; a mission never advanced, then
        # the one advanced longest ago, goes first.
        running = [view for view in reversed(views) if view["state"] == "RUNNING"]
        running.sort(key=lambda view: self._advanced_at.get(view["mission_id"], 0.0))
        live = self._live_advances()
        for view in running:
            if view["mission_id"] in live or len(live) >= limit:
                continue
            live[view["mission_id"]] = self._start_advance(view["mission_id"])
        return [view for view in views if view["state"] != "RUNNING"]

    def _live_advances(self) -> dict[str, threading.Thread]:
        for mission_id in [key for key, thread in self._advancing.items() if not thread.is_alive()]:
            del self._advancing[mission_id]
        return self._advancing

    def _start_handoffs(self, views: list[dict]) -> None:
        """Start each VERIFYING Build a retry-pipeline route handed to this
        worker on its own thread: never two for one mission, and with the
        concurrent advances at most ``driver.pipeline_concurrency``."""
        from .policy import get_int
        from .storage.failed_pipeline import pending_handoff, run_handoff
        limit, live = get_int("driver.pipeline_concurrency"), self._live_advances()
        for view in views:
            if len(live) >= limit:
                return
            try:
                if (view["state"] == "VERIFYING" and view["mission_id"] not in live
                        and pending_handoff(self.service, view["mission_id"]) is not None):
                    live[view["mission_id"]] = self._start_advance(view["mission_id"], run_handoff)
            except Exception:
                traceback.print_exc()

    def _start_advance(self, mission_id: str, step=None) -> threading.Thread:
        if step is None:
            self._advanced_at[mission_id] = time.monotonic()
        thread = threading.Thread(target=self._advance_one, args=(mission_id, step),
                                  daemon=True, name=f"advance-{mission_id[:10]}")
        thread.start()
        return thread

    def _advance_one(self, mission_id: str, step=None) -> None:
        if step is not None:
            try:
                step(self.service, mission_id)
            except ServiceError as exc:
                # A pending core release leaves a hand-off untaken for a later tick.
                if exc.code != "retry_pipeline.core_release_pending":
                    traceback.print_exc()
            except Exception:
                traceback.print_exc()
            return
        observed = None

        def advance():
            # The row read and the poll's own nested steps share one retry.
            nonlocal observed
            observed = observed or self.service._mission_row(mission_id)
            self.service.poll(mission_id=mission_id)
        try:
            retry_advance_preparation(self.service, mission_id, advance,
                                      lambda: still_observed(self.service, mission_id, observed))
        except Exception as exc:
            if observed is None:
                traceback.print_exc()
                return
            self._recover_failed_advance(mission_id, observed.get("run_id"), exc)

    def _recover_failed_advance(self, mission_id: str, run_id: str | None, exc: Exception) -> None:
        state_root = getattr(self.service, "state_root", None)
        incidents.record(state_root, component="driver_advance", cause=type(exc).__name__,
                         detail=exc, mission_id=mission_id)
        try:
            # A timed-out recovery write left a Build VERIFYING for 95 minutes (2026-11-14).
            retrying(lambda: self.service.recover_failed_advance(mission_id, run_id, exc))
        except Exception as error:
            incidents.record(state_root, component="driver_advance_recovery", cause=type(error).__name__,
                             detail=error, mission_id=mission_id)
            traceback.print_exc()

    def _record_draft_observe_failure(self, mission_id: str, exc: Exception) -> None:
        """A draft whose observation keeps failing must leave a durable
        trace once it crosses the repeated-failure threshold, instead of
        only the printed traceback the loop retries forever behind (the
        AR-1 "swallowed, invisible, self-repeating" shape). Retries are
        unaffected — this only records the fact."""
        count = self._draft_observe_failures.get(mission_id, 0) + 1
        self._draft_observe_failures[mission_id] = count
        if count != DRAFT_OBSERVE_FAILURE_THRESHOLD:
            return
        try:
            event = self.service.graph.put_node(
                "Event",
                {"kind": "draft.observe.degraded", "at": utc_now(),
                 "mission_id": mission_id, "consecutive_failures": count,
                 "reason": str(exc)[:200], "error_type": type(exc).__name__},
                {"creator": "agentos"},
            )
            self.service.graph.put_edge(mission_id, event.id, "produced")
        except Exception:
            traceback.print_exc()


class BrainRuntime:
    """Hot-reconfigurable owner for isolated Assistant and Operator roles."""
    # Cockpit polling read both full role projections every few seconds
    # (status 7 s, thread 10 s on the core, 2026-10-26; idea 01M5X3E008).
    _status_cache = None    # (monotonic time, signature, payload)
    _previous_cache = None  # (signature, entries, error): frozen history
    #: The configuration signature; a class default so a runtime built
    #: without __init__ (the native HTTP proof's inert runtime) still answers.
    _signature = None
    drive = True

    def __init__(self, service: MissionService, jobs: Jobs,
                 repo_root: str | Path, *, drive: bool = True) -> None:
        self.service, self.jobs = service, jobs
        #: False in serve: both roles exist for routes, but the drivers run
        #: in the ``agentos brain`` child (agentos/brain_plane.py).
        self.drive = drive
        self.served_build = _served_build()
        self.repo_root = brain_autopilot.assigned_repository(service.graph, repo_root)
        self._lock = threading.RLock()
        self._signature = None
        self._browser_install = None
        self.assistant = self.operator = None
        self.assistant_driver = self.operator_driver = None
        self._retiring_drivers: list[BrainDriver] = []
        self.error = None
        self.reconfigure(force=True)

    def _configuration(self) -> tuple:
        return (
            policy_api.get_bool("brain.enabled"),
            policy_api.get_enum("brain.mode"),
            policy_api.get_enum("brain.transport"),
            policy_api.get_string("brain.model"),
            policy_api.get_string("brain.conversation_model"),
            policy_api.get_string("brain.monitor_model"),
            policy_api.get_enum("brain.effort"),
            policy_api.get_float("brain.driver_interval_seconds"),
        )

    def _same_repository(self, candidate: object, expected: object) -> bool:
        comparator = getattr(self.service, "_same_repository", None)
        if callable(comparator):
            try:
                return bool(comparator(candidate, expected))
            except Exception:
                return False
        try:
            return Path(str(candidate)).resolve() == Path(str(expected)).resolve()
        except (OSError, RuntimeError, ValueError):
            return str(candidate) == str(expected)

    def _thread_entries(
        self, *, role: str | None = None, previous_only: bool = False,
        limit: int | None = 200,
    ) -> tuple[list[dict], str | None]:
        from .brain import BRAIN_EPOCH, thread_view
        try:
            return thread_view(
                self.service.graph, self.repo_root, limit=limit,
                same_repository=self._same_repository,
                brain_epoch=(None if previous_only else BRAIN_EPOCH),
                agent_role=role, previous_only=previous_only), None
        except Exception as exc:
            return [], str(exc)[:500]

    def reconfigure(self, *, force: bool = False) -> None:
        signature = self._configuration()
        with self._lock:
            if self._retiring_drivers:
                self._retiring_drivers = [
                    driver for driver in self._retiring_drivers
                    if driver.is_alive()
                ]
                if self._retiring_drivers:
                    self.error = "brain.reconfigure_in_flight"
                    return
                force = True
            if not force and signature == self._signature:
                return
            old_drivers = [driver for driver in (
                self.assistant_driver, self.operator_driver) if driver is not None]
            self.assistant = self.operator = None
            self.assistant_driver = self.operator_driver = None
            self.error = None
            self._signature = signature
            deadline = time.monotonic() + 5.0
            for driver in old_drivers:
                driver.stop()
            for driver in old_drivers:
                if driver.ident is not None:
                    driver.join(timeout=max(0.0, deadline - time.monotonic()))
            alive = [driver for driver in old_drivers if driver.is_alive()]
            if alive:
                # A provider call cannot be safely interrupted. Fail closed
                # and never overlap it with a replacement generation.
                self._retiring_drivers = alive
                self.error = "brain.reconfigure_in_flight"
                return
            (enabled, mode, transport, model, conversation_model,
             monitor_model, effort, interval) = signature
            if not enabled:
                return
            try:
                from .storage.brain_binding import bind
                bind(self)
                self._create_brains(transport, model, conversation_model, monitor_model, effort)
                self._start_drivers(mode, interval)
            except Exception as exc:
                for driver in (self.assistant_driver, self.operator_driver):
                    if driver is not None:
                        driver.stop()
                self.assistant = self.operator = None
                self.assistant_driver = self.operator_driver = None
                self.error = str(exc)[:500]

    def _start_drivers(self, mode, interval):
        """Start both role drivers; a non-driving runtime leaves them to the brain child."""
        if not self.drive:
            return
        self.assistant_driver = BrainDriver(
            self.assistant, interval=interval, monitor=False)
        self.operator_driver = BrainDriver(
            self.operator, interval=interval, monitor=(mode == "monitor"))
        # Restore progress on the driver so startup can bind its port.
        self.operator_driver.startup_check = functools.partial(
            prepare_operator_driver, self.operator, self.operator_driver)
        self.assistant_driver.start()
        self.operator_driver.start()

    def _create_brains(self, transport, model, conversation_model, monitor_model, effort):
        """Bind both roles and their installed browser before starting drivers."""
        from .brain import OperatorBrain
        from .browser_http import refresh_installed_runtime
        shared = dict(jobs=self.jobs, transport=transport, effort=effort, runtime_build=self.served_build)
        self.assistant = OperatorBrain(self.service, self.repo_root,
            model=conversation_model or model or None, role='assistant', actor='brain-assistant', **shared)
        self.operator = OperatorBrain(self.service, self.repo_root,
            model=monitor_model or model or None, role='operator', actor='operator-brain', **shared)
        refresh_installed_runtime(self)

    def startup_line(self) -> str:
        """What serve prints before it listens, from configuration alone.

        The full status ranks every goal target by its dependencies. On a
        cold core that took over a minute, the listener missed the
        supervisor's two-minute readiness wait, and serve restarted without
        end (2026-11-10).
        """
        if self.operator is None:
            return f"off ({self.error or 'setting disabled'})"
        return (f"on ({self.operator.transport_name}, "
                f"{policy_api.get_enum('brain.mode')}, repo {self.repo_root})")

    def status(self) -> dict:
        self.reconfigure()
        # Reused only while neither the configuration nor the graph changed.
        key = (self._signature, self._graph_token())
        cached = self._status_cache
        if (cached is not None and cached[1] == key
                and time.monotonic() - cached[0] < BRAIN_STATUS_CACHE_SECONDS):
            return cached[2]
        payload = self._status_uncached()
        self._status_cache = (time.monotonic(), key, payload)
        return payload

    def _graph_token(self):
        try:
            return self.service.graph.mutation_token()
        except Exception:
            return object()  # unknown: never equal, never cached

    def _status_uncached(self) -> dict:
        with self._lock:
            from .brain import BRAIN_EPOCH
            mode = policy_api.get_enum("brain.mode")
            if self.assistant is None or self.operator is None:
                return _disabled_brain_status(mode=mode, error=self.error)
            assistant_entries, assistant_error = self._thread_entries(
                role="assistant", limit=80)
            replied = {
                str(entry.get("in_reply_to")) for entry in assistant_entries
                if entry.get("in_reply_to")
            }
            pending_count = sum(
                entry.get("role") == "owner" and entry.get("kind") == "chat"
                and entry.get("id") not in replied
                for entry in assistant_entries)
            assistant_status = brain_status(
                brain=self.assistant, graph=self.service.graph,
                last=self._last("assistant"), mode=mode,
            )
            operator_status = brain_status(
                brain=self.operator, graph=self.service.graph,
                last=self._last("operator"), mode=mode,
            )
            self.error = operator_status.get("error")
            return {
                "enabled": True,
                "brain_epoch": BRAIN_EPOCH,
                "mode": mode,
                "repo_root": self.repo_root,
                "roles": {
                    "assistant": {
                        **assistant_status,
                        "role": "assistant",
                        "pending_turn_count": pending_count,
                        "error": combined_error(
                            assistant_error, assistant_status.get("error")),
                    },
                    "operator": {**operator_status, "role": "operator"},
                },
            }

    def _previous_entries(self):
        """The previous epochs' tail: frozen history, read once per configuration."""
        cached = self._previous_cache
        if cached is None or cached[0] != self._signature:
            entries, error = self._thread_entries(previous_only=True, limit=None)
            cached = self._previous_cache = (self._signature, entries, error)
        return cached[1], cached[2]

    def _role_page(self, role, limit, before):
        """The newest ``limit`` entries of one role, older than ``before`` when given."""
        if before is None:
            return self._thread_entries(role=role, limit=limit)
        entries, error = self._thread_entries(role=role, limit=None)
        older = [entry for entry in entries if str(entry.get("id") or "") < before]
        return older[-limit:], error

    def thread(self, *, limit: int = BRAIN_THREAD_PAGE, before: str | None = None,
               role: str | None = None) -> dict:
        self.reconfigure()
        with self._lock:
            from .brain import BRAIN_EPOCH
            assistant_entries, assistant_error = (
                self._role_page("assistant", limit, before) if role in (None, "assistant") else ([], None))
            operator_entries, operator_error = (
                self._role_page("operator", limit, before) if role in (None, "operator") else ([], None))
            all_previous, previous_error = self._previous_entries()
            previous_entries = all_previous[-200:]
            if self.assistant is None or self.operator is None:
                return _disabled_brain_thread(
                    assistant_entries=assistant_entries,
                    operator_entries=operator_entries,
                    previous_entries=previous_entries,
                    previous_count=len(all_previous),
                    assistant_error=assistant_error,
                    operator_error=operator_error,
                    previous_error=previous_error)
            return {
                "enabled": True,
                "brain_epoch": BRAIN_EPOCH,
                "roles": {
                    "assistant": {"entries": assistant_entries,
                                  "error": assistant_error},
                    "operator": {
                        "goal": self.operator.standing_intent(),
                        "queued_follow_up_count": (
                            self.operator.queued_follow_up_count()),
                        "queued_steer_count": self.operator.queued_steer_count(),
                        "active_branch": self.operator.active_branch(),
                        "entries": operator_entries,
                        "error": operator_error,
                    },
                },
                "previous": {
                    "count": len(all_previous),
                    "entries": previous_entries,
                    "error": previous_error,
                },
            }

    def _driver(self, role: str):
        return (self.assistant_driver if role == "assistant"
                else self.operator_driver if role == "operator" else None)

    def _brain(self, role: str):
        return (self.assistant if role == "assistant"
                else self.operator if role == "operator" else None)

    def _last(self, role: str) -> dict | None:
        """A role's last driver state: local, or the brain child's heartbeat."""
        driver = self._driver(role)
        if driver is not None:
            return driver.last()
        if self.drive or self._brain(role) is None:
            return None
        return remote_last(self.service.state_root, role)

    def wake_up(self, role: str = "operator") -> bool:
        """Wake exactly one role after re-reading hot configuration."""
        self.reconfigure()
        with self._lock:
            driver = self._driver(role)
            if driver is not None:
                driver.wake_up()
                return True
            if (self.drive or role not in ("assistant", "operator")
                    or not self._configuration()[0]):
                return False
            request_wake(self.service.state_root, role)
            return True

    def message(
        self, message: str, *, mode: str = "message",
        parent_turn_id: str | None = None, agent_role: str,
    ) -> dict:
        self.reconfigure()
        with self._lock:
            if self.assistant is None or self.operator is None:
                raise ServiceError("brain.disabled", self.error or "")
            if agent_role not in {"assistant", "operator"}:
                raise ServiceError("brain.role_invalid", agent_role)
            if agent_role == "assistant" and mode != "message":
                raise ServiceError("brain.assistant_mode_invalid", mode)
            role = agent_role
            brain = self.assistant if role == "assistant" else self.operator
            driver = (self.assistant_driver if role == "assistant"
                      else self.operator_driver)
            from .brain import BrainError
            try:
                recorded = brain.conversational_intent(
                    message, mode=mode, parent_turn_id=parent_turn_id,
                    force_conversation=(role == "assistant"))
            except BrainError as exc:
                raise ServiceError(exc.code, exc.detail) from exc
            return after_owner_message(self, driver, role, recorded)

    def close(self) -> None:
        from .brain_driver import close_runtime
        close_runtime(self)


def _dismiss_available(graph, view: dict) -> bool:
    """Offer dismissal by the dismiss_reason rule that ServiceJobs.dismiss applies."""
    from .storage.service_jobs import dismiss_reason
    return dismiss_reason(graph, view) is not None


def make_handler(service: MissionService, jobs: Jobs, *, ts_identity: str | None,
                 brain_runtime=None, request_replay=None, principal_store=None, _request_context=False,
                 _build_identity=None, auth_gateway=None, readiness_probe=None):
    from functools import partial
    from .storage.http_authority import ProjectPrincipals
    served_build = _served_build() if _build_identity is None else _build_identity
    contexts = None
    if not _request_context:
        from .storage.http_contexts import RequestContexts
        contexts = RequestContexts(service, principal_store, request_replay,
            factory=partial(make_handler, _build_identity=served_build, readiness_probe=readiness_probe),
            ts_identity=ts_identity, brain_runtime=brain_runtime)
    principals = ProjectPrincipals(service.graph, principal_store, request_replay)
    jobs = jobs.bind(service)
    github_webhooks = GitHubWebhookReceiver(service.graph)
    idempotency = request_replay
    idempotency_handled = object()
    from .storage.repository_enrollment import check_link
    repositories = RepositoryRegistry(service.state_root, link_check=partial(check_link, service))

    def canonical_repo_root(value: object) -> str:
        selected = str(value or "")
        discovered = (
            service.known_repositories()
            if repositories.is_managed_root(selected) else None)
        return repositories.canonical_root(
            selected, discovered=discovered)

    def job_view(job: dict | None) -> dict | None:
        """Add authoritative action availability without mutating job history."""
        if job is None:
            return None
        view = dict(job)
        error_code = (view.get("error") or {}).get("code")
        permanently_invalid = (view.get("status") == "error" and
                               error_code in PERMANENTLY_INVALID_ERRORS)
        retry_available = (view.get("status") == "error" and not permanently_invalid
                           and not view.get("reconciliation_required"))
        closed_reason = None
        association = view.get("association") or {}
        if retry_available and association.get("type") == "idea":
            try:
                head, _ = service.idea_queue.resolve_lifecycle(str(association.get("id")))
                if head.payload.get("status") == "retired":
                    retry_available = False
                    closed_reason = "idea_retired"
            except ServiceError:
                retry_available = False
        view["retry_available"] = retry_available
        view["dismiss_available"] = _dismiss_available(service.graph, view)
        if closed_reason:
            view["retry_unavailable_reason"] = closed_reason
        return view

    def job_views() -> list[dict]:
        return [job_view(job) for job in jobs.snapshot()]

    snapshot_lock = threading.RLock()
    snapshot_successes: dict[str, tuple[object, str]] = {}
    snapshot_cache: dict[str, object] = {"cursor": None, "payload": None}

    def brain_snapshot() -> dict:
        if brain_runtime is not None:
            return {
                "status": brain_runtime.status(),
                "thread": brain_runtime.thread(),
            }
        return {
            "status": _disabled_brain_status(),
            "thread": _disabled_brain_thread(),
        }

    def snapshot_cursor() -> str:
        from .storage.http_contexts import snapshot_cursor as current_cursor
        return current_cursor(service)

    def compact_fleet_snapshot() -> dict:
        fleet = cockpit_fleet_projection(service)
        doctor = fleet.get("doctor") or {}
        return {
            key: value for key, value in fleet.items()
            if key not in {"doctor", "burn"}
        } | {
            "doctor": {
                key: value for key, value in doctor.items()
                if key != "usage"
            },
        }

    def ordered_cockpit_decisions() -> list[dict]:
        # Ordered like the other listings; the compact rows keep their fields.
        from .storage.read_batch import batch
        with batch(service.graph):
            rows = review_queue.order(service, service.open_decisions())
        return [compact_cockpit_decision(row) for row in rows[:50]]

    def cockpit_snapshot() -> dict:
        current_cursor = snapshot_cursor()
        with snapshot_lock:
            if (snapshot_cache["cursor"] == current_cursor
                    and snapshot_cache["payload"] is not None):
                return dict(snapshot_cache["payload"])
        readers = {
            "director": brain_snapshot,
            "jobs": lambda: job_views()[:50],
            "backlog": lambda: [
                compact_cockpit_backlog(row)
                for row in service.queued_ideas()[:100]
            ],
            "conversations": lambda: service.open_conversations()[:50],
            "decisions": ordered_cockpit_decisions,
            "missions": lambda: compact_mission_page(
                service.mission_summary_page(limit=50)),
            "activity": lambda: service.cockpit_activity(limit=25),
            "fleet": compact_fleet_snapshot,
        }
        caps = {
            "director": 25, "jobs": 50, "backlog": 100,
            "conversations": 50, "decisions": 50, "missions": 50,
            "activity": 25, "fleet": 20,
        }
        resources = {}
        with snapshot_lock:
            for name, reader in readers.items():
                try:
                    value = reader()
                    observed_at = utc_now()
                    snapshot_successes[name] = (value, observed_at)
                    truncated = False
                    if isinstance(value, list):
                        truncated = len(value) >= caps[name]
                    elif name == "missions":
                        truncated = bool(
                            (value.get("pagination") or {}).get("has_more"))
                    resources[name] = {
                        "value": value, "observed_at": observed_at,
                        "available": True, "stale": False, "error": None,
                        "bounds": {"cap": caps[name],
                                   "truncated": truncated},
                    }
                except Exception as exc:
                    previous = snapshot_successes.get(name)
                    resources[name] = {
                        "value": previous[0] if previous else None,
                        "observed_at": previous[1] if previous else None,
                        "available": previous is not None,
                        "stale": previous is not None,
                        "error": {
                            "code": "resource_unavailable",
                            "detail": str(exc)[:240],
                        },
                        "bounds": {"cap": caps[name], "truncated": None},
                    }
        payload = {
            "cursor": snapshot_cursor(),
            "observed_at": utc_now(),
            "resources": resources,
        }
        with snapshot_lock:
            snapshot_cache["cursor"] = payload["cursor"]
            snapshot_cache["payload"] = payload
        return payload

    def cockpit_changes(cursor: str, wait_seconds: float) -> dict:
        started = time.monotonic()
        current = snapshot_cursor()
        while (cursor == current and
               time.monotonic() - started < wait_seconds):
            time.sleep(min(0.1, max(
                0.0, wait_seconds - (time.monotonic() - started))))
            current = snapshot_cursor()
        changed = cursor != current
        observed_at = utc_now()
        return {
            "cursor": current,
            "invalidated": (
                [{"resource": name, "observed_at": observed_at}
                 for name in COCKPIT_RESOURCES] if changed else []
            ),
            "timed_out": not changed,
        }

    def retry_job(job_id: str) -> dict | None:
        """Reject retired-Idea retries before changing attempt or status."""
        from .storage.job_service import retry_service_job
        return retry_service_job(service, jobs, job_id)

    def dismiss_job(job_id: str) -> dict | None:
        outcome, job = jobs.dismiss(job_id)
        if outcome == "not_found":
            return None
        if outcome == "ineligible":
            raise ServiceError("planning.dismiss.ineligible", job_id)
        return job_view(job)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # -- plumbing ------------------------------------------------------
        def setup(self) -> None:
            super().setup()
            # Bound every peer read/write so a stalled client cannot pin a
            # thread forever (webhook body intake included).
            try:
                self.connection.settimeout(SOCKET_TIMEOUT_SECONDS)
            except (OSError, AttributeError):
                pass

        def log_message(self, fmt, *args):  # quiet
            pass

        def end_headers(self) -> None:
            if served_build.get("exact") is True and served_build.get("commit"):
                self.send_header("X-AgentOS-Commit", served_build["commit"])
            # One emission site for security headers on every response class
            # (static assets, API JSON, and error paths all call end_headers).
            for name, value in SECURITY_HEADERS:
                self.send_header(name, value)
            super().end_headers()

        def _deny(self, status: HTTPStatus, code: str) -> None:
            body = json.dumps({"error": code}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _identity_ok(self) -> bool:
            from .storage.http_authority import browser_request_identity
            return browser_request_identity(self, principals, ts_identity)

        def _csrf_ok(self) -> bool:
            from .browser_http import internal_request
            permit = internal_request(self)
            if permit is not None:
                return permit.identity(service.graph, self)
            cookie = self.headers.get("Cookie", "")
            token = None
            for part in cookie.split(";"):
                name, _, value = part.strip().partition("=")
                if name == CSRF_COOKIE:
                    token = value
            return bool(token) and self.headers.get(CSRF_HEADER) == token

        def _json_body(self) -> dict:
            try:
                length = body_length(self.headers.get('Content-Length'))
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {}

        def _agent_auth(
            self, *, required_scope: str = READ_ONLY_SCOPE,
        ) -> tuple[Principal | None, tuple[int, dict] | None]:
            if not principals.configured():
                return None, (503, {
                    "error": "agent_api_disabled",
                    "detail": "No Agent API principals are configured",
                })
            authorization = self.headers.get("Authorization", "")
            prefix = "Bearer "
            supplied = authorization[len(prefix):] if authorization.startswith(prefix) else ""
            try:
                return principals.resolve(
                    supplied, required_scope=required_scope), None
            except PrincipalError as exc:
                status = (401 if exc.code == "unauthorized" else 403)
                return None, (status, {"error": exc.code,
                                      "detail": exc.detail})

        def _agent_error(self, status: int, code: str, detail: object = "") -> None:
            self._send_json({"error": code, "detail": detail}, status=status)

        def _agent_mission(self, mission_id: str) -> dict:
            view = service.show(mission_id)
            return {**view, "mission_node": _raw_node(service.graph.require(mission_id))}

        def _agent_decisions(self) -> list[dict]:
            # The cards' own Decision nodes were already read with the cards;
            # the listing and its order share one transaction (statement budget).
            with review_queue.listing(service):
                return [
                    {**decision, "decision": _raw_node(
                        service.graph.require(str(decision["decision_id"]))) }
                    for decision in review_queue.order(service, service.open_decisions())
                ]

        def _agent_events(
            self,
            since: str,
            *,
            limit: int,
            mission_id: str | None,
            kind: str | None,
        ) -> dict:
            rows, truncated = service.graph.mission_events(
                after=since, limit=limit, mission_id=mission_id, kind=kind)
            events = [
                {"cursor": event.id, "mission_id": event_mission_id,
                 "event": _raw_node(event)}
                for event, event_mission_id in rows
            ]
            continuation = events[-1]["cursor"] if events else (since or None)
            return {
                "events": events,
                "pagination": {
                    "limit": limit,
                    "returned": len(events),
                    "has_more": truncated,
                    "next_cursor": continuation,
                    "truncated": truncated,
                },
            }

        def _agent_exception(self, exc: Exception) -> tuple[int, dict]:
            exc = lost_race_as_conflict(exc)
            detail = getattr(exc, "detail", None)
            rendered = str(detail if detail is not None else exc)[:1000]
            if isinstance(exc, RepositoryError):
                return 400, {"error": exc.code, "detail": rendered,
                             "service_code": exc.code}
            if isinstance(exc, MissionPageError):
                return 400, {"error": exc.code, "detail": rendered,
                             "service_code": exc.code}
            if isinstance(exc, ServiceError):
                if exc.code in ("mission.not_found", "queued_idea.not_found",
                                 "idea.not_found", "origin_idea.not_found", "project.not_found"):
                    return 404, {"error": "not_found", "detail": rendered,
                                 "service_code": exc.code}
                return 409, {"error": "service_conflict", "detail": rendered,
                             "service_code": exc.code}
            if isinstance(exc, RolePresetError):
                return 400, {"error": "invalid_role", "detail": rendered,
                             "service_code": exc.code}
            if isinstance(exc, (MissionError, OracleError)):
                return 400, {"error": exc.code, "detail": rendered,
                             "service_code": exc.code}
            if isinstance(exc, GraphError) and exc.code == "graph.node_not_found":
                return 404, {"error": "not_found", "detail": rendered}
            return 500, {"error": "internal_error", "detail": rendered}

        def _agent_begin(self, principal_id: str, key: str | None, route: str,
                         body: object) -> tuple[str, str, str] | None | object:
            if key is None:
                return None
            if not idempotency.validate_key(key):
                self._send_json({
                    "error": "invalid_idempotency_key",
                    "detail": "Idempotency-Key must be 1-200 visible ASCII characters",
                }, status=400)
                return idempotency_handled
            digest = canonical_request_digest(body)
            decision = idempotency.begin(principal_id, key, route, digest)
            if decision.action == "execute":
                return principal_id, key, digest
            if decision.action == "replay":
                self._send_json_raw(
                    decision.response_json or "null", status=decision.status or 200)
            elif decision.action == "conflict":
                self._send_json({
                    "error": "idempotency_key_conflict",
                    "detail": ("Idempotency-Key is already bound to a different "
                               "route or request body"),
                }, status=409)
            else:
                self._send_json({
                    "error": "idempotency_incomplete",
                    "detail": ("The original request may have committed; inspect "
                               "authoritative state before using a new key"),
                }, status=409)
            return idempotency_handled

        def _agent_complete(self, reservation: tuple[str, str, str] | None,
                            route: str, value: object,
                            status: int = 200) -> None:
            response_json = json.dumps(value)
            if reservation:
                principal_id, key, digest = reservation
                idempotency.complete(principal_id, key, route, digest, status, response_json)
            self._send_json_raw(response_json, status=status)

        def _send_json(self, value: object, status: int = 200,
                       set_csrf: str | None = None) -> None:
            body = json.dumps(value)
            self._send_json_raw(body, status=status, set_csrf=set_csrf)

        def _send_json_raw(self, value: str, status: int = 200,
                           set_csrf: str | None = None) -> None:
            body = value.encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if set_csrf:
                self.send_header(
                    "Set-Cookie",
                    f"{CSRF_COOKIE}={set_csrf}; Path=/; SameSite=Strict; HttpOnly",
                )
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, body_text: str, content_type: str) -> None:
            body = body_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_blob(
            self, body: bytes, content_type: str, *,
            cache: str = "no-cache, must-revalidate",
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def _send_file(
            self, name: str, content_type: str, *,
            cache: str = "no-cache, must-revalidate",
        ) -> None:
            path = WEB_ROOT / name
            if not path.is_file():
                return self._deny(HTTPStatus.NOT_FOUND, "not_found")
            body = path.read_bytes()
            if name in ("index.html", "work.html"):
                # Version-stamp the script URL so freshly revalidated HTML can
                # never execute stale cached JS against a newer API (the
                # pagination deploy briefly paired old app.js with the new
                # missions envelope on cached clients).
                script_name = "work.js" if name == "work.html" else "app.js"
                digest = hashlib.sha256(
                    (WEB_ROOT / script_name).read_bytes()).hexdigest()[:12]
                body = body.replace(
                    f'src="/{script_name}"'.encode(),
                    f'src="/{script_name}?v={digest}"'.encode())
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            # Installed PWAs cache aggressively without no-cache — deploys
            # were never reaching the phone (Brian saw a days-old layout).
            # Pinned vendor assets opt into immutable caching instead: their
            # loading URL carries the version, so new bytes get a new URL.
            self.send_header("Cache-Control", cache)
            if name in (
                    "index.html", "brain.html", "pulse.html", "settings.html",
                    "work.html"):
                self.send_header(
                    "Set-Cookie",
                    f"{CSRF_COOKIE}={secrets.token_hex(16)}; Path=/; SameSite=Strict",
                )
            self.end_headers()
            self.wfile.write(body)

        # -- GET: provably read-only ---------------------------------------
        def do_GET(self) -> None:
            if not self._identity_ok():
                return self._deny(HTTPStatus.FORBIDDEN, "identity_required")
            parsed = urlsplit(self.path)
            route = parsed.path
            is_agent = (
                route == AGENT_API_PREFIX
                or route.startswith(AGENT_API_PREFIX + "/")
            )
            if is_agent:
                self._agent_principal, auth_error = self._agent_auth()
                if auth_error:
                    return self._send_json(auth_error[1], status=auth_error[0])
                try:
                    if _dispatch_get_route(self, service, parsed, _AUTH_AGENT):
                        return
                    return self._agent_error(
                        404, "not_found", "Unknown agent route")
                except Exception as exc:
                    from .storage.http_contexts import query_error
                    return query_error(self, service, exc, agent=True)
            try:
                if _dispatch_get_route(self, service, parsed, _AUTH_BROWSER):
                    return
                return self._deny(HTTPStatus.NOT_FOUND, "not_found")
            except Exception as exc:
                from .storage.http_contexts import query_error
                return query_error(self, service, exc, agent=False)

        # -- POST: commands, CSRF-protected, idempotent by design ----------
        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            route = parsed.path
            # Public webhook HMAC ingress precedes the identity gate.
            # route == "/api/v1/github/webhook"
            if _dispatch_post_route(self, service, parsed, _AUTH_WEBHOOK):
                return
            # Notification-action capability ingress: the opaque nonce is
            # the sole authority, so it too precedes identity/CSRF — a
            # notification tap carries neither a Tailscale proxy identity
            # nor a CSRF cookie. route == "/act/<nonce>"
            if _dispatch_post_route(self, service, parsed, _AUTH_ACT):
                return
            if not self._identity_ok():
                return self._deny(HTTPStatus.FORBIDDEN, "identity_required")
            # route == "/api/v1/push/devices"
            if _dispatch_post_route(self, service, parsed, _AUTH_PUSH):
                return
            if route.startswith(AGENT_API_PREFIX + "/") or route == AGENT_API_PREFIX:
                principal, auth_error = self._agent_auth(required_scope=FULL_SCOPE)
                if auth_error:
                    return self._send_json(auth_error[1], status=auth_error[0])
                key = self.headers.get("Idempotency-Key")
                length_header = self.headers.get("Content-Length")
                try:
                    length = body_length(length_header)
                    body = json.loads(
                        self.rfile.read(length).decode("utf-8"),
                        parse_constant=_reject_json_constant)
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object")
                except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    payload = {"error": "invalid_request", "detail": str(exc)}
                    return self._send_json(payload, 400)
                # Authentication is the sole authority for Agent API actor
                # provenance. Caller-supplied actor fields are deprecated and
                # deliberately discarded before idempotency or dispatch.
                body.pop("actor", None)
                actor = principal.principal_id
                reservation = self._agent_begin(principal.principal_id, key, route, body)
                if reservation is idempotency_handled:
                    return None
                self._post_ctx = SimpleNamespace(
                    body=body, actor=actor, principal=principal,
                    reservation=reservation, route=route, result=None,
                    result_status=200, pending_job_id=None, finished=False)
                try:
                    if _dispatch_post_route(self, service, parsed, _AUTH_AGENT):
                        ctx = self._post_ctx
                        if not ctx.finished:
                            if ctx.pending_job_id:
                                jobs.launch(ctx.pending_job_id)
                            self._agent_complete(
                                reservation, route, ctx.result,
                                status=ctx.result_status)
                        return None
                    return self._agent_complete(
                        reservation, route,
                        {"error": "not_found",
                         "detail": "Unknown agent route"}, 404)
                except RepositoryError as exc:
                    status, payload = self._agent_exception(exc)
                    return self._agent_complete(
                        reservation, route, payload, status)
                except ValueError as exc:
                    return self._agent_complete(
                        reservation, route,
                        {"error": "invalid_request", "detail": str(exc)}, 400)
                except Exception as exc:
                    status, payload = self._agent_exception(exc)
                    return self._agent_complete(
                        reservation, route, payload, status)
            bearer_actor = None
            bearer_work_handle = (
                re.fullmatch(r"/api/v1/work/([^/]+)/handle", route)
                and self.headers.get("Authorization", "").startswith("Bearer ")
            )
            if bearer_work_handle:
                principal, auth_error = self._agent_auth(
                    required_scope=FULL_SCOPE)
                if auth_error:
                    return self._send_json(
                        auth_error[1], status=auth_error[0])
                bearer_actor = principal.principal_id
            elif not self._csrf_ok():
                return self._deny(HTTPStatus.FORBIDDEN, "csrf_required")
            route = self.path.split("?")[0]
            body = self._json_body()
            body.pop("actor", None)
            self._post_ctx = SimpleNamespace(
                body=body, bearer_actor=bearer_actor)
            try:
                # Dispatch against the path without the query string.
                if _dispatch_post_route(
                        self, service, SimpleNamespace(path=route, query=""),
                        _AUTH_BROWSER):
                    return
                return self._deny(HTTPStatus.NOT_FOUND, "not_found")
            except (ServiceError, Exception) as exc:
                return self._send_json(
                    {"error": getattr(exc, "code", type(exc).__name__),
                     "detail": str(getattr(exc, "detail", "") or "")[:500]},
                    status=(409 if isinstance(exc, ServiceError) else
                            400 if isinstance(
                                exc, (MissionError, RepositoryError,
                                      RolePresetError))
                            else 500),
                )

    Handler.route_deps = SimpleNamespace(
        jobs=jobs,
        job_view=job_view,
        job_views=job_views,
        repositories=repositories,
        canonical_repo_root=canonical_repo_root,
        cockpit_snapshot=cockpit_snapshot,
        cockpit_changes=cockpit_changes,
        served_build=served_build,
        readiness_probe=readiness_probe,
        brain_runtime=brain_runtime,
        github_webhooks=github_webhooks,
        idempotency_handled=idempotency_handled,
        retry_job=retry_job,
        dismiss_job=dismiss_job,
        ts_identity=ts_identity,
    )
    Handler.request_contexts = contexts
    if contexts is not None:
        from .storage.http_contexts import install
        install(Handler, contexts)
    return install_auth(Handler, auth_gateway)


class _WorkerSupervisor(threading.Thread):
    """Spawn and keep the worker and brain child planes; mirror the heartbeat.

    Mirror durable worker readiness, refresh canary observations, and use
    bounded respawn backoff per child. Expired evidence never admits engines.
    """

    POLL_SECONDS = 2.5
    RESPAWN_BACKOFF_SECONDS = (5.0, 15.0, 60.0)
    PLANES = ("worker", "brain")

    def __init__(self, service, *, port: int = 4747, readiness_probe=None) -> None:
        super().__init__(daemon=True, name="worker-supervisor")
        self.service = service
        self.port = port
        from .storage.runtime_health import ReadinessProbe
        self.readiness_probe = readiness_probe or ReadinessProbe(service.graph, service.state_root)
        self._stop_event = threading.Event()
        self._children: dict[str, subprocess.Popen] = {}
        self._failures: dict[str, int] = {}

    def _spawn(self):
        from .storage.report_walks import installed
        # The reports plane runs history walks for a process that reads their files.
        for plane in self.PLANES + (("reports",) if installed(self.service.graph) else ()):
            self._spawn_plane(plane)

    def _spawn_plane(self, plane: str):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        if plane == "brain":
            env[ORIGIN_ENV] = f"http://127.0.0.1:{self.port}"
        # -P: import the installed package, never the working directory. On
        # the hosted core the cwd is the deploy checkout, and without -P the
        # brain child ran one release behind the image (2026-10-13).
        from .storage.report_walks import MODULE
        command = (MODULE,) if plane == "reports" else ("agentos", plane)
        self._children[plane] = subprocess.Popen(
            [sys.executable, "-B", "-P", "-m", *command],
            stdin=subprocess.DEVNULL, env=env)

    def _respawn_exited(self) -> bool:
        """Respawn each exited child after its backoff; False once stopped."""
        for plane, child in list(self._children.items()):
            if child.poll() is None:
                continue
            if plane == "worker":
                self.service.startup_canaries_ready = False
            failures = self._failures.get(plane, 0)
            self._failures[plane] = failures + 1
            delay = self.RESPAWN_BACKOFF_SECONDS[min(failures, len(self.RESPAWN_BACKOFF_SECONDS) - 1)]
            if self._stop_event.wait(delay):
                return False
            self._spawn_plane(plane)
        return True

    def run(self) -> None:
        from .worker import read_heartbeat, heartbeat_ready
        from .engine_health import refresh_readiness_canaries
        from .storage.performance import schedule as schedule_performance
        from .storage.report_walks import enforce as enforce_walk_limits
        from .storage.scoreboard_report import schedule as schedule_scoreboard
        from .storage.usage_observation import schedule as schedule_usage
        from .storage.work_observation import schedule as schedule_work
        from .system_health import SystemHealthPager
        self._spawn()
        # The serve process pages a red deploy gate or a dead worker
        # heartbeat: the worker plane cannot report its own death.
        pager = SystemHealthPager(self.service)
        heap = HeapMonitor(self.service.state_root, self.service.graph, role="serve",
                           caches=lambda: known_cache_sizes(self.service))
        heap.watch_ceiling(self._stop_event)
        while not self._stop_event.wait(self.POLL_SECONDS):
            for check in (heap.tick, lambda: enforce_walk_limits(
                    self.service.state_root, self._children.get("reports"))):
                try:
                    check()
                except Exception:
                    traceback.print_exc()
            schedule_performance(self.service.graph, 'serve')
            self.service.graph.schedule_integrity_observation()
            schedule_usage(self.service.graph)
            schedule_scoreboard(self.service.graph)
            schedule_work(self.service)
            beat = read_heartbeat(self.service.state_root)
            self.service.startup_canaries_ready = heartbeat_ready(beat)
            refresh_readiness_canaries(self.service.graph)
            try:
                self.readiness_probe.refresh()
            except Exception:
                traceback.print_exc()
            pager.sweep()
            if not self._respawn_exited():
                return

    def stop(self) -> None:
        self._stop_event.set()
        for child in list(self._children.values()):
            if child.poll() is None:
                child.terminate()
        for child in list(self._children.values()):
            if child.poll() is None:
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()


def _quiet_handle_error(server, request, client_address):
    """A client that hangs up mid-request is routine, not a traceback."""
    if not isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
        ThreadingHTTPServer.handle_error(server, request, client_address)


def _close_serve_listener(server, startup_proof):
    if server is not None:
        try:
            if not startup_proof:
                server.shutdown()
        finally:
            server.server_close()
        if isinstance(server.RequestHandlerClass, type) and hasattr(server.RequestHandlerClass, 'close_contexts'):
            server.RequestHandlerClass.close_contexts()


def _stop_serve_worker_supervisor(worker_supervisor):
    if worker_supervisor is not None:
        worker_supervisor.stop()
        if worker_supervisor.ident is not None:
            worker_supervisor.join()


def serve(
    service: MissionService, *, port: int = 4747,
    ts_identity: str | None = None, auth_gateway=None, startup_proof: bool = False, listener=None,
) -> None:
    # Observability floor (2026-07-28): every serve incident this week —
    # the parse spin, the wedged listener, the starved API — cost hours
    # because the live process could not be asked what it was doing.
    # `kill -USR1 <pid>` now appends every thread's stack to the state
    # root's logs without disturbing the process.
    try:
        import faulthandler
        import signal as _signal
        # Composition tests drive serve() with an inert relative state root
        # and expect zero filesystem writes; only a real absolute state root
        # earns the dump file (a relative one would land in the process CWD
        # and dirtied the deploy gate's candidate worktree once).
        _state_root = Path(service.state_root)
        if _state_root.is_absolute():
            _dump_log = _state_root / "logs" / "thread-dumps.log"
            _dump_log.parent.mkdir(parents=True, exist_ok=True)
            faulthandler.register(
                _signal.SIGUSR1, file=_dump_log.open("a"), all_threads=True,
                chain=False)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    backups = None if startup_proof else start_backup_scheduler(service.graph, service.state_root)
    jobs = None
    worker_supervisor = None
    brain_runtime = None
    server = None
    try:
        # RUNTIME-1: the worker plane owns canaries, reconcile,
        # dispatch, interrupted-pipeline observation, and the Driver loop
        # in its own process. Admission here stays fail-closed until the
        # worker's durable heartbeat says its canary cycle finished.
        service.startup_canaries_ready = False
        if not startup_proof:
            worker_supervisor = _WorkerSupervisor(service, port=port)
            worker_supervisor.start()
            if policy_api.get_bool("brain.enabled"):
                schedule_rebuild(service.graph)
        jobs = Jobs(service)
        if not startup_proof:
            follow_through.reconcile_at_startup(jobs)
        # Routes keep both Brain roles for reads and message recording; the
        # drivers run in the supervised ``agentos brain`` child so a turn's
        # graph hydration never holds this process's GIL (2026-10-07).
        from .storage.brain_binding import resident_repo_root
        brain_runtime = BrainRuntime(service, jobs, resident_repo_root(service), drive=False)
        print("operator brain: " + brain_runtime.startup_line())
        from .storage.runtime import http_authority
        handler = make_handler(service, jobs, ts_identity=ts_identity, **auth_options(auth_gateway),
                               brain_runtime=brain_runtime, _build_identity=brain_runtime.served_build, readiness_probe=None if startup_proof else worker_supervisor.readiness_probe, **http_authority(service.graph))
        server = code_swap.http_server(("127.0.0.1", port), handler, listener, plain=ThreadingHTTPServer)
        if startup_proof:
            print(json.dumps({"schema": "agentos.serve-startup-proof.<redacted>",
                              "listening": True, "port": server.server_address[1]}), flush=True)
            return
        from .browser_http import install_serving_runtime
        install_serving_runtime(service, brain_runtime, server, handler)
        server.handle_error = lambda r, a: _quiet_handle_error(server, r, a)
        # Request handlers may touch Jobs and the graph. Make them owned,
        # joinable lifecycle workers so server_close drains them before those
        # dependencies are closed.
        server.daemon_threads = False
        server.block_on_close = True
        print(f"agentos cockpit: http://127.0.0.1:{port}"
              + (f" (tailscale identity: {ts_identity})"
                 if ts_identity else ""))
        apply_gc_posture()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception:
        # Cleanup joins background graph workers. Report the initiating error
        # first so a slow shutdown cannot hide a failed startup from operators.
        traceback.print_exc()
        raise
    finally:
        # Stop producers first, then join every graph-using worker before the
        # caller is allowed to close the graph.
        _close_serve_listener(server, startup_proof)
        if backups is not None:
            backups.stop()
        _stop_serve_worker_supervisor(worker_supervisor)
        if brain_runtime is not None:
            brain_runtime.close()
        if backups is not None and backups.ident is not None:
            backups.join()
        if jobs is not None:
            jobs.close()
        if not startup_proof:
            shutdown_rebuild(service.graph)
