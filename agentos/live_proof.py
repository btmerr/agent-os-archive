"""Opt-in, read-only feature probes bound to the process serving the response."""

import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .graph import GraphError
from .ids import content_digest, utc_now
from .mission import MissionError, check_approval, mission_digest
from .mission_contract import ParsedMission, mission_contract, parse_mission_payload
from .projections import canonical_mission_rows
from .repo_identity import resolve_repository_identity
from .runner.worktrees import WorktreeManager
from .usage import parse_timestamp
from .workflow_profiles import guarded as guarded_mode, recorded_binding


ACTOR = "agentos-live-proof"
COMMIT_HEADER = "X-AgentOS-Commit"


def validate_live_probe(probe) -> list[str]:
    if not isinstance(probe, dict) or set(probe) != {"kind", "method", "path", "expect"}:
        return ["Expected kind, method, path, and expect only"]
    if probe["kind"] != "http" or probe["method"] != "GET":
        return ["Only read-only HTTP GET probes are supported"]
    path = probe["path"]
    if not isinstance(path, str):
        return ["Probe path must be text"]
    try:
        parsed = urlsplit(path)
    except ValueError:
        return ["Invalid API path"]
    if (not path.startswith("/api/") or parsed.scheme or parsed.netloc or parsed.fragment
            or ".." in unquote(parsed.path).split("/") or "readiness" in parsed.path
            or any(c in path for c in "\r\n\0")):
        return ["Use a same-origin feature API path, not readiness or a redirect"]
    expect = probe["expect"]
    if (not isinstance(expect, dict) or set(expect) - {"status", "body_contains", "json_path"}
            or type(expect.get("status")) is not int or not 200 <= expect["status"] < 300):
        return ["Expected status must be a successful HTTP status"]
    contains = expect.get("body_contains")
    paths = expect.get("json_path")
    if contains is not None and (not isinstance(contains, str) or not contains):
        return ["body_contains must be non-empty text"]
    if paths is not None and (not isinstance(paths, dict) or not paths
            or not all(isinstance(key, str) and key for key in paths)):
        return ["json_path must map non-empty dotted paths to expected values"]
    if not contains and not paths:
        return ["A status alone is not a feature observation"]
    return []


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(path, *, port=4747, token=None):
    """Fixed loopback destination, no proxy, redirects, or credential forwarding."""
    headers = {"Cache-Control": "no-cache"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"http://127.0.0.1:{int(port)}{path}", headers=headers, method="GET")
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        response = opener.open(request, timeout=5)
    except HTTPError as exc:
        response = exc
    with response:
        body = response.read(1_048_577)
        if len(body) > 1_048_576:
            raise ValueError("Probe response exceeds one MiB")
        return response.status, dict(response.headers), body.decode("utf-8")


def observe(probe, commit, *, fetcher=fetch):
    problems = validate_live_probe(probe)
    if problems:
        return {"signal": "unavailable", "reason": problems[0]}
    try:
        status, headers, body = fetcher(probe["path"])
        observed = {key.lower(): value for key, value in headers.items()}.get(COMMIT_HEADER.lower())
        if not re.fullmatch("[0-9a-f]{40}", str(commit)) or observed != commit:
            return {"signal": "unavailable", "reason": "serving_commit_unproven"}
        expect = probe["expect"]
        passed = status == expect["status"]
        if expect.get("body_contains"):
            passed = passed and expect["body_contains"] in body
        if expect.get("json_path"):
            document = json.loads(body)
            for path, expected in expect["json_path"].items():
                value = document
                try:
                    for part in path.split("."):
                        value = value[int(part)] if isinstance(value, list) else value[part]
                except (KeyError, IndexError, TypeError, ValueError):
                    passed = False
                    continue
                passed = passed and type(value) is type(expected) and value == expected
        return {"signal": "passed" if passed else "failed", "http_status": status}
    except Exception as exc:
        # No body, URL credentials, exception text, or token enters the graph.
        return {"signal": "unavailable", "reason": type(exc).__name__}


def _latest(graph, kind, **equals):
    rows = graph.events_with_kind_prefix(kind_prefix=kind, payload_equals=equals,
                                        creator=ACTOR, limit=1, newest_first=True)
    return rows[0] if rows else None


def criterion_result(graph, bundle, obligation):
    criterion = obligation["criterion"]
    digest = content_digest(obligation.get("probe"))
    deployment = _latest(graph, "live.deployment")
    commit = deployment.payload.get("deployed_commit") if deployment else None
    prior = _latest(graph, "live.probe", mission_id=bundle.mission.id, criterion=criterion)
    classification = "unobserved"
    if prior and commit and not validate_live_probe(obligation.get("probe")):
        if prior.payload.get("deployed_commit") != commit or prior.payload.get("probe_digest") != digest:
            classification = "invalidated"
        else:
            classification = {"passed": "verified", "failed": "violated"}.get(
                prior.payload.get("signal"), "unobserved")
    retirement = _retirement_for(graph, bundle.mission.id, criterion, digest)
    return {"criterion": criterion, "required_proof_type": "live",
            "required": obligation["required"], "classification": classification,
            "evidence_refs": [prior.id] if prior else [],
            "candidate_binding": {"deployed_commit": commit, "probe_digest": digest},
            **({"retirement": {"event_id": retirement.id,
                               "reason": retirement.payload["reason"]}}
               if retirement else {})}


def _linked_ids(graph, node_id, edge_type, direction="out"):
    return {node.id for _, node in graph.neighbors(
        node_id, edge_type=edge_type, direction=direction)}


def _retirement_approval(graph, mission):
    """The latest approval gate and effective Answer must be the owner's."""
    decisions = [node for _, node in graph.neighbors(
        mission.id, edge_type="decides", direction="in")
        if node.type == "Decision" and "approve" in (node.payload.get("options") or [])]
    decision = max(decisions, key=lambda node: node.id, default=None)
    if (decision is None or decision.provenance.get("creator") != "agentos"
            or _linked_ids(graph, decision.id, "decides") != {mission.id}):
        raise ValueError("retirement.approval_decision_invalid")
    answers = [node for _, node in graph.neighbors(
        decision.id, edge_type="answers", direction="in") if node.type == "Answer"]
    answer = max(answers, key=lambda node: node.id, default=None)
    mode = str(answer.payload.get("workflow_mode")) if answer is not None else ""
    try:
        recorded_binding(
            mode, answer.payload.get("workflow_profile") if answer else None)
    except ValueError as exc:
        raise ValueError("retirement.owner_approval_required") from exc
    if (answer is None or answer.payload.get("choice") != "approve"
            or answer.payload.get("approver") != "brian"
            or answer.provenance.get("creator") != "brian"
            or not answer.provenance.get("harness_version")
            or not guarded_mode(mode)
            or "goal_delegation" in answer.payload
            or _linked_ids(graph, answer.id, "answers") != {decision.id}):
        raise ValueError("retirement.owner_approval_required")
    check_approval(dict(mission.payload), approved_digest=answer.payload.get("digest"),
                   approved_base_commit=answer.payload.get("base_commit"))
    if (decision.payload.get("mission_digest") != answer.payload["digest"]
            or decision.payload.get("base_commit") != answer.payload["base_commit"]):
        raise ValueError("retirement.decision_binding_invalid")
    return {"approval_decision_id": decision.id, "approval_answer_id": answer.id,
            "approved_base_commit": answer.payload["base_commit"]}


def _retirement_targets(graph, entries, identity):
    """Resolve every entry before the caller writes any application evidence."""
    targets = []
    for entry in entries:
        target = graph.require(entry.mission_id)
        contract = mission_contract(target.payload)
        obligations = target.payload.get("criterion_obligations")
        if (target.type != "Mission" or not isinstance(obligations, list)
                or resolve_repository_identity(contract.repository.root) != identity
                or contract.success_criteria.count(entry.criterion) != 1):
            raise ValueError("retirement.target_mission_invalid")
        matches = [item for item in obligations if isinstance(item, dict)
                   and item.get("criterion") == entry.criterion]
        if (len(matches) != 1 or matches[0].get("required_proof_type") != "live"
                or type(matches[0].get("required")) is not bool
                or validate_live_probe(matches[0].get("probe"))
                or content_digest(matches[0]["probe"]) != entry.probe_digest):
            raise ValueError("retirement.target_probe_invalid")
        targets.append({"mission_id": target.id, "criterion": entry.criterion,
                        "probe_digest": entry.probe_digest, "reason": entry.reason})
    return targets


def _retirement_declaration(graph, mission, commit, repository_root):
    from .goal_acceptance import _binding
    parsed = parse_mission_payload(dict(mission.payload))
    if mission.type != "Mission" or not isinstance(parsed, ParsedMission):
        raise ValueError("retirement.mission_invalid")
    repo, _ = _binding(graph, mission.id)
    row = canonical_mission_rows(graph, mission_id=mission.id)[0]
    if row.get("run_id") not in _linked_ids(graph, mission.id, "executed_as"):
        raise ValueError("retirement.merge_run_unbound")
    identity = resolve_repository_identity(repo)
    if (not re.fullmatch("[0-9a-f]{40}", str(commit))
            or not _includes_merge(graph, mission, commit, repository_root)):
        raise ValueError("retirement.deployment_unproven")
    authority = _retirement_approval(graph, mission)
    targets = _retirement_targets(graph, parsed.contract.retires_live_probes, identity)
    return targets, {**authority, "repository_identity": identity,
                     "retiring_mission_id": mission.id,
                     "retiring_mission_digest": mission_digest(dict(mission.payload))}


def _valid_retirement(graph, event, repository_root=None):
    """Application evidence is useful only while its original consent validates."""
    try:
        payload = event.payload
        if payload.get("kind") != "live.retirement" or event.provenance.get("creator") != ACTOR:
            return False
        mission = graph.require(payload["retiring_mission_id"])
        targets, authority = _retirement_declaration(
            graph, mission, payload["application_serving_commit"], repository_root)
        target = {key: payload[key] for key in ("mission_id", "criterion", "probe_digest", "reason")}
        return (target in targets
                and all(payload.get(key) == value for key, value in authority.items())
                and {mission.id, target["mission_id"]} <= _linked_ids(
                    graph, event.id, "produced", "in"))
    except (GraphError, MissionError, KeyError, TypeError, ValueError, OSError):
        return False


def _retirement_for(graph, mission_id, criterion, probe_digest, repository_root=None):
    # Produced edges are unbounded and survive graph reopening; forged newer
    # Events cannot hide an older valid application behind a query limit.
    for _, event in graph.neighbors(mission_id, edge_type="produced"):
        if (event.type == "Event" and event.payload.get("criterion") == criterion
                and event.payload.get("mission_id") == mission_id
                and event.payload.get("probe_digest") == probe_digest
                and _valid_retirement(graph, event, repository_root)):
            return event
    return None


def _apply_retirements(graph, commit, repository_root):
    for row in _merged_rows(graph):
        mission = graph.require(row["mission_id"])
        if not mission.payload.get("retires_live_probes"):
            continue
        with graph.transaction() as tx:
            try:
                targets, authority = _retirement_declaration(graph, mission, commit, repository_root)
            except (GraphError, MissionError, KeyError, TypeError, ValueError, OSError):
                continue
            for target in targets:
                if _retirement_for(graph, target["mission_id"], target["criterion"],
                                   target["probe_digest"], repository_root):
                    continue
                event = tx.put_node("Event", {
                    "kind": "live.retirement", **target, **authority,
                    "application_serving_commit": commit, "observed_at": utc_now(),
                }, {"creator": ACTOR})
                for source in {mission.id, target["mission_id"]}:
                    tx.put_edge(source, event.id, "produced")


def _includes_merge(graph, mission, commit, repository_root):
    from .goal_acceptance import _binding
    try:
        repo, merged = _binding(graph, mission.id)
        checkout = Path(repository_root or repo)
        if resolve_repository_identity(repo) != resolve_repository_identity(checkout):
            return False
        return WorktreeManager._run_git(
            checkout, "merge-base", "--is-ancestor", merged, commit).returncode == 0
    except Exception:
        return False


def _changed_event(graph, kind, payload, *, mission_id=None, criterion=None):
    keys = {"mission_id": mission_id, "criterion": criterion} if mission_id else {}
    prior = _latest(graph, kind, **keys)
    if prior and all(prior.payload.get(key) == value for key, value in payload.items()):
        return prior
    event = graph.put_node("Event", {"kind": kind, **payload, "observed_at": utc_now()}, {"creator": ACTOR})
    if mission_id:
        graph.put_edge(mission_id, event.id, "produced")
    return event


def _notify_regression(graph, notifier, mission, criterion, commit, result):
    """Notify once per open regression episode; silent without a prior pass.

    Episode identity is the id of the most recently recorded passing
    observation for this exact mission+criterion: stable across repeated
    failures — even when diagnostic text or the observed commit changes —
    and distinct again once a fresh pass is recorded before the next
    failure. A probe that has never recorded a pass opens no episode.
    """
    if result.get("http_status") in (401, 403):
        return  # Missing access is not evidence of a feature regression.
    last_pass = _latest(graph, "live.probe", mission_id=mission.id,
                        criterion=criterion, signal="passed")
    if last_pass is None:
        return
    goal = mission_contract(mission.payload).goal.strip() or mission.id
    detail = (f"HTTP {result['http_status']}" if result.get("http_status") is not None
              else "assertion failed")
    notification = {
        "title": f"Live regression: {criterion}"[:70],
        "body": (f"Mission {mission.id} ({goal}) no longer passes its live probe "
                f"for \"{criterion}\" on commit {commit} ({detail})."),
        # No workflow state: the Mission stays MERGED for the life of this
        # episode, so pinning to a real lifecycle state would make
        # notify_state's staleness check (state must match the Mission's
        # current row state) discard this member before it ever delivers.
        "state": None,
        "transition": f"{criterion}:{last_pass.id}",
        "event_class": "live_regression",
    }
    if hasattr(graph, 'database'):
        from .storage.notification_warnings import notify
        notify(notifier, mission, notification)
        return
    with graph.lock:
        notifier.notify_state(mission, notification)


def _merged_rows(graph):
    from .storage.mission_rows import PostgresMissionRows
    return PostgresMissionRows(graph.database, graph.scope, graph.project).all_current(states=('MERGED',))


def check_registered(graph, *, fetcher=fetch, repository_root=None, tick=None, notifier=None):
    """Retain changed results only; never alter Mission state or release gates."""
    from .goal_acceptance import _binding
    probes = []
    declarations = False
    for row in _merged_rows(graph):
        mission = graph.require(row["mission_id"])
        declarations = declarations or bool(mission.payload.get("retires_live_probes"))
        obligations = [item for item in (mission.payload.get("criterion_obligations") or [])
                       if isinstance(item, dict) and item.get("required_proof_type") == "live"]
        if not obligations:
            continue
        try:
            repo, _ = _binding(graph, mission.id)
        except (KeyError, ValueError):
            continue  # No merge receipt is not permission to probe current HEAD.
        if repository_root is not None:
            try:
                if resolve_repository_identity(repo) != resolve_repository_identity(repository_root):
                    continue
            except Exception:
                continue
        probes.extend((mission, obligation) for obligation in obligations)
    if not probes and not declarations:
        return {"checked": 0, "results": []}
    if notifier is None:
        from .attention import Notifier
        notifier = Notifier(graph)
    commit = None
    try:
        status, _, body = fetcher("/api/v1/readiness")
        readiness = json.loads(body)
        build = readiness.get("build", {})
        if status == 200 and readiness.get("status") == "ready" and build.get("exact") is True:
            candidate = build.get("commit")
            if re.fullmatch("[0-9a-f]{40}", str(candidate)):
                commit = candidate
    except Exception:
        pass
    _changed_event(graph, "live.deployment", {"deployed_commit": commit})
    if commit:
        _apply_retirements(graph, commit, repository_root)
    probes = [(mission, obligation) for mission, obligation in probes
              if not _retirement_for(graph, mission.id, obligation.get("criterion"),
                                     content_digest(obligation.get("probe")), repository_root)]
    if not probes:
        return {"checked": 0, "results": []}
    # Retired targets consume neither requests nor pagination slots.
    page = int(time.time() // 120 if tick is None else tick) % ((len(probes) + 7) // 8)
    probes = sorted(probes, key=lambda item: (item[0].id, str(item[1].get("criterion"))))[page * 8:page * 8 + 8]
    results = []
    for mission, obligation in probes:
        probe = obligation.get("probe")
        result = {"signal": "unavailable", "reason": "readiness_unavailable"}
        if commit:
            result = (observe(probe, commit, fetcher=fetcher)
                      if _includes_merge(graph, mission, commit, repository_root)
                      else {"signal": "unavailable", "reason": "merge_not_proven_deployed"})
        payload = {"mission_id": mission.id, "criterion": obligation.get("criterion"),
                   "deployed_commit": commit, "probe_digest": content_digest(probe), **result}
        event = _changed_event(graph, "live.probe", payload,
                               mission_id=mission.id, criterion=obligation.get("criterion"))
        results.append({"event_id": event.id, **payload})
        if result["signal"] == "failed":
            _notify_regression(graph, notifier, mission, obligation.get("criterion"),
                               commit, result)
    return {"checked": len(results), "results": results}


def check_state(state_root, repository_root):
    """Watchdog entry: configured graph only; no credentials or lifecycle effects."""
    from .storage.runtime import selected_config
    if selected_config(state_root) is None:
        return {"checked": 0, "reason": "graph_missing"}
    from .storage.maintenance import check_live_probes
    return check_live_probes(state_root, repository_root)


def preflight(payload):
    return [{"code": "live_probe.invalid", "severity": "blocking", "message": problem}
            for row in (payload.get("criterion_obligations") or []) if isinstance(row, dict)
            and row.get("required_proof_type") == "live"
            for problem in validate_live_probe(row.get("probe"))]


def merge_time(graph, bundle, state, run_id, settlement):
    """Read the shared settlement's selected merge Receipt, never Mission clocks."""
    from .evidence import _settlement_view
    if state != "MERGED":
        return None
    view = _settlement_view(graph, bundle, state, run_id, settlement)
    receipt = (view.get("proof") or {}).get("receipt") or {}
    if receipt.get("creator") != "agentos":
        return None
    try:
        return parse_timestamp(receipt.get("created_at"))
    except (ValueError, OverflowError):
        return None


def summarize(certificates, *, generated_at=None):
    """Count recorded live proof, never imply continuous service availability."""
    result = {"required_probes": 0, "verified_probes": 0, "failed_probes": 0,
              "merged_unobserved_live": 0, "merged_live_failed": 0}
    unobserved_times = []
    for state, certificate, merged_at in certificates:
        rows = [row for row in (certificate or {}).get("criteria", [])
                if row.get("required") and row.get("required_proof_type") == "live"]
        classes = [row["classification"] for row in rows]
        result["required_probes"] += len(rows)
        result["verified_probes"] += classes.count("verified")
        result["failed_probes"] += classes.count("violated")
        if state == "MERGED" and classes:
            if "violated" in classes:
                result["merged_live_failed"] += 1
            elif any(value != "verified" for value in classes):
                result["merged_unobserved_live"] += 1
                unobserved_times.append(merged_at)
    now = parse_timestamp(generated_at)
    result["oldest_unobserved_age_seconds"] = (
        max(0, (now - min(unobserved_times)).total_seconds())
        if now is not None and unobserved_times and None not in unobserved_times
        else None)
    total = result["required_probes"]
    return {**result, "verified_rate": result["verified_probes"] / total if total else None,
            "basis": "latest recorded commit-bound observations, not continuous uptime"}
