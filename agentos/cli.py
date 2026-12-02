"""Agent OS command-line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .doctor import diagnose, process_local_posture_warning
from .engine_health import (
    absent_bootstrap_posture_keys,
    parse_disabled_engines,
    present_bootstrap_posture_keys,
    resolve_posture_provenance,
)
from . import policy as policy_mod
from .oracle.transport import (
    select_cli_transport, OracleError,
)
from .paths import (
    audit_state_permissions,
    enforce_service_umask,
    state_root,
)
from .projections import canonical_mission_rows
from .runner.acp import ACPAdapter
from .runner.adapter import AdapterError
from .runner.claude import ClaudeAdapter
from .runner.codex import CodexAdapter
from .runner.grok import GrokAdapter
from .runner.hermes import HermesAdapter
from .runner.opencode import OpenCodeAdapter
from .runner.kimi import KimiAdapter
from .runner.muse import MuseAdapter
from .service import MissionService


def _canary_start(args) -> int:
    from .brain_canary import start_canary
    from .storage.runtime import open_graph
    graph = open_graph(state_root())
    try:
        node = start_canary(
            graph, idea_ids=list(args.idea_ids),
            repo_root=str(Path(args.repo_root).resolve()),
            actor=args.actor, goal_id=args.goal_id,
            suite_version=args.suite_version)
        print(json.dumps({
            "start_id": node.id,
            "status": "started",
            "suite_version": node.payload.get("suite_version"),
            "idea_ids": list(node.payload.get("idea_ids") or []),
            "goal_statement": node.payload.get("goal_statement"),
        }, indent=2, default=str))
        return 0
    except ValueError as error:
        print(json.dumps({"error": str(error)}, indent=2), file=sys.stderr)
        return 2
    finally:
        graph.close()


def _fly_provided_engines() -> frozenset[str]:
    """Engines a registered Fly host provides while fly_exec.enabled is true."""
    from .runner.remote import load_hosts, HostConfigError
    try:
        if not policy_mod.get_bool("fly_exec.enabled"):
            return frozenset()
        hosts = load_hosts(state_root())
    except (HostConfigError, OSError):
        return frozenset()
    return frozenset(e for host in hosts if host.kind == "fly" for e in host.engines)


def build_service() -> MissionService:
    enforce_service_umask()
    startup_observed_at = time.time()
    disabled_engines = parse_disabled_engines(
        os.environ.get("AGENTOS_DISABLED_ENGINES", ""))
    from .storage.runtime import open_graph, service_persistence
    graph = open_graph(state_root())
    transports = {}
    engines = {}
    fly_engines = _fly_provided_engines()
    for engine_id, adapter in (
        ("codex", CodexAdapter()), ("kimi", KimiAdapter()),
        ("claude", ClaudeAdapter()), ("grok", GrokAdapter()),
        ("hermes", HermesAdapter()), ("opencode", OpenCodeAdapter()),
        ("muse", MuseAdapter()), ("acp", ACPAdapter()),
    ):
        try:
            executable = adapter.resolve_executable()
        except AdapterError:
            executable = None
        if executable is not None:
            engines[engine_id] = adapter
        elif engine_id in fly_engines:
            # Runs of this engine are placed only on its Fly host.
            adapter.remote_only = True
            engines[engine_id] = adapter
        if engine_id in ("hermes", "acp"):
            continue
        options = ({"reasoning_effort": os.environ.get("AGENTOS_ORACLE_EFFORT", "high")}
                   if engine_id == "codex" else {})
        try:
            transports[engine_id] = select_cli_transport(
                engine_id, executable=executable, state_root_path=state_root(), **options)
        except OracleError:
            pass
    engine_inventory = frozenset(set(engines) | set(transports))
    for engine_id in disabled_engines:
        transports.pop(engine_id, None)
        engines.pop(engine_id, None)
    if not engines:
        print("no engine executable found (codex, claude, grok, hermes, opencode, "
              "kimi, muse, or acp)", file=sys.stderr)
    # AGENTOS_ENGINE_SLOTS="codex=3,claude=3,grok=2" raises per-engine
    # concurrency when subscription windows have headroom. Bootstrap-only:
    # read once here at process start and passed to the constructor: the
    # service itself never re-reads the environment. engine.slots in the
    # policy registry is the live, hot-reloadable authority for any engine
    # not named here.
    def _slot_env(name: str, *, normalize_keys: bool = False) -> dict:
        parsed = {}
        for pair in os.environ.get(name, "").split(","):
            if "=" in pair:
                key, _, count = pair.partition("=")
                try:
                    key = key.strip()
                    parsed[key.lower() if normalize_keys else key] = int(count)
                except ValueError:
                    pass
        return parsed

    slots = {
        engine_id: count
        for engine_id, count in _slot_env(
            "AGENTOS_ENGINE_SLOTS", normalize_keys=True).items()
        if engine_id not in disabled_engines
    }
    # AGENTOS_REPO_SLOTS="agent-os-v1=3" — bootstrap-only per-repo override
    # for one specific repository, keyed by repo root or basename.
    # admission.max_concurrent_per_repo in the policy registry is the sole,
    # live-adjustable authority for the baseline cap; a "default=" component
    # is intentionally dropped here rather than forwarded, so a checked-in
    # posture file can no longer permanently shadow a live /settings change.
    repo_slots = {
        key: value for key, value in _slot_env("AGENTOS_REPO_SLOTS").items()
        if key != "default"
    }
    service = MissionService(
        graph, state_root=state_root(),
        oracle_transports=transports, engines=engines,
        engine_inventory=engine_inventory,
        disabled_engines=disabled_engines,
        engine_inventory_observed_at=startup_observed_at,
        engine_slots=slots or None,
        repo_slots=repo_slots or None,
        persistence=service_persistence(graph, state_root()),
    )
    # One flight recorder per process, rooted at the state root.
    from .flight_recorder import set_default_root
    set_default_root(service.state_root)
    return service


def main(argv: list[str] | None = None) -> int:
    from contextlib import ExitStack
    from .storage.database import StorageError
    with ExitStack() as reports:
        try:
            return _main(argv, reports)
        except StorageError as exc:
            # A state root without a PostgreSQL configuration has no graph:
            # the SQLite store is retired and is never opened instead.
            if str(exc) != NATIVE_RUNTIME_UNAVAILABLE:
                raise
            return _native_runtime_unavailable()


NATIVE_RUNTIME_UNAVAILABLE = 'storage.native_runtime_unavailable'


def _native_runtime_unavailable() -> int:
    print(json.dumps({"ok": False, "error": NATIVE_RUNTIME_UNAVAILABLE}), file=sys.stderr)
    return 2


def _main(argv, reports) -> int:
    from .report_graph import open_report_graph, report_source
    enforce_service_umask()
    parser = argparse.ArgumentParser(
        prog="agentos",
        description=(
            "Agent OS is the verified change-control plane for AI coding agents. "
            "It governs the coding agents that run underneath it."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    from .governance_cli import register as register_auth
    register_auth(sub)

    sub.add_parser(
        "worker",
        help="run the mission worker plane (dispatch, driving, recovery)")
    sub.add_parser(
        "brain",
        help="run the Brain plane (resident Operator Brain drivers); serve spawns it")
    serve_cmd = sub.add_parser("serve", help="run the web cockpit")
    serve_cmd.add_argument("--port", type=int, default=4747)
    serve_cmd.add_argument("--startup-proof", action="store_true",
                           help="prove startup and listener binding, then exit")
    serve_cmd.add_argument('--auth-connection-file',type=Path,help='enable only the staged authentication pages using their private non-owner DSN')
    serve_cmd.add_argument('--auth-trusted-loopback-proxy',action='store_true',help='explicitly trust the configured HTTPS reverse proxy on loopback')
    serve_cmd.add_argument(
        "--ts-identity", default=os.environ.get("AGENTOS_TS_IDENTITY"),
        help="required Tailscale-User-Login for proxied requests",
    )

    sub.add_parser(
        "mcp", help="expose the Agent API to MCP clients over stdio")

    principal_cmd = sub.add_parser(
        "principal", help="manage Agent API bearer principals")
    principal_cmd.add_argument('--admin-dsn-file', type=Path,
        help='private native administration DSN file; required with PostgreSQL')
    principal_sub = principal_cmd.add_subparsers(
        dest="principal_command", required=True)
    principal_create = principal_sub.add_parser(
        "create", help="create a principal and print its token once")
    principal_create.add_argument("principal_id")
    principal_create.add_argument(
        "--scope", choices=("full", "read-only"), default="full")
    principal_create.add_argument(
        "--expires-at", default=None,
        help="optional timezone-qualified ISO-8601 expiry")
    principal_sub.add_parser("list", help="list principals without token hashes")
    principal_rotate = principal_sub.add_parser(
        "rotate",
        help="replace a principal's token and print the replacement once")
    principal_rotate.add_argument("principal_id")
    principal_rotate.add_argument(
        "--expires-at", default=None,
        help="optional timezone-qualified ISO-8601 expiry; omit to keep the "
             "principal's current expiry")
    principal_revoke = principal_sub.add_parser(
        "revoke", help="revoke a principal's current token")
    principal_revoke.add_argument("principal_id")
    principal_owner = principal_sub.add_parser(
        "owner", help="mark a principal as the owner's own device, so its "
                      "answers to owner cards count like the browser's")
    principal_owner.add_argument("principal_id")
    principal_owner.add_argument(
        "--clear", action="store_true", help="remove the owner mark")

    sub.add_parser("doctor", help="read-only diagnostics")

    rebuild_cmd = sub.add_parser(
        "rebuild-projections",
        help="drill or repair graph-derived workflow projections")
    rebuild_cmd.add_argument('--admin-dsn-file', type=Path,
                             help='private native administration DSN file')
    rebuild_mode = rebuild_cmd.add_mutually_exclusive_group()
    rebuild_mode.add_argument(
        "--drill", action="store_true",
        help="rebuild in scratch and compare with live (default)")
    rebuild_mode.add_argument(
        "--repair", action="store_true",
        help="replace live projections after a fresh green drill")

    permissions_cmd = sub.add_parser(
        "state-permissions",
        help="audit or repair owner-only state-root permissions")
    permissions_action = permissions_cmd.add_mutually_exclusive_group(
        required=True)
    permissions_action.add_argument(
        "--audit", action="store_true",
        help="report permissive or unsafe state objects without changing them")
    permissions_action.add_argument(
        "--repair", action="store_true",
        help="remove group/other access without following symlinks")

    tui_cmd = sub.add_parser(
        "tui", help="terminal cockpit over the agent API (needs textual)")
    tui_cmd.add_argument("--base", default=None,
                         help="API base URL (default: $AGENTOS_TUI_BASE or "
                              "the tailnet cockpit)")
    tui_cmd.add_argument("--token", default=None,
                         help="bearer token (default: $AGENTOS_AGENT_TOKEN "
                              "or <state-root>/agent-token)")

    sub.add_parser(
        "scoreboard", help="per-engine cutover report computed from the graph")

    phase_cmd = sub.add_parser(
        "phase-dwell",
        help="advisory phase-dwell baselines mined from persisted run streams")
    phase_cmd.add_argument(
        "action", choices=("rebuild", "status"),
        help="rebuild baselines from finished runs, or show live-run signals")

    failures_cmd = sub.add_parser(
        "failures",
        help="have-we-seen-this-before retrieval over failure episodes")
    failures_cmd.add_argument(
        "action", choices=("rebuild", "similar", "odds"),
        help="rebuild the index from the graph, match a failure text, or "
             "show per-failure-class recovery odds")
    failures_cmd.add_argument(
        "query", nargs="*",
        help="failure text for 'similar'; optional class filter for 'odds'")

    impact_cmd = sub.add_parser(
        "impact", help="show downstream graph impact for an artifact")
    impact_cmd.add_argument("node_id")

    diff_cmd = sub.add_parser(
        "diff", help="diff two immutable artifact payloads")
    diff_cmd.add_argument("node_id")
    diff_cmd.add_argument("--against", required=True)

    evidence_cmd = sub.add_parser(
        "evidence", help="export a mission's tamper-evident evidence pack")
    evidence_cmd.add_argument("mission_id")
    evidence_cmd.add_argument(
        "--markdown", action="store_true",
        help="render the shareable markdown instead of canonical JSON")
    evidence_cmd.add_argument(
        "--out", type=Path, default=None,
        help="write the artifact to a file instead of stdout")

    replay_cmd = sub.add_parser(
        "replay", help="reconstruct a mission as deterministic canonical JSON")
    replay_cmd.add_argument("mission_id")
    replay_cmd.add_argument("--out", type=Path, default=None,
                            help="write JSON outside the state root")

    backlog_cmd = sub.add_parser(
        "backlog-import", help="import B/C/D Markdown backlog entries and cut over")
    backlog_cmd.add_argument("path", type=Path)
    backlog_cmd.add_argument(
        "--repo", default=None,
        help="repository root the ideas belong to (default: path's grandparent, "
             "which assumes <repo>/docs/BACKLOG.md — wrong for copies elsewhere)")

    idea_cmd = sub.add_parser("idea", help="start a planning conversation")
    idea_cmd.add_argument("text")
    idea_cmd.add_argument("--repo", required=True)
    idea_cmd.add_argument("--engine", default="codex")
    idea_cmd.add_argument("--execute", default="auto",
                          help="execution engine, or auto for routing policy")
    idea_cmd.add_argument("--review", default="auto",
                          help="preferred eligible reviewer, or auto")
    idea_cmd.add_argument("--role", default="implementer")

    sub.add_parser("roles", help="list configured role presets")

    planq_cmd = sub.add_parser(
        "plan-queued", help="plan a queued backlog idea with a role")
    planq_cmd.add_argument("idea_id")
    planq_cmd.add_argument("--engine", default="codex")
    planq_cmd.add_argument("--execute", default="auto")
    planq_cmd.add_argument("--review", default="auto")
    planq_cmd.add_argument("--role", default="implementer")

    reply_cmd = sub.add_parser("reply", help="continue a conversation")
    reply_cmd.add_argument("conversation_id")
    reply_cmd.add_argument("message")

    approve_cmd = sub.add_parser("approve", help="approve a mission exactly")
    approve_cmd.add_argument("mission_id")
    approve_cmd.add_argument("--digest", required=True)
    approve_cmd.add_argument("--base", required=True)
    approve_cmd.add_argument(
        "--override-preflight", action="store_true",
        help="approve despite blocking verification-preflight findings "
             "(the override is recorded on the Answer node)")
    approve_cmd.add_argument(
        "--preflight-override-reason",
        help="required one-line human reason when --override-preflight is used")

    run_cmd = sub.add_parser("run", help="start the approved run")
    run_cmd.add_argument("mission_id")
    retry_cmd = sub.add_parser("retry", help="retry a failed executor run")
    retry_cmd.add_argument("mission_id")

    poll_cmd = sub.add_parser("poll", help="drive one observation pass")
    poll_cmd.add_argument("mission_id")

    show_cmd = sub.add_parser("show", help="mission detail")
    show_cmd.add_argument("mission_id")

    sub.add_parser("list", help="mission queue")
    sub.add_parser("decisions", help="open decision checklist")

    deploy_cmd = sub.add_parser(
        "deploy-once", help="observe and deploy origin/main once")
    deploy_cmd.add_argument("--repo", type=Path, required=True,
                            help="absolute canonical repository checkout")
    deploy_cmd.add_argument("--python", type=Path, default=Path(sys.executable),
                            help="absolute Python executable")
    deploy_cmd.add_argument("--state-root", type=Path, default=state_root(),
                            help="absolute canonical Agent OS state root")

    cancel_cmd = sub.add_parser("cancel", help="cancel a running mission")
    cancel_cmd.add_argument("mission_id")

    restore_cmd = sub.add_parser(
        "restore",
        help="restore-drill: verify the newest graph snapshot restores cleanly")
    restore_cmd.add_argument(
        "--verify", action="store_true",
        help="required; restores into a temporary directory and verifies "
             "database integrity plus the graph hash chain. The live database "
             "is never overwritten — in-place restore is deliberately "
             "unsupported.")

    checkpoint_cmd = sub.add_parser(
        "checkpoint", help="coordinated recovery checkpoint export and verify")
    checkpoint_sub = checkpoint_cmd.add_subparsers(
        dest="checkpoint_command", required=True)
    checkpoint_export = checkpoint_sub.add_parser(
        "export", help="export a sealed coordinated recovery checkpoint")
    checkpoint_export.add_argument(
        "destination", type=Path, help="checkpoint output directory (must not exist)")
    checkpoint_export.add_argument(
        "--state-root", type=Path, default=state_root(),
        help="absolute canonical Agent OS state root")
    checkpoint_verify = checkpoint_sub.add_parser(
        "verify", help="recompute every member digest and refuse any tamper")
    checkpoint_verify.add_argument(
        "directory", type=Path, help="checkpoint directory to verify")
    checkpoint_upload = checkpoint_sub.add_parser(
        "upload", help="encrypt a sealed checkpoint and upload it to the "
                       "object-storage destination postgres.json names")
    checkpoint_upload.add_argument(
        "checkpoint_dir", type=Path, help="sealed checkpoint directory to upload")
    checkpoint_upload.add_argument(
        "--state-root", type=Path, default=state_root(),
        help="absolute canonical Agent OS state root (postgres.json and receipt)")
    checkpoint_verify_remote = checkpoint_sub.add_parser(
        "verify-remote", help="read the uploaded manifest back and compare every digest")
    checkpoint_verify_remote.add_argument(
        "checkpoint_dir", type=Path, help="local sealed checkpoint directory to compare against")
    checkpoint_verify_remote.add_argument(
        "--state-root", type=Path, default=state_root(),
        help="absolute canonical Agent OS state root (postgres.json)")
    checkpoint_protect = checkpoint_sub.add_parser(
        "protect", help="scheduled run: export, upload and verify, keep only the newest local checkpoint")
    checkpoint_protect.add_argument(
        "--work-dir", type=Path, required=True, help="absolute directory outside the state root")
    checkpoint_protect.add_argument(
        "--state-root", type=Path, default=state_root(),
        help="absolute canonical Agent OS state root (postgres.json and receipt)")
    checkpoint_list_remote = checkpoint_sub.add_parser(
        "list-remote", help="list the checkpoints stored at the destination postgres.json names")
    checkpoint_list_remote.add_argument(
        "--state-root", type=Path, default=state_root(),
        help="absolute canonical Agent OS state root (postgres.json)")
    checkpoint_download = checkpoint_sub.add_parser(
        "download", help="rebuild one stored checkpoint locally from object storage alone")
    checkpoint_download.add_argument("name", help="checkpoint name from list-remote")
    checkpoint_download.add_argument("target", type=Path, help="new directory (must not exist)")
    checkpoint_download.add_argument(
        "--state-root", type=Path, default=state_root(),
        help="absolute canonical Agent OS state root (postgres.json)")
    checkpoint_sub.add_parser(
        "keygen", help="print a fresh base64 32-byte encryption_key for the escrow file")

    canary_start = sub.add_parser(
        "canary-start", help="record an exact five-queued-Idea cohort")
    canary_start.add_argument("idea_ids", nargs=5)
    canary_start.add_argument("--repo-root", type=Path, required=True)
    canary_start.add_argument("--goal-id", required=True)
    canary_start.add_argument("--actor", default="brian")
    canary_start.add_argument("--suite-version", default="1")
    canary_start.set_defaults(_execute=_canary_start)

    from .storage.recovery_restore import add_cli
    add_cli(sub)
    from .setup_readiness import add_cli as add_setup
    add_setup(sub)
    from .uninstall import add_cli as add_uninstall
    add_uninstall(sub)
    from .security_findings import add_cli as add_security
    add_security(sub)
    from .audit_package import add_cli as add_audit
    add_audit(sub)
    from .release_evidence import add_cli as add_release
    add_release(sub)
    from .impact_map import add_cli as add_code_map
    add_code_map(sub)
    from .risk_register import add_cli as add_risk_register
    add_risk_register(sub)
    from .review_threads import add_cli as add_review_threads
    add_review_threads(sub)
    from .external_candidate import add_cli as add_external
    add_external(sub)
    from .acceptance_check import add_cli as add_acceptance
    add_acceptance(sub)
    from .procedure_proposal import add_cli as add_procedure
    add_procedure(sub)
    from .program_admission import add_cli as add_program
    add_program(sub)
    from .owner_effort import add_cli as add_effort
    add_effort(sub)
    from .work_cli import add_cli as add_work
    add_work(sub)
    args = parser.parse_args(argv)
    if args.command == "work":
        # A terminal Agent API client; it never opens the state root.
        from .work_cli import cli as work_cli
        return work_cli(args)
    if args.command == "setup":
        # A fresh host has no state root yet; setup never opens one.
        from .setup_readiness import cli as setup_cli
        return setup_cli(args)
    if args.command == "uninstall":
        # Stops LaunchAgents and renames the state root; it never opens it.
        from .uninstall import cli as uninstall_cli
        return uninstall_cli(args)
    if args.command == "security":
        from .security_findings import cli as security_cli
        return security_cli(args)
    if args.command == "release":
        from .release_evidence import cli as release_cli
        return release_cli(args)
    if args.command == "code-map":
        from .impact_map import cli as code_map_cli
        return code_map_cli(args)
    if args.command == "risk-register":
        from .risk_register import cli as risk_register_cli
        return risk_register_cli(args)
    if args.command == "review-thread":
        from .review_threads import cli as review_cli
        return review_cli(args)
    if args.command == "external":
        from .external_candidate import cli as external_cli
        return external_cli(args)
    if args.command == "acceptance-check":
        from .acceptance_check import cli as acceptance_cli
        return acceptance_cli(args)
    if args.command == "mcp":
        # The HTTP client opens no local graph and grants no local writer
        # authority. Keep it usable on a handed-over observation host.
        from .mcp import serve_stdio
        return serve_stdio()
    if args.command == 'recover':
        from .storage.recovery_restore import cli
        return cli(args)
    from .storage.runtime import handover_record, selected_config
    handover = handover_record(getattr(args, 'state_root', state_root()))
    if handover is not None and args.command != 'checkpoint':
        # A fenced old primary only exports or verifies checkpoints.
        print(json.dumps({'ok': False, 'error': 'storage.writer_handed_over',
                          'to': handover.get('to')}), file=sys.stderr)
        return 2
    native_config = selected_config(getattr(args, 'state_root', state_root()))
    if native_config is not None:
        os.environ['AGENTOS_POSTGRES_CONFIG'] = native_config
    if native_config is None and args.command in (
            "scoreboard", "impact", "diff", "audit", "procedure", "evidence", "replay"):
        return _native_runtime_unavailable()

    if args.command == "state-permissions":
        report = audit_state_permissions(repair=args.repair)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "principal":
        from .principals import PrincipalError
        from .storage.cli_principals import open_principals
        try:
            with open_principals(state_root(), args.admin_dsn_file) as store:
                if args.principal_command == "create":
                    principal, token = store.create(
                        args.principal_id, scope=args.scope,
                        expires_at=args.expires_at)
                    result = {**principal.as_dict(), "token": token}
                elif args.principal_command == "list":
                    result = [principal.as_dict() for principal in store.list()]
                elif args.principal_command == "rotate":
                    rotate_kwargs = {}
                    if args.expires_at is not None:
                        rotate_kwargs["expires_at"] = args.expires_at
                    principal, token = store.rotate(
                        args.principal_id, **rotate_kwargs)
                    result = {**principal.as_dict(), "token": token}
                elif args.principal_command == "owner":
                    result = store.set_owner(
                        args.principal_id, not args.clear).as_dict()
                else:
                    result = store.revoke(args.principal_id).as_dict()
        except PrincipalError as exc:
            print(json.dumps({"error": exc.code, "detail": exc.detail}))
            return 1
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "tui":
        # A pure API client: no local graph, no service construction.
        from .tui import main as tui_main
        forwarded: list[str] = []
        if args.base:
            forwarded += ["--base", args.base]
        if args.token:
            forwarded += ["--token", args.token]
        return tui_main(forwarded)

    if args.command == "doctor":
        # Capture bootstrap-only key presence at construction time before any
        # other work. Fresh shells without AGENTOS_DISABLED_ENGINES /
        # AGENTOS_ENGINE_SLOTS / AGENTOS_REPO_SLOTS fall back to registry
        # defaults and must not present that as live-service owner posture.
        present_bootstrap = present_bootstrap_posture_keys()
        absent_bootstrap = absent_bootstrap_posture_keys(present_bootstrap)
        posture_provenance = resolve_posture_provenance(
            live_service=False,
            present_bootstrap_keys=present_bootstrap,
        )
        service = build_service()
        try:
            report = diagnose(
                service.graph,
                probe_hosts=True,
                engine_capabilities=service.engine_capabilities(),
                posture_provenance=posture_provenance,
                present_bootstrap_keys=present_bootstrap,
                bootstrap_engine_slots=dict(service.engine_slots or {}),
            )
            warning = process_local_posture_warning(absent_bootstrap)
            if hasattr(service.graph, 'database'):
                from .storage.performance import operator_report
                report['database_performance'] = operator_report(service.graph)
            if warning:
                print(warning, file=sys.stderr)
            print(json.dumps(report, indent=2))
        finally:
            service.graph.close()
        return 0

    if args.command == "phase-dwell":
        from .phase_analytics import (
            graph_run_labels, phase_dwell_section, rebuild_baselines)
        if args.action == "rebuild":
            if native_config is None:
                return _native_runtime_unavailable()
            labels = graph_run_labels(report_source(state_root()))
            print(json.dumps(
                rebuild_baselines(state_root(), labels=labels), indent=2))
        else:
            print(json.dumps(phase_dwell_section(state_root()), indent=2))
        return 0

    if args.command == "failures":
        from .failure_index import (
            graph_event_rows, rebuild_index, similar_failures)
        root = state_root()
        if args.action in ("rebuild", "odds") and native_config is None:
            return _native_runtime_unavailable()
        if args.action == "rebuild":
            rows = graph_event_rows(report_source(state_root()))
            print(json.dumps(rebuild_index(rows, root), indent=2))
        elif args.action == "odds":
            from .advisory_analytics import retry_economics
            report = retry_economics(graph_event_rows(report_source(state_root())))
            needle = " ".join(args.query).strip().lower()
            if needle:
                report["cells"] = [
                    cell for cell in report["cells"]
                    if needle in cell["failure"].lower()]
            print(json.dumps(report, indent=2))
        else:
            print(json.dumps(similar_failures(
                " ".join(args.query), root), indent=2))
        return 0

    if args.command == "rebuild-projections":
        if native_config is None:
            return _native_runtime_unavailable()
        from .projection_cli import native_rebuild
        return native_rebuild(state_root(), args)

    if args.command == "restore":
        if not args.verify:
            print(json.dumps({
                "error": "restore_requires_verify",
                "detail": "in-place restore is deliberately unsupported; "
                          "re-run with --verify for the non-destructive drill",
            }))
            return 2
        if native_config is None:
            return _native_runtime_unavailable()
        from .storage.native_restore import cli_verify
        return cli_verify(state_root(), native_config)

    if args.command == "checkpoint":
        from .storage.database import StorageError
        from .storage.recovery_checkpoint import (
            CheckpointVerificationError, export, verify,
        )
        from .storage import checkpoint_upload as uploads
        if args.checkpoint_command == "export":
            try:
                manifest = export(args.state_root, args.destination)
            except StorageError as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
                return 1
            # Scheduler hook: a sealed export is followed by an encrypted
            # upload only when the policy key is on and postgres.json names
            # a destination. The export on disk stands even if the upload fails.
            try:
                followed = uploads.after_export(args.state_root, args.destination)
            except StorageError as exc:
                print(json.dumps({"ok": False, "manifest": manifest, "error": str(exc),
                                  "upload": {"uploaded": False, "reason": "upload_failed"}},
                                 indent=2, default=str))
                return 1
            print(json.dumps({"ok": True, "manifest": manifest, "upload": followed},
                             indent=2, default=str))
            return 0
        if args.checkpoint_command == "keygen":
            print(uploads.generate_encryption_key())
            return 0
        if args.checkpoint_command in ("upload", "verify-remote", "list-remote", "download", "protect"):
            try:
                destination, escrow_file = uploads.destination_for(args.state_root)
                if args.checkpoint_command == "protect":
                    result = {"ok": True, **uploads.protect(args.state_root, args.work_dir)}
                elif args.checkpoint_command == "list-remote":
                    result = {"ok": True, "checkpoints": uploads.list_remote(destination, escrow_file=escrow_file)}
                elif args.checkpoint_command == "download":
                    result = {"ok": True, "download": uploads.download(
                        destination, args.name, args.target, escrow_file=escrow_file)}
                elif args.checkpoint_command == "upload":
                    receipt = uploads.upload(args.checkpoint_dir, destination, escrow_file=escrow_file)
                    uploads.record_receipt(args.state_root, receipt)
                    result = {"ok": True, "receipt": receipt}
                else:
                    result = {"ok": True, "remote": uploads.verify_remote(
                        destination, args.checkpoint_dir, escrow_file=escrow_file)}
            except CheckpointVerificationError as exc:
                print(json.dumps({"ok": False, "error": str(exc), "problems": exc.problems},
                                 indent=2, default=str))
                return 1
            except StorageError as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
                return 1
            print(json.dumps(result, indent=2, default=str))
            return 0
        try:
            manifest = verify(args.directory)
        except CheckpointVerificationError as exc:
            print(json.dumps(
                {"ok": False, "error": str(exc), "problems": exc.problems},
                indent=2, default=str))
            return 1
        except StorageError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        print(json.dumps({"ok": True, "manifest": manifest}, indent=2, default=str))
        return 0

    if args.command in ("canary-start", "auth"):
        return args._execute(args)

    if args.command == "scoreboard":
        from .scoreboard import compute
        graph = reports.enter_context(open_report_graph(report_source(state_root())))
        rows = canonical_mission_rows(graph, tolerate_missing=True)
        report = compute(graph, rows)
        print(json.dumps(report, indent=2))
        return 0

    if args.command in ("impact", "diff"):
        from .impact import artifact_diff, artifact_impact
        from .graph import GraphError
        graph = reports.enter_context(open_report_graph(report_source(state_root())))
        try:
            result = (artifact_impact(graph, args.node_id)
                      if args.command == "impact"
                      else artifact_diff(graph, args.node_id, args.against))
        except GraphError as exc:
            # An unknown id is routinely an ARCHIVED id after an epoch cut,
            # not corruption — answer usefully instead of a traceback.
            print(json.dumps({
                "error": getattr(exc, "code", "graph.node_not_found"),
                "detail": ("node not in the live graph; if it predates an "
                           "epoch cut, query the archive under "
                           "<state-root>/archive/"),
            }, indent=2))
            return 1
        print(json.dumps(result, indent=2, default=str))
        return 0

    if args.command == "audit":
        from .audit_package import cli as audit_cli
        return audit_cli(args, graph_opener=lambda: reports.enter_context(
            open_report_graph(report_source(state_root()))))

    if args.command == "procedure":
        from .procedure_proposal import cli as procedure_cli
        return procedure_cli(args, graph_opener=lambda: reports.enter_context(
            open_report_graph(report_source(state_root()))))

    if args.command == "program":
        # record appends a revision, so this opens the writable graph.
        from .program_admission import cli as program_cli
        from .storage.runtime import open_graph
        graph = open_graph(state_root())
        reports.callback(graph.close)
        return program_cli(args, graph_opener=lambda: graph)

    if args.command == "effort":
        # record appends an owner.effort Event, so this opens the writable graph.
        from .owner_effort import cli as effort_cli
        from .storage.runtime import open_graph
        graph = open_graph(state_root())
        reports.callback(graph.close)
        return effort_cli(args, graph_opener=lambda: graph)

    if args.command == "evidence":
        from .evidence import evidence_pack, render_markdown
        from .graph import GraphError
        graph = reports.enter_context(open_report_graph(report_source(state_root())))
        rows = canonical_mission_rows(
            graph, mission_id=args.mission_id, tolerate_missing=True)
        state = str(rows[0]["state"]) if rows else None
        try:
            pack = evidence_pack(graph, args.mission_id, mission_state=state)
        except GraphError as exc:
            print(json.dumps({
                "error": getattr(exc, "code", "graph.node_not_found"),
                "detail": ("mission not in the live graph; if it predates an "
                           "epoch cut, query the archive under "
                           "<state-root>/archive/"),
            }, indent=2))
            return 1
        rendered = (render_markdown(pack) if args.markdown
                    else json.dumps(pack, indent=2, default=str))
        if args.out is not None:
            args.out.write_text(rendered, encoding="utf-8")
            print(json.dumps({"written": args.out.as_posix()}))
        else:
            print(rendered)
        return 0
    if args.command == "replay":
        from .replay import replay_mission
        from .graph import GraphError
        try:
            graph = reports.enter_context(open_report_graph(report_source(state_root())))
            rows = canonical_mission_rows(
                graph, mission_id=args.mission_id, tolerate_missing=True)
            state = str(rows[0]["state"]) if rows else None
            document = replay_mission(graph, args.mission_id, mission_state=state)
            rendered = json.dumps(document, indent=2, default=str)
            if args.out is not None:
                output, root = args.out.resolve(), state_root().resolve()
                if output == root or root in output.parents:
                    print(json.dumps({"error": "replay.output_inside_state_root",
                                      "path": output.as_posix()}))
                    return 1
                output.write_text(rendered, encoding="utf-8")
                print(json.dumps({"written": output.as_posix()}))
            else:
                print(rendered)
            return 0
        except GraphError as exc:
            print(json.dumps({"error": exc.code, "detail": exc.detail}))
            return 1
    if args.command == "roles":
        from .roles import list_role_presets
        print(json.dumps(list_role_presets(), indent=2))
        return 0

    if args.command == "deploy-once":
        from .deploy import DeployConfig, DeployError, deploy_once
        try:
            result = deploy_once(DeployConfig(
                repo=args.repo.resolve(), python=Path(os.path.abspath(args.python)),
                state_root=args.state_root.resolve()))
        except DeployError as exc:
            print(json.dumps({"status": "error", "detail": str(exc)}))
            return 1
        print(json.dumps(result, indent=2))
        return 0

    service = build_service()
    if args.command in ("serve", "worker", "brain"):
        from .heap_report import arm_gc_posture
        from .storage.report_walks import install as read_walk_reports
        arm_gc_posture()
        # History walks run only in the reports plane serve supervises (#1241).
        read_walk_reports(service.graph)
    if args.command == "serve":
        from .server import serve
        from .governance_cli import server_options
        serve(service, port=args.port, ts_identity=args.ts_identity,
              **({"startup_proof": True} if args.startup_proof else {}), **server_options(args))
        return 0

    if args.command == "worker":
        from .worker import run_worker
        print("agentos worker plane: driving missions "
              f"(state root {service.state_root})")
        try:
            run_worker(service)
        except KeyboardInterrupt:
            pass
        return 0

    if args.command == "brain":
        from .brain_plane import run_brain
        print("agentos brain plane: driving Brain turns "
              f"(state root {service.state_root})")
        try:
            run_brain(service)
        except KeyboardInterrupt:
            pass
        return 0

    if args.command == "backlog-import":
        from .backlog import import_backlog
        path = args.path.resolve()
        repo_root = Path(args.repo).resolve() if args.repo \
            else path.parent.parent.resolve()
        if not (repo_root / ".git").exists():
            print(json.dumps({"error": "repo_root_not_a_git_repo",
                              "repo_root": repo_root.as_posix()}))
            return 1
        result = import_backlog(
            service, path, repo_root=repo_root.as_posix())
        print(json.dumps(result, indent=2))
        return 0

    out: object
    if args.command == "idea":
        out = service.new_idea(
            idea_text=args.text, repo_root=args.repo, engine=args.engine,
            role=args.role, execution_engine=args.execute,
            review_engine=args.review,
        )
    elif args.command == "plan-queued":
        out = service.plan_queued_idea(
            args.idea_id, args.engine, role=args.role,
            execution_engine=args.execute, review_engine=args.review,
        )
    elif args.command == "reply":
        out = service.reply(
            conversation_id=args.conversation_id, message=args.message,
        )
    elif args.command == "approve":
        out = service.approve(
            mission_id=args.mission_id, digest=args.digest,
            base_commit=args.base, override_preflight=args.override_preflight,
            preflight_override_reason=args.preflight_override_reason,
        )
    elif args.command == "run":
        out = service.start_run(mission_id=args.mission_id)
    elif args.command == "retry":
        out = service.retry_run(args.mission_id)
    elif args.command == "poll":
        out = service.poll(mission_id=args.mission_id)
    elif args.command == "show":
        out = service.show(args.mission_id)
    elif args.command == "list":
        out = service.list_missions()
    elif args.command == "decisions":
        out = service.open_decisions()
    elif args.command == "cancel":
        out = service.cancel(args.mission_id)
    else:  # pragma: no cover
        parser.error("unknown command")
        return 2
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
