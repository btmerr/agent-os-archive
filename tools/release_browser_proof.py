"""Qualified browser hosts and retained evidence for registered browser proofs."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

CHECK = "tools/postgres_pipeline_recovery_browser_proof.py"
SESSIONS_CHECK = "tools/postgres_browser_sessions_proof.py"
CHECKS = frozenset({CHECK, SESSIONS_CHECK})
BROWSER_ENV = "AGENTOS_GATE_BROWSER_EXECUTABLE"
ARTIFACT_ENV = "AGENTOS_GATE_ARTIFACT_DIR"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_REPORT_BYTES = 64 * 1024
SESSION_CASES = frozenset({
    'tests.test_brain_browser_native.BrainBrowserNativeTest.' + name for name in (
        'test_real_work_page_opens_with_verified_image_and_real_control_metadata',
        'test_native_job_preserves_actual_local_gesture_and_duplicate_admission',
        'test_stale_and_foreign_observations_pause_and_restart_cannot_replay_a_gesture',
        'test_revoked_grant_changed_build_and_private_image_are_refused',
        'test_lost_native_job_lease_refuses_before_browser_request',
        'test_unknown_gesture_blocks_same_intent_across_sessions_and_generic_retries',
        'test_resident_image_guided_model_uses_actual_work_handler_once_on_phone',
        'test_resident_image_guided_model_uses_actual_work_handler_once_on_desktop')
}) | frozenset({
    'tests.test_browser_sessions_native.BrowserSessionNativeTest.' + name for name in (
        'test_desktop_and_phone_input_navigation_back_forward_reentry',
        'test_stale_material_and_duplicate_actions_refuse_without_effect',
        'test_clock_and_pending_long_poll_do_not_block_normal_controls',
        'test_observation_pages_retain_exact_binding_and_control_identity',
        'test_foreign_popup_download_websocket_and_unarmed_beacon_are_blocked',
        'test_authority_and_serving_commit_changes_do_not_produce_fresh_evidence',
        'test_unknown_post_result_is_not_replayed')
})
SESSION_IMAGES = frozenset({'brain-phone-open.png', '1200-saved.png', '1200-reentry.png',
                            '390-saved.png', '390-reentry.png',
                            'brain-390-creation-before.png', 'brain-390-creation-after.png',
                            'brain-1200-creation-before.png', 'brain-1200-creation-after.png'})


def qualified_selection(checks):
    """Route only coverage the registered command actually executes."""
    cases = {name.removeprefix('tests.') for name in SESSION_CASES}
    supported = cases | {name.split('.')[0] for name in cases} | {
        'test_browser_sessions_native.BrowserSessionNativeTest'}
    # BrainBrowserNativeTest also inherits broker tests that its module's
    # load_tests excludes. The whole class is not equivalent to this proof.
    routes = [{'requested': name, 'qualified_check': SESSIONS_CHECK} for name in dict.fromkeys(checks)
              if name.removeprefix('tests.') in supported]
    routed = {row['requested']: row['qualified_check'] for row in routes}
    return list(dict.fromkeys(routed.get(name, name) for name in checks)), routes


class BrowserProofUnavailable(RuntimeError):
    pass


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def prepare(checks, candidate_root, artifact_root):
    """Resolve a qualified host capability before the worker's HOME is scrubbed."""
    selected = CHECKS.intersection(checks)
    if not selected:
        return None
    if len(selected) != 1:
        raise BrowserProofUnavailable('browser_proofs_require_separate_workers')
    check = next(iter(selected))
    if sys.platform != 'darwin':
        raise BrowserProofUnavailable('qualified_native_browser_host_required')
    from agentos.visual_capture import _chromium_executable, VisualCaptureError
    try:
        executable, _bundle = _chromium_executable()
    except VisualCaptureError as exc:
        raise BrowserProofUnavailable(exc.code) from None
    root = Path(candidate_root)
    def git(name):
        return subprocess.check_output(['git', '--no-optional-locks', 'rev-parse', name], cwd=root, text=True).strip()
    candidate = git('HEAD')
    if artifact_root is None:
        from agentos.paths import ensure_state_root
        artifact_root = ensure_state_root() / 'verification-evidence' / 'landing' / candidate
    label = 'pipeline-recovery-browser' if check == CHECK else 'browser-sessions'
    directory = Path(artifact_root) / label / uuid4().hex
    directory.mkdir(parents=True, mode=0o700)
    return {'check': check, 'directory': str(directory), 'candidate': candidate, 'tree': git('HEAD^{tree}'),
            'harness_sha256': digest(root / check), 'browser_executable': str(executable),
            'browser_sha256': digest(executable)}


def environment(binding):
    return {BROWSER_ENV: binding['browser_executable'], ARTIFACT_ENV: binding['directory']} if binding else {}


def options(checks, artifact_root):
    return {'artifact_root': artifact_root} if CHECKS.intersection(checks) else {}


def collect(binding, *, exit_code):
    """Validate immutable local evidence; absent or malformed success fails closed."""
    directory = Path(binding['directory'])
    report = directory / 'report.json'
    check = binding.get('check', CHECK)
    schema = ('agentos.pipeline-recovery-browser-proof.v1' if check == CHECK
              else 'agentos.browser-sessions-proof.v1')
    result = {'check': check, 'directory': str(directory), 'complete': False}
    try:
        if directory.is_symlink() or report.is_symlink() or not report.is_file() or report.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError('browser_report_unavailable')
        payload = json.loads(report.read_bytes())
        if (check not in CHECKS or payload.get('schema') != schema
                or any(payload.get(key) != binding[key] for key in
                       ('candidate', 'tree', 'harness_sha256', 'browser_executable', 'browser_sha256'))):
            raise ValueError('browser_report_binding_mismatch')
        harness = directory / 'harness.py'
        if harness.is_symlink() or not harness.is_file() or digest(harness) != binding['harness_sha256']:
            raise ValueError('browser_harness_digest_mismatch')
        artifacts = payload.get('artifacts')
        if not isinstance(artifacts, list) or len(artifacts) > 24:
            raise ValueError('browser_artifact_list_invalid')
        seen = set()
        for row in artifacts:
            name = row.get('name', '')
            if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9-]+\.png', name) or name in seen:
                raise ValueError('browser_artifact_name_invalid')
            seen.add(name)
            path = directory / name
            if (path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES
                    or path.stat().st_size != row.get('bytes') or digest(path) != row.get('sha256')):
                raise ValueError('browser_artifact_digest_mismatch')
            with path.open('rb') as image:
                if image.read(8) != b'\x89PNG\r\n\x1a\n':
                    raise ValueError('browser_artifact_not_png')
        complete = (exit_code == 0 and payload.get('passed') is True and payload.get('candidate_clean') is True
                    and type(payload.get('elapsed_seconds')) in (int, float) and 0 <= payload['elapsed_seconds'] <= 300
                    and isinstance(payload.get('browser_version'), str) and bool(payload['browser_version'])
                    and (_complete_recovery(payload, seen) if check == CHECK else _complete_sessions(payload, seen)))
        result.update(report=str(report), report_sha256=digest(report), artifacts=artifacts,
                      candidate=binding['candidate'], complete=complete,
                      product_findings=payload.get('product_findings', []))
        if exit_code == 0 and not complete:
            raise ValueError('browser_proof_incomplete')
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        result['error'] = str(exc) if type(exc) is ValueError else 'browser_proof_unreadable'
    return result


def _complete_recovery(payload, images):
    observations = payload.get('observations') or []
    required = {(viewport, choice) for viewport in ('desktop', 'phone')
                for choice in ('resume', 'defer', 'abandon', 'failed-response')}
    covered = {(row.get('viewport'), row.get('scenario')) for row in observations if row.get('passed') is True}
    expected = {f'browser-{viewport}-{scenario}-{stage}.png'
                for viewport, scenario in required for stage in ('before', 'after')}
    expected.update(f'browser-{viewport}-failed-response-viewport.png' for viewport in ('desktop', 'phone'))
    return (len(observations) == 8 and covered == required and images == expected
            and all(row.get('screenshots') == [f"browser-{row['viewport']}-{row['scenario']}-{stage}.png"
                for stage in (('before', 'after', 'viewport') if row['scenario'] == 'failed-response'
                              else ('before', 'after'))] for row in observations))


def _complete_sessions(payload, images):
    cases = payload.get('test_ids')
    return (isinstance(cases, list) and all(isinstance(value, str) for value in cases)
            and len(cases) == len(set(cases)) and SESSION_CASES == set(cases)
            and type(payload.get('cases')) is int and payload['cases'] == len(cases)
            and all(type(payload.get(key)) is int and payload[key] == 0
                    for key in ('failures', 'errors', 'skipped'))
            and all(payload.get(key) is False for key in
                    ('production_connected', 'providers_invoked', 'user_browser_profile_used'))
            and images == SESSION_IMAGES)
