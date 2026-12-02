"""Real Work recovery controls on a disposable native service; no real providers."""

import argparse
from contextlib import ExitStack, contextmanager
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

REQUIRED_EXTRAS = (("playwright", "browser"),)
ROOT = Path(__file__).resolve().parents[1]
LOGIN = "recovery-proof@example.invalid"
VIEWPORTS = (("desktop", 1440, 900), ("phone", 390, 844))
BROWSER_ENV = "AGENTOS_GATE_BROWSER_EXECUTABLE"


class BrowserCaseFailed(AssertionError):
    def __init__(self, observation):
        self.observation = observation
        super().__init__(observation['error'])


def git(root, *args):
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=root, text=True).strip()


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


FEEDBACK_NODES = "#announcement, .build-detail [role=alert], .build-detail [role=status], .build-detail [aria-live]"


def feedback(page):
    return page.locator(FEEDBACK_NODES).evaluate_all("nodes => nodes.map(node => { "
        "const box=node.getBoundingClientRect(), css=getComputedStyle(node); return {text:node.textContent, "
        "aria_live:node.getAttribute('aria-live'),width:box.width,height:box.height,clip:css.clip, "
        "clip_path:css.clipPath,overflow:css.overflow,display:css.display,visibility:css.visibility}; })")


def fixture_load():
    return {'load_1m': round(os.getloadavg()[0], 2), 'cpus': os.cpu_count()}


def browser_diagnostics(page, posts, network, fault, started):
    """Bounded fixture observations; never retain headers, cookies or credentials."""
    from agentos.brain_gate import redact_diagnostics
    result = {'posts': posts[:10], 'network': network[:40],
              'native_answer_events': list(fault.get('answer_events', []))[:10],
              'elapsed_seconds': round(time.monotonic() - started, 3), 'fixture_load': fixture_load()}
    for name, read in (
            ('feedback', lambda: feedback(page)),
            ('clicks', lambda: page.evaluate('window.__recoveryProofClicks || []')),
            ('controls', lambda: page.locator('[data-decision-choice]').evaluate_all(
                "nodes => nodes.map(n => ({choice:n.dataset.decisionChoice,disabled:n.disabled,"
                "connected:n.isConnected,text:n.textContent.slice(0,300)}))"))):
        try:
            result[name] = read()
        except Exception as error:
            result[name] = {'unavailable': type(error).__name__}
    return redact_diagnostics(result)


@contextmanager
def interrupted_candidate(service, root, payload, label):
    from agentos.candidate_pipeline import CandidatePipeline
    from agentos.mission import mission_digest
    from agentos.runner.process import ProcessHandle, RunPaths
    from agentos.storage.workflow import WorkflowStore
    graph = service.graph
    body = copy.deepcopy(payload)
    body.update(engine="claude", goal="Browser recovery " + label)
    body["limits"].update(max_fix_runs=0, max_diff_lines=5)
    body["repository"]["slug"] = None
    body["delivery"]["requires_human"] = False
    # Publish the complete approved fixture atomically; concurrent HTTP reads
    # must never observe a partially seeded approval or workflow.
    with graph.transaction() as tx:
        decision = tx.put_node("Decision", {"kind": "approve", "mission_digest": mission_digest(body)}, {"creator": "fixture"})
        answer = tx.put_node("Answer", {"choice": "approve", "workflow_mode": "guarded",
            "digest": mission_digest(body), "base_commit": body["repository"]["base_commit"]}, {"creator": "fixture"})
        tx.put_edge(answer.id, decision.id, "answers")
        WorkflowStore(graph.database).create(graph.scope, graph.project, mission_id=label,
            goal=body["goal"], key=label, mission_payload=body, decision_id=decision.id)
        service._command(label, 'APPROVED', trigger='approve', cursor=service._cursor(label), drive_effects=False)
    manager = service._worktree_manager(body["repository"]["root"])
    allocation = manager.allocate(run_id="run-" + label, base_commit=body["repository"]["base_commit"],
                                  branch_name="agentos/" + label)
    paths = RunPaths((service.state_root / "runs" / ("run-" + label)).resolve())
    paths.run_dir.mkdir(parents=True)
    paths.outcome.write_text(json.dumps({"status": "succeeded", "provider_exit_code": 0, "provider_group_dead": True}))
    paths.stdout.write_text("The approved candidate is ready for verification.")
    paths.stderr.write_text("")
    try:
        with (Path(allocation.worktree_path) / "app.py").open("a") as stream:
            stream.write("\n# Preserve the approved offline behavior.\n")
        service._register_local_run(mission_id=label, run_id="run-" + label,
            handle=ProcessHandle("run-" + label, 4242, paths),
            run_payload={"engine": "claude", "supervisor_pid": 4242, "run_dir": str(paths.run_dir),
                         "allocation": allocation.to_dict()}, codex_execution={}, cursor=service._cursor(label))
        with patch.object(CandidatePipeline, "_run_impacted_verification",
                          side_effect=RuntimeError("fixture interruption before verification")):
            try:
                service.poll(mission_id=label)
            except RuntimeError as exc:
                assert str(exc) == "fixture interruption before verification"
            else:
                raise AssertionError("Candidate did not reach the explicit interruption boundary")
        row = service._mission_row(label)
        assert row["state"] == "VERIFYING"
        card, created = service.delivery._pipeline_recovery_decision(row, observed_at=0)
        assert created and card.payload["options"] == ["resume", "defer", "abandon"]
        yield card, row
    finally:
        if Path(allocation.worktree_path).exists():
            manager.cleanup(allocation, force=True)


def _observe_case(browser, service, origin, output, viewport, choice, fault, label):
    from playwright.sync_api import expect
    from agentos.brain_gate import redact_diagnostics
    context = browser.new_context(viewport={"width": viewport[1], "height": viewport[2]},
        extra_http_headers={"Tailscale-User-Login": LOGIN}, reduced_motion="reduce")
    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
    page = context.new_page()
    started = time.monotonic()
    errors, posts, responses, network = [], [], [], []
    def request_observed(request):
        path = urlsplit(request.url).path
        if request.method == 'POST' and path.endswith('/answer'):
            posts.append(request.post_data_json)
        if path.startswith('/api/') and len(network) < 40:
            network.append({'event': 'request', 'method': request.method, 'path': path,
                            'at_seconds': round(time.monotonic() - started, 3)})
    def response_observed(response):
        request = response.request
        if request.method == 'POST' and urlsplit(request.url).path.endswith('/answer'):
            # Headers are already observed. Waiting for the body here would
            # block the observer and hide that fact if the body never finishes.
            responses.append({'status': response.status, 'at_seconds': round(time.monotonic() - started, 3)})
    def request_failed(request):
        if len(network) < 40:
            network.append({'event': 'requestfailed', 'method': request.method,
                'path': urlsplit(request.url).path, 'failure': str(request.failure)[:500],
                'at_seconds': round(time.monotonic() - started, 3)})
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on('request', request_observed)
    page.on('response', response_observed)
    page.on('requestfailed', request_failed)
    page.add_init_script("window.__recoveryProofClicks=[];document.addEventListener('click',e=>{"
        "const n=e.target.closest('[data-decision-choice]');if(n&&window.__recoveryProofClicks.length<10)"
        "window.__recoveryProofClicks.push({choice:n.dataset.decisionChoice,disabled:n.disabled,"
        "trusted:e.isTrusted,at_ms:performance.now()});},true);")
    card = fault["card"]
    stage = 'load_build'
    try:
        page.goto(origin + "/work#/builds/" + label, wait_until="domcontentloaded")
        buttons = page.locator("[data-decision-choice]")
        expect(buttons).to_have_count(3, timeout=20000)
        assert set(buttons.evaluate_all("nodes => nodes.map(node => node.dataset.decisionChoice)")) == {"resume", "defer", "abandon"}
        before = output / (label + "-before.png")
        page.screenshot(path=str(before), full_page=True)
        button = page.locator('[data-decision-choice="' + choice + '"]')
        stage = 'answer'
        prior_feedback = [row['text'].strip() for row in feedback(page)]
        with page.expect_response(lambda response: response.request.method == 'POST'
                and response.url.endswith('/answer'), timeout=60000) as replied:
            button.click()
        response = replied.value
        assert response.status == (503 if fault['enabled'] else 200), (response.status, response.text())
        if fault["enabled"]:
            page.wait_for_function("({id, before, selector}) => "
                "(document.querySelector('.build-detail') && !document.querySelector('[data-decision-id=\"'+id+'\"]')) || "
                "[...document.querySelectorAll(selector)].some(node => { const text=node.textContent.trim(); "
                "return text && !before.includes(text) && !/pending|loading|sending|recording/i.test(text); })",
                arg={'id': card.id, 'before': prior_feedback, 'selector': FEEDBACK_NODES}, timeout=20000)
            assert fault["injected"], "The explicit post-commit response fault was not reached"
        else:
            stage = 'reload_build'
            page.wait_for_function("id => document.querySelector('.build-detail') && "
                "!document.querySelector('[data-decision-id=\"' + id + '\"]')", arg=card.id, timeout=60000)
        if choice == 'resume' and not fault['enabled']:
            # The answer returns first; the claimed resume finishes in the background.
            stage = 'resume_settled'
            from agentos.storage.pipeline_choice_service import settle_resumes
            assert settle_resumes(timeout=120), 'The answered resume did not finish'
            fault['answer_events'].append({'stage': 'resume_settled',
                                           'case_elapsed_seconds': round(time.monotonic() - started, 3)})
        stage = 'native_result'
        row = service._mission_row(label)
        answers = service.graph.neighbors(card.id, edge_type="answers", direction="in")
        assert len(answers) == 1 and answers[0][1].payload["choice"] == choice
        assert posts == [{"choice": choice}], posts
        assert not errors, errors
        if choice == "defer":
            from agentos.storage.pipeline_choices import PAUSED
            assert row["state"] == "VERIFYING" and row["blocked_reason"] == PAUSED
        elif choice == "abandon":
            assert row["state"] == "FAILED"
        else:
            assert row["state"] == "WAITING", row
            assert len(service.graph.produced_events(row["run_id"], kind="recovery.pipeline_resumed")) == 1
        after = output / (label + "-after.png")
        page.screenshot(path=str(after), full_page=True)
        screenshots = [before.name, after.name]
        announcements = [row for row in feedback(page) if row['text'].strip()]
        visible_error = any(row['width'] > 1 and row['height'] > 1 and row['clip'] == 'auto'
                            and row['display'] != 'none' and row['visibility'] == 'visible' for row in announcements)
        summary = page.locator('.build-heading').inner_text()
        findings = []
        if fault['enabled']:
            viewport_image = output / (label + '-viewport.png')
            page.screenshot(path=str(viewport_image), full_page=False)
            screenshots.append(viewport_image.name)
            retained_card = page.locator('[data-decision-id="' + card.id + '"]')
            if retained_card.count() and not visible_error:
                findings.append({'code': 'response_error_screen_reader_only', 'followup': 'C02',
                                 'detail': 'The native response error is announced but not visually displayed.'})
            if any('could not be recorded' in row['text'] for row in announcements):
                findings.append({'code': 'committed_choice_described_as_unrecorded', 'followup': 'C02',
                                 'detail': 'The native Answer committed, but the error wording says it was not recorded.'})
            if retained_card.locator('button:not([disabled])').count():
                findings.append({'code': 'answered_choice_still_actionable', 'followup': 'C02',
                                 'detail': 'An answered Decision still offers mutation controls after response loss.'})
        if choice == 'defer' and ('moving this Build forward' in summary or summary.startswith('Building\n')):
            findings.append({'code': 'paused_build_shows_moving', 'followup': 'C02', 'detail': summary})
        return {"case": label, "scenario": 'failed-response' if fault['enabled'] else choice,
                "viewport": viewport[0], "choice": choice, "passed": True,
                "native_state": row["state"], "answer_count": len(answers), "posts": posts,
                'diagnostics': browser_diagnostics(page, posts, network, fault, started),
                "response_fault_after_commit": fault["injected"], "screenshots": screenshots,
                'error_feedback': announcements if fault['enabled'] else None,
                'visible_error': visible_error if fault['enabled'] else None,
                'visible_summary': summary, 'product_findings': findings}
    except Exception as exc:
        row = service._mission_row(label)
        observation = redact_diagnostics({'case': label, 'viewport': viewport[0], 'stage': stage,
            'passed': False, 'error': str(exc), 'exception': type(exc).__name__, 'responses': responses,
            'native_state': row['state'], 'blocked_reason': row.get('blocked_reason'), 'page_errors': errors})
        observation['diagnostics'] = browser_diagnostics(page, posts, network, fault, started)
        from tests.support import live_thread_stacks
        observation['fixture_threads'] = redact_diagnostics(live_thread_stacks(limit_frames=8))[:16000]
        observation['error'] = observation['error'][:2000]
        page.screenshot(path=str(output / (label + "-failure.png")), full_page=True)
        raise BrowserCaseFailed(observation) from exc
    finally:
        context.close()


def prove(binaries, *, output=None, candidate_root=None):
    started = time.monotonic()
    selected = Path(candidate_root or ROOT).resolve()
    sys.path.insert(0, str(selected))
    import agentos
    if Path(agentos.__file__).resolve().parents[1] != selected:
        raise RuntimeError("Proof imports do not match the selected candidate")
    from playwright.sync_api import sync_playwright
    from psycopg.conninfo import make_conninfo
    from agentos.server import make_handler
    from agentos.service import MissionService
    from agentos.storage.database import Database
    from agentos.storage.blobs import BlobStore
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.runtime import http_authority
    from agentos.storage.service_jobs import ServiceJobs
    from agentos.storage.service import PostgresServicePersistence
    from agentos.visual_capture import _chromium_executable
    from tests.factories import ScriptedOracleTransport
    from tests.support_scorer import FakeGradeScorer
    from tools.postgres_approval_checks import exercise_approval
    from tools.postgres_http_context_proof import inert_brain
    from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services
    from tools.postgres_startup_checks import IDENTITY
    from agentos.storage import startup_reconcile
    output = Path(output or os.environ["AGENTOS_GATE_ARTIFACT_DIR"]).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError('Browser proof output must be a fresh directory')
    (output / 'harness.py').write_bytes(Path(__file__).read_bytes())
    head, tree = git(selected, "rev-parse", "HEAD"), git(selected, "rev-parse", "HEAD^{tree}")
    status = git(selected, "status", "--porcelain", "--untracked-files=all")
    executable = Path(os.environ[BROWSER_ENV]) if os.environ.get(BROWSER_ENV) else _chromium_executable()[0]
    report = {"schema": "agentos.pipeline-recovery-browser-proof.v1", "candidate": head, "tree": tree,
              "candidate_clean": not status, "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "production_connected": False, "providers_invoked": False, "user_browser_profile_used": False,
              "browser_executable": str(executable), 'browser_sha256': digest(executable),
              "observations": [], "passed": False}
    try:
        with TemporaryDirectory(prefix="aos-pipeline-browser-") as temporary, native_fixture(binaries) as (dsn, admin), ExitStack() as cleanup:
            root = Path(temporary)
            scope, reader, project, _ = scoped_identity(admin, "Recovery browser proof")
            host = IdentityAdmin(admin).host(scope.workspace, "Disposable browser host")
            database = Database(make_conninfo(dsn, user="aos_runtime"))
            cleanup.callback(database.close)
            service, reading = cleanup.enter_context(mission_services(database, scope, reader, project, host, root))
            payload = exercise_approval(service, reading, root, admin=admin)
            persistence = PostgresServicePersistence(service.graph, host=host,
                notification_channels=[], blobs=BlobStore(root / 'bodies'))
            reviewer = ScriptedOracleTransport([{
                "criterion_analysis": "The candidate preserves the tested offline behavior.",
                "findings": [], "notes": "Only a comment changed.",
                "reviewed_criteria": [{"criterion": criterion, "citation": "verification command exited 0"}
                    for criterion in payload["success_criteria"]]} for _ in range(8)])
            service = MissionService(service.graph, state_root=root / 'browser-state',
                engines={}, oracle_transports={'stub': reviewer}, persistence=persistence)
            cleanup.callback(service.notifier.close)
            cleanup.callback(persistence.artifact_recorder.close)
            service.graph.runtime_config = {"browser_login": LOGIN}
            service.review_scorer = FakeGradeScorer()
            cleanup.enter_context(patch('agentos.service.build_review_scorer', return_value=service.review_scorer))
            service.startup_canaries_ready = True
            jobs = ServiceJobs(service)
            cleanup.callback(jobs.close)
            handler = make_handler(service, jobs, ts_identity=LOGIN,
                brain_runtime=inert_brain(service, jobs, Path(payload["repository"]["root"])),
                **http_authority(service.graph))
            cleanup.callback(handler.close_contexts)
            fault = {"enabled": False, "injected": False, "card": None}
            original_response = BaseHTTPRequestHandler.send_response
            def send_response(request, code, message=None):
                if (fault["enabled"] and not fault["injected"] and request.command == "POST"
                        and request.path == "/api/v1/decisions/" + fault["card"].id + "/answer" and code == 200):
                    fault["injected"] = True
                    code = 503  # Only response delivery fails; the native Answer already committed.
                return original_response(request, code, message)
            cleanup.enter_context(patch.object(BaseHTTPRequestHandler, 'send_response', send_response))
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def close_server():
                server.shutdown(); server.server_close(); thread.join(timeout=5)
            cleanup.callback(close_server)
            origin = f"http://127.0.0.1:{server.server_port}"
            cleanup.enter_context(patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY))
            original_answer = MissionService.answer_decision
            def observed_answer(bound, **request):
                selected = fault['card'] is not None and request.get('decision_id') == fault['card'].id
                before = time.monotonic()
                events = fault.setdefault('answer_events', [])
                if selected:
                    events.append({'stage': 'entered', 'choice': request.get('choice')})
                try:
                    result = original_answer(bound, **request)
                    if selected:
                        events.append({'stage': 'returned', 'elapsed_seconds': round(time.monotonic() - before, 3)})
                    return result
                except Exception as exc:
                    if selected:
                        events.append({'stage': 'failed', 'exception': type(exc).__name__,
                                       'elapsed_seconds': round(time.monotonic() - before, 3)})
                    print(json.dumps({'native_answer_error': type(exc).__name__, 'reason': str(exc)[:500]}), flush=True)
                    raise
            cleanup.enter_context(patch.object(MissionService, 'answer_decision', observed_answer))
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=str(executable), headless=True)
                report["browser_version"] = browser.version
                try:
                    for viewport in VIEWPORTS:
                        for scenario in ("resume", "defer", "abandon", "failed-response"):
                            label = "browser-" + viewport[0] + "-" + scenario
                            with interrupted_candidate(service, root, payload, label) as (card, _row):
                                fault.update(enabled=scenario == "failed-response", injected=False, card=card, answer_events=[])
                                report["observations"].append(_observe_case(browser, service, origin, output,
                                    viewport, "defer" if fault["enabled"] else scenario, fault, label))
                finally:
                    browser.close()
        assert git(selected, "rev-parse", "HEAD") == head
        assert git(selected, "status", "--porcelain", "--untracked-files=all") == status
        assert time.monotonic() - started <= 300, 'Browser proof exceeded the existing host budget'
        report["passed"] = True
    except Exception as exc:
        from agentos.brain_gate import redact_diagnostics
        report['failure'] = (exc.observation if isinstance(exc, BrowserCaseFailed) else
            {'stage': 'fixture_or_runtime', 'exception': type(exc).__name__,
             'error': redact_diagnostics(str(exc))[:2000]})
        raise
    finally:
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        report['claim'] = 'Candidate native actions and rendered observations; not deployed or complete C02 acceptance.'
        report['product_findings'] = [finding for row in report['observations'] for finding in row.get('product_findings', [])]
        report["artifacts"] = [{"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                "bytes": path.stat().st_size} for path in sorted(output.glob("*.png"))]
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", required=True, type=Path)
    parser.add_argument("--candidate-root", type=Path, default=ROOT)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(prove(args.postgres_bin, output=args.output, candidate_root=args.candidate_root), indent=2))
