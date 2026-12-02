"""Verification preflight: the mechanical gate on verification_commands.

Unit coverage of every finding class (including sh -c unwrapping and builtin
skipping), plus service-level proof that a blocking finding refuses approval,
that the explicit override approves and is recorded, and that a clean mission
approves exactly as it did before.

ApprovalGateTest isolates the process-default policy store. Planner attaches
Decision verification_preflight findings only when workflow.mode is not fast;
the live owner store is fast, so an editing checkout that inherits it would
empty the findings this fixture expects. Contained gate shards already hide
that store. A bare clone or editing checkout running the full user environment
does not. FastLaneApprovalTest is the dedicated fast-mode coverage.

Bare-clone invocation with the full user environment (no sandbox, no
AGENTOS_STATE_ROOT scrub):

    PYTHONPATH=tests python3 -m unittest \\
        tests.test_verification_preflight.ApprovalGateTest \\
        tests.test_verification_preflight.FastLaneApprovalTest
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import policy as policy_mod
from agentos import spec_gate, static_facts
from agentos.brain import BRAIN_EPOCH, OperatorBrain
from agentos.intent_trace import resolve_origin_idea
from agentos.mission import (
    default_authority_envelope, mission_digest,
    structure_growth_budget_problems,
)
from agentos.oracle.planner import TURN_SCHEMA, _structure_growth_decision_preflight
from agentos.runner.deliver import (
    _apply_structure_growth_budget, measure_structure_growth_budget,
)
from agentos.service import MissionService, ServiceError
from agentos.verification_preflight import (
    DRIFT_GATES, GATE_LANE_CHARACTERIZATION_MODULE, GENERATED_COPIES,
    GATE_LANE_CHARACTERIZATION_SURFACES, PROOF_MANIFEST,
    _supervisor_spawning_modules, preflight_verification,
    DRIFT_GATES, PROOF_MANIFEST, _supervisor_spawning_modules,
    SUPERVISOR_MODULE, _classify_source_uncached,
    _source_is_hazardous, blocking_findings, hazardous_test_modules, preflight_verification,
)
from agentos.verification_preflight import check_candidate_doc_claims

from tests.test_service_loop import (
    GOOD_SCRIPT, StubEngine, StubOracle, _git, ledgered, proposal,
    review_prompts,
)
from tests.factories import NativeGraphCase
from tests.support import wait_until

try:
    from support import (
        write_gate_registry_fixture, write_proof_manifest_fixture,
        write_slopcheck_baselines_fixture,
    )
except ImportError:
    from tests.support import (
        write_gate_registry_fixture, write_proof_manifest_fixture,
        write_slopcheck_baselines_fixture,
    )

MISSING = "definitely-not-a-real-binary-xyz"


def bound_service(case, **overrides):
    """A service on the case's native graph whose host may open case.repo."""
    service = case.make_service(**overrides)
    case.identities.bind_checkout(
        case.scope.workspace, service.registry.host,
        case.repo.as_posix(), case.project)
    return service


def codes(findings, severity=None):
    return [f["code"] for f in findings
            if severity is None or f["severity"] == severity]


class PromptPinScopeTest(unittest.TestCase):
    def test_candidate_pin_proof_runs_without_granting_fixture_writes(self):
        from agentos.manifest import generate_manifest
        from agentos.test_impact import plan_test_impact
        for before, candidate, stale in (
                ("unrelated = 1\n", "unrelated = 2\n", False),
                ("TEXT = 'one'\n", "TEXT = 'two'\n", True),
                ("1, TEXT)", "2, 'two')", True)):
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "agentos").mkdir()
                # A regular package, so the child imports this fixture rather
                # than an installed agentos that would shadow a namespace one.
                (root / "agentos/__init__.py").write_text("")
                (root / "tests").mkdir()
                (root / "tools").mkdir()
                (root / "tools/test_gate.py").write_text("# gate fixture\n")
                source = root / "agentos/prompts.py"
                source.write_text(
                    "def register_prompt(name, version, text): return text\n"
                    "TEXT = 'one'\n"
                    "TEMPLATE = register_prompt('x', 1, TEXT)\n"
                    "unrelated = 1\n")
                (root / "tests/test_prompt_registry.py").write_text(
                    "import unittest\nfrom agentos.prompts import TEMPLATE\n"
                    "class Pin(unittest.TestCase):\n"
                    "    def test_pin(self): self.assertEqual(TEMPLATE, 'one')\n")
                (root / "tests/gate_manifest.json").write_text(json.dumps({
                    "canonical_lanes": [["test_prompt_registry"]],
                    "hermetic_modules": ["test_prompt_registry"],
                }))
                _git(root, "init", "-q", "-b", "main")
                _git(root, "add", "-A")
                _git(root, "-c", "user.name=t", "-c", "user.email=t@t",
                     "commit", "-qm", "base")
                base = _git(root, "rev-parse", "HEAD").strip()
                source.write_text(source.read_text().replace(before, candidate))
                _git(root, "add", "-A")
                _git(root, "-c", "user.name=t", "-c", "user.email=t@t",
                     "commit", "-qm", "candidate")
                head = _git(root, "rev-parse", "HEAD").strip()
                plan = plan_test_impact(root, base, head,
                    generate_manifest(root, base, head).entries, [])
                self.assertIn("test_prompt_registry", [item.module for item in plan.additions])
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                    cwd=root, env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(root)},
                    text=True, capture_output=True)
                self.assertEqual(result.returncode, int(stale), result.stderr)
                if stale:
                    self.assertIn("AssertionError", result.stderr)


class CandidateClaimTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "agentos").mkdir()
        (self.repo / "agentos" / "feature.py").write_text(
            "class DeliveredFeature:\n    pass\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "note.md").write_text("# Note\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD").strip()
        # The live owner store is workflow.mode=fast, which skips
        # verification including the claims check this service test
        # proves. Pin a hermetic state root so the guarded default runs.
        policy_root = self.root / "policy"
        policy_root.mkdir()
        env = mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(policy_root)})
        env.start()
        self.addCleanup(env.stop)
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)

    def check(self, text, path="docs/note.md"):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "candidate")
        return check_candidate_doc_claims(
            self.repo.as_posix(), self.base,
            _git(self.repo, "rev-parse", "HEAD").strip())

    def test_ungrounded_claim_names_phrase_path_and_line(self):
        finding = self.check("# Note\n\nThe cockpit is shipped.\n")[0]
        self.assertEqual(finding["phrase"], "shipped")
        self.assertEqual(finding["path"], "docs/note.md")
        self.assertEqual(finding["line"], 3)

    def test_path_line_and_explicit_symbol_citations_pass(self):
        self.assertEqual(self.check(
            "The feature is implemented (agentos/feature.py:1).\n"), [])
        self.assertEqual(self.check(
            "The feature is delivered; symbol: `DeliveredFeature`.\n"), [])

    def test_stale_malformed_and_missing_symbol_citations_block(self):
        for text in (
            "It renders (agentos/missing.py:1).\n",
            "It renders (agentos/feature.py:99).\n",
            "It renders (agentos/feature.py).\n",
            "It renders; symbol: `MissingFeature`.\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(codes(self.check(text)),
                                 ["ungrounded_delivered_claim"])

    def test_intent_and_code_examples_pass_but_mixed_achievement_blocks(self):
        self.assertEqual(self.check(
            "The proposed UI will render a card.\n\n"
            "`the feature is shipped`\n\n```\nproof complete\n```\n"), [])
        self.assertEqual(codes(self.check(
            "Originally planned, the UI is now shipped.\n")),
            ["ungrounded_delivered_claim"])

    def test_unchanged_historical_claim_is_not_relinted(self):
        (self.repo / "docs" / "note.md").write_text("It is shipped.\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "history")
        base = _git(self.repo, "rev-parse", "HEAD").strip()
        (self.repo / "docs" / "note.md").write_text(
            "It is shipped.\n\nUnrelated prose.\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "edit")
        self.assertEqual(check_candidate_doc_claims(
            self.repo.as_posix(), base,
            _git(self.repo, "rev-parse", "HEAD").strip()), [])

    def test_notes_docs_are_exempt_from_delivered_claim_block(self):
        self.assertEqual(self.check(
            "# Notes\n\nThe cockpit is shipped.\n",
            path="corpus/notes/anything.md"), [])

    def test_non_notes_docs_still_block_delivered_claim(self):
        self.assertEqual(codes(self.check(
            "# Ops\n\nThe cockpit is shipped.\n",
            path="docs/OPERATIONS.md")), ["ungrounded_delivered_claim"])

    def test_candidate_inspection_error_fails_closed(self):
        findings = check_candidate_doc_claims(
            self.repo.as_posix(), self.base, "not-a-commit")
        self.assertEqual(codes(findings), ["doc_claim_inspection_failed"])

    def test_service_records_a_claim_word_and_goes_on_to_its_checks(self):
        graph = self.graph
        reviewer = StubOracle("reviewer", [{
            "approve": True, "blockers": [], "notes": "should not run"}])
        spec = proposal(
            writable=("docs/note.md",), fix_budget=0,
            verify=[["sh", "-c", "touch verification-ran"]])
        service = bound_service(
            self,
            oracle_transports={"stub": StubOracle("stub", [spec]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(ledgered(
                "printf 'The cockpit is shipped.\\n' > docs/note.md && "
                "git add -A && git -c user.name=t -c user.email=t@t "
                "commit -qm claim"))})
        view = service.new_idea(
            idea_text="claim", repo_root=self.repo.as_posix(), engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=view["mission_id"])
        last = {}
        terminal = {
            "FAILED", "WAITING", "DRAFT_READY", "RECOVERY_REQUIRED",
            "CANCELLED",
        }

        def reached():
            last["view"] = service.poll(mission_id=view["mission_id"])
            return last["view"] if last["view"]["state"] in terminal else None

        final = wait_until(
            reached,
            describe=lambda: (
                "never reached a terminal state; last: "
                f"{last.get('view', {}).get('state')} "
                f"({last.get('view', {}).get('blocked_reason')})"),
            evidence=lambda: last.get("view"))
        # A claim word with no citation is a note. It no longer ends the
        # Build before its checks (2026-11-12).
        self.assertNotIn("documentation claim verification failed",
                         str(final.get("blocked_reason")))
        run = graph.require(final["run_id"])
        events = [node.payload for _, node in graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Event"]
        kinds = [event.get("kind") for event in events]
        self.assertNotIn("verification.claims_failed", kinds)
        note = next(event for event in events
                    if event.get("kind") == "verification.claims_flagged")
        self.assertEqual(note["findings"][0]["phrase"], "shipped")
        self.assertEqual(note["findings"][0]["severity"], "warning")
        self.assertGreater(kinds.index("verification.claims_flagged"), kinds.index("manifest.observed"))
        self.assertTrue(any(str(kind).startswith("verification.") and kind != "verification.claims_flagged"
                            for kind in kinds), kinds)


class PreflightUnitTest(unittest.TestCase):
    def test_gate_drivers_are_rejected_without_executing_them(self):
        commands = [
            ["python3", "tools/release_gate.py", "--focused"],
            ["/usr/bin/python3", "-B", "./tools/release_gate.py", "--prelanding"],
            ["python3", "-m", "tools.release_gate"],
            ["tools/test_gate.py"],
            ["python3", "tools/operator.py", "prove", ".", "tests.test_feature"],
            ["env", "PYTHONPATH=.", "python3", "tools/release_gate.py"],
            ["sh", "-ec", "git diff --check && python3 -B tools/release_gate.py"],
            ["sh", "-c", "env -u HOME python3 -m tools.test_gate"],
        ]
        with mock.patch('agentos.verification_preflight.subprocess.run') as execute:
            for command in commands:
                with self.subTest(command=command):
                    findings = preflight_verification([command])
                    self.assertEqual(codes(findings), ["candidate_gate_driver"])
                    self.assertEqual(findings[0]["severity"], "blocking")
                    self.assertIn("canonical landing", findings[0]["message"])
            execute.assert_not_called()

    def test_gate_driver_mentions_do_not_replace_real_proof(self):
        with mock.patch('agentos.verification_preflight.resolve_binary', return_value='/bin/tool'):
            for command in (["git", "diff", "--", "tools/release_gate.py"],
                            ["grep", "release_gate.py", "docs/OPERATIONS.md"],
                            ["python3", "-m", "unittest", "tests.test_release_gate"],
                            ["python3", "tools/postgres_pipeline_restart_proof.py"]):
                self.assertEqual(preflight_verification([command]), [])

    def test_foreign_repository_may_use_the_same_hermetic_script_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'agent-os-v1'
            (root / 'tools').mkdir(parents=True)
            _git(root, 'init', '-q')
            _git(root, 'remote', 'add', 'origin', 'https://github.com/acme/agent-os-v1.git')
            for name in ('release_gate', 'test_gate', 'operator'):
                script = root / 'tools' / (name + '.py')
                script.write_text('assert 2 + 2 == 4\n')
                for target in ('tools/' + script.name, str(script)):
                    with self.subTest(target=target):
                        self.assertEqual(preflight_verification(
                            [['python3', target]], repo_root=str(root)), [])
            actual_driver = Path(__file__).resolve().parents[1] / 'tools/release_gate.py'
            self.assertEqual(codes(preflight_verification(
                [['python3', str(actual_driver)]], repo_root=str(root))), ['candidate_gate_driver'])

    def test_installed_source_without_git_still_identifies_agent_os_drivers(self):
        from agentos import verification_preflight
        with tempfile.TemporaryDirectory() as temporary:
            installed = Path(temporary) / 'installed'
            checkout = Path(temporary) / 'candidate'
            (installed / 'agentos').mkdir(parents=True)
            (checkout / 'tools').mkdir(parents=True)
            module = installed / 'agentos/verification_preflight.py'
            module.touch()
            _git(checkout, 'init', '-q')
            _git(checkout, 'remote', 'add', 'origin', 'git@github.com:btmerr/agent-os-v1.git')
            with mock.patch.object(verification_preflight, '__file__', str(module)):
                for root in (installed, checkout):
                    self.assertEqual(codes(preflight_verification(
                        [['python3', 'tools/release_gate.py']], repo_root=str(root))), ['candidate_gate_driver'])
                self.assertFalse((installed / '.git').exists())

    def impact_payload(self, **dossier_kwargs):
        from tests.test_review_lenses import _impact_dossier
        return {
            "repository": {"slug": "acme/project", "base_commit": "a" * 40},
            "impact_dossier": _impact_dossier(**dossier_kwargs),
        }

    def test_current_supported_impact_adds_no_preapproval_finding(self):
        self.assertEqual(preflight_verification(
            [], payload=self.impact_payload()), [])

    def test_unknown_unsupported_and_truncated_impact_stay_separate(self):
        unknown = preflight_verification([], payload=self.impact_payload(
            unsupported=[{"kind": "unresolved_dynamic_reference",
                          "evidence": "src/a.py:4"}]))
        truncated = preflight_verification(
            [], payload=self.impact_payload(truncated=True))

        self.assertEqual(codes(unknown), ["impact_dossier_unsupported"])
        self.assertEqual(unknown[0]["severity"], "warning")
        self.assertEqual(codes(truncated), ["impact_dossier_truncated"])
        self.assertEqual(truncated[0]["severity"], "warning")

    def test_obsolete_base_or_source_digest_is_rejected_as_stale(self):
        stale_base = self.impact_payload(base="b" * 40)
        stale_source = self.impact_payload()
        stale_source["impact_source_digest"] = "sha256:new-source"

        for payload in (stale_base, stale_source):
            with self.subTest(payload=payload):
                findings = preflight_verification([], payload=payload)
                self.assertEqual(codes(findings), ["impact_dossier_stale"])
                self.assertEqual(findings[0]["severity"], "blocking")

    def test_current_source_digest_is_accepted(self):
        payload = self.impact_payload()
        payload["impact_source_digest"] = "sha256:tree"

        self.assertEqual(preflight_verification([], payload=payload), [])

    def test_missing_binary_is_blocking_and_names_it(self):
        findings = preflight_verification([[MISSING, "--version"]])
        self.assertEqual(codes(findings), ["binary_not_found"])
        finding = findings[0]
        self.assertEqual(finding["severity"], "blocking")
        self.assertEqual(finding["command_index"], 0)
        self.assertEqual(finding["binary"], MISSING)
        self.assertIn(MISSING, finding["message"])

    def test_present_binaries_are_clean(self):
        findings = preflight_verification([
            ["python3", "-m", "unittest", "discover", "-s", "tests"],
            ["git", "status", "--porcelain"],
            ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
        ])
        self.assertEqual(findings, [])

    def test_direct_browser_families_are_blocking(self):
        for executable in ("google-chrome", "chromium", "Safari",
                           "playwright", "puppeteer", "chromedriver",
                           "safaridriver",
                           "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"):
            with self.subTest(executable=executable):
                findings = preflight_verification([[executable, "--version"]])
                self.assertEqual(codes(findings), ["browser_environment"])
                self.assertEqual(findings[0]["severity"], "blocking")
                self.assertIn("external harness", findings[0]["message"])

    def test_browser_launchers_inside_shell_scripts_are_blocking(self):
        commands = [
            ["sh", "-c", "git status && chromium --headless index.html"],
            ["bash", "-ec", "open -a Safari http://localhost:4747"],
            ["zsh", "-c", "npx --yes playwright test proof.spec.js"],
        ]
        for command in commands:
            with self.subTest(command=command):
                found = codes(preflight_verification([command]))
                if shutil.which(command[0]) is None:
                    # a host without this shell honestly reports
                    # binary_not_found too; the scan finding must remain
                    found = [c for c in found if c != "binary_not_found"]
                self.assertEqual(found, ["browser_environment"])

    def test_python_and_javascript_runner_forms_are_blocking(self):
        commands = [
            ["python3", "-m", "playwright", "install"],
            ["python3.13", "-m", "playwright", "test"],
            ["npx", "playwright", "test"],
            ["npm", "exec", "puppeteer", "browsers", "install", "chrome"],
            ["npm", "run", "playwright"],
            ["npm", "run", "puppeteer"],
            ["pnpm", "dlx", "playwright-core", "test"],
            ["node", "node_modules/playwright/cli.js", "test"],
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(codes(preflight_verification([command])),
                                 ["browser_environment"])

    def test_non_browser_shell_and_interpreter_commands_remain_clean(self):
        with mock.patch('agentos.verification_preflight.resolve_binary',
                        side_effect=lambda name: '/fixture/bin/' + name):
            findings = preflight_verification([
                ["python3", "-m", "unittest", "discover", "-s", "tests"],
                ["python3", "tools/check.py", "-m", "playwright"],
                ["npm", "run", "test", "--", "--grep", "playwright"],
                ["sh", "-c", "git status && grep -q hello README.md"],
            ])
        self.assertEqual(findings, [])

    def test_python_browser_proof_launcher_is_blocking(self):
        root = Path(__file__).resolve().parents[1]

        findings = preflight_verification(
            [["python3", "tools/verify_work_browser.py"]],
            repo_root=root.as_posix())

        self.assertEqual(codes(findings), ["browser_environment"])
        self.assertIn("imports playwright", findings[0]["binary"])

    def test_command_index_identifies_the_offender(self):
        findings = preflight_verification([
            ["git", "status"], [MISSING, "check"],
        ])
        self.assertEqual([f["command_index"] for f in findings], [1])

    def test_binary_hidden_inside_shell_wrapper_is_caught(self):
        findings = preflight_verification([["sh", "-c", f"{MISSING} pattern file"]])
        self.assertEqual(codes(findings), ["binary_not_found"])
        self.assertEqual(findings[0]["binary"], MISSING)

    def test_shell_wrapper_that_does_not_itself_resolve_is_caught(self):
        # The script is irrelevant if the shell running it is not on PATH.
        findings = preflight_verification([["/definitely-missing/sh", "-c", "git status"]])
        self.assertEqual(codes(findings), ["binary_not_found"])
        self.assertEqual(findings[0]["binary"], "/definitely-missing/sh")

    def test_explicit_path_is_resolved_whole_not_by_basename(self):
        # `git` exists on PATH; /definitely-missing/git does not, and must not
        # borrow the resolution of its basename.
        findings = preflight_verification([["/definitely-missing/git", "status"]])
        self.assertEqual(codes(findings), ["binary_not_found"])
        self.assertEqual(findings[0]["binary"], "/definitely-missing/git")

    def test_every_segment_of_a_script_is_checked(self):
        findings = preflight_verification([
            ["bash", "-c", f"git status && {MISSING} -q x || grep -q y z"],
        ])
        self.assertEqual(codes(findings), ["binary_not_found"])
        self.assertEqual(findings[0]["binary"], MISSING)

    def test_pipeline_segments_are_checked(self):
        findings = preflight_verification([["sh", "-c", f"git log | {MISSING}"]])
        self.assertEqual(codes(findings), ["binary_not_found"])

    def test_builtins_and_keywords_are_never_missing_binaries(self):
        findings = preflight_verification([
            ["sh", "-c", "cd tests && test -d ."],
            ["sh", "-c", "if [ -d tests ]; then exit 0; else exit 1; fi"],
            ["sh", "-c", "set -e; export FOO=1; cd tests; printf ok"],
        ])
        self.assertEqual(codes(findings), [])

    def test_keywords_do_not_hide_the_command_that_follows(self):
        findings = preflight_verification([
            ["sh", "-c", f"for f in x; do {MISSING} $f; done"],
            ["sh", "-c", f"if {MISSING} -q x; then exit 0; fi"],
        ])
        self.assertEqual(codes(findings), ["binary_not_found"] * 2)

    def test_real_loops_over_present_binaries_stay_clean(self):
        findings = preflight_verification([
            ["sh", "-c", "for f in agentos/*.py; do python3 -m py_compile $f; done"],
            ["sh", "-c", 'test -n "$(git status --porcelain)"'],
        ])
        self.assertEqual(findings, [])

    def test_leading_env_assignments_do_not_hide_the_head(self):
        findings = preflight_verification([["sh", "-c", f"FOO=1 {MISSING} run"]])
        self.assertEqual(codes(findings), ["binary_not_found"])
        self.assertEqual(findings[0]["binary"], MISSING)

    def test_negating_an_absent_tool_is_blocking(self):
        findings = preflight_verification([["sh", "-c", f"! {MISSING} -q foo"]])
        self.assertEqual(codes(findings), ["vacuous_negation"])
        self.assertIn(MISSING, findings[0]["message"])

    def test_negation_without_a_space_is_still_seen(self):
        findings = preflight_verification([["sh", "-c", f"!{MISSING} -q foo"]])
        self.assertEqual(codes(findings), ["vacuous_negation"])

    def test_negating_a_present_tool_is_only_a_warning(self):
        findings = preflight_verification([["sh", "-c", "! grep -q TODO x.py"]])
        self.assertEqual(codes(findings), ["negated_check"])
        self.assertEqual(findings[0]["severity"], "warning")

    def test_echo_and_true_are_vacuous(self):
        for argv in ([["echo", "done"]], [["true"]], [[":"]],
                     [["/bin/echo", "done"]]):
            with self.subTest(argv=argv):
                findings = preflight_verification(argv)
                self.assertEqual(codes(findings), ["vacuous_command"])
                self.assertEqual(findings[0]["severity"], "blocking")

    def test_script_reducing_to_echo_is_vacuous(self):
        findings = preflight_verification([["sh", "-c", "echo hi; true"]])
        self.assertIn("vacuous_command", codes(findings, "blocking"))

    def test_structural_keywords_do_not_hide_vacuity(self):
        # `fi` / `done` are syntax, not commands: the effective heads here are
        # `true` and `echo`, so the check still proves nothing.
        for script in ("if true; then echo ok; fi",
                       "for f in x; do echo $f; done"):
            with self.subTest(script=script):
                findings = preflight_verification([["sh", "-c", script]])
                self.assertIn("vacuous_command", codes(findings, "blocking"))

    def test_script_that_only_starts_with_echo_is_not_vacuous(self):
        findings = preflight_verification([["sh", "-c", "echo checking; git status"]])
        self.assertEqual(findings, [])

    def test_empty_command_is_blocking(self):
        self.assertEqual(codes(preflight_verification([[]])), ["empty_command"])

    def test_unparseable_script_warns_rather_than_crashing(self):
        findings = preflight_verification([["sh", "-c", "grep -q 'unbalanced"]])
        self.assertEqual(codes(findings), ["shell_parse_failed"])
        self.assertEqual(findings[0]["severity"], "warning")

    def test_blocking_findings_sort_before_warnings(self):
        findings = preflight_verification([
            ["sh", "-c", "! grep -q TODO x.py"], [MISSING],
        ])
        self.assertEqual([f["severity"] for f in findings],
                         ["blocking", "warning"])

    def test_resolution_uses_the_runners_path_not_the_ambient_one(self):
        """A tool reachable only via the caller's PATH is still 'missing':
        the runner will execute with SAFE_ENV, which never sees it."""
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "agentos-ambient-only-tool"
            tool.write_text("#!/bin/sh\nexit 0\n")
            tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
            original = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:{original}"
            try:
                findings = preflight_verification([[tool.name, "--check"]])
            finally:
                os.environ["PATH"] = original
        self.assertEqual(codes(findings), ["binary_not_found"])


class ApprovalGateTest(NativeGraphCase):
    """The gate where it matters: MissionService.approve().

    Planner._advance records Decision.payload['verification_preflight'] as an
    empty list when fast_path_enabled() is true. Production policy is
    workflow.mode=fast, and the process-default store follows
    AGENTOS_STATE_ROOT. Contained gate shards already point that variable at a
    sandbox; a bare clone or editing checkout running the full user
    environment does not. Pin the store to this test's isolated state root so
    the guarded default attaches the expected findings, then restore the host
    store after each test. FastLaneApprovalTest covers the fast lane.
    """

    def setUp(self):
        # Named, not super(): AutomaticApprovalBaseFreshnessTest and
        # tests.test_workflow_profiles borrow this setUp without subclassing.
        NativeGraphCase.setUp(self)
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("hi\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        self.state_root = self.root / "state"
        self.state_root.mkdir(parents=True, exist_ok=True)
        env = mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.state_root)})
        env.start()
        self.addCleanup(env.stop)
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)

    def _propose(self, verify=None, writable=("src",), proposal_value=None):
        service = bound_service(
            self,
            oracle_transports={
                "stub": StubOracle(
                    "stub", [proposal_value or proposal(
                        verify=verify, writable=writable)])},
            engines={"stub": StubEngine(GOOD_SCRIPT)},
        )
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        return service, view

    def _prepare_automatic_approval(
            self, *, registered=("test_alpha",), hermetic=("test_alpha",),
            home_repository=True):
        manifest = self.repo / "tests" / "gate_manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({
            "canonical_lanes": [list(registered)],
            "hermetic_modules": list(hermetic),
        }))
        for name in registered:  # A registered lane module exists in its repository.
            (manifest.parent / f"{name}.py").write_text("")
        _git(self.repo, "add", "tests")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "gate manifest")
        if home_repository:
            _git(self.repo, "remote", "add", "origin",
                 "https://github.com/btmerr/agent-os-v1.git")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        policy_mod.set_value(
            "autonomy.low_risk_spec_auto_approval", True,
            "test", graph=self.graph)

    @staticmethod
    def _automatic_commands(module="test_alpha"):
        return [
            ["python3", "-m", "unittest", f"tests.{module}", "-v"],
            ["git", "diff", "--check"],
        ]

    def _receipt_for_answer(self, answer):
        receipts = [node for _, node in self.graph.neighbors(
            answer.id, edge_type="receipt_of", direction="in")
                    if node.type == "Receipt"]
        self.assertEqual(len(receipts), 1)
        return receipts[0]

    def _answer_for(self, mission_id):
        """Answers hang off the Decision: walk mission ← decision ← answer."""
        answers = []
        for _, decision in self.graph.neighbors(mission_id, direction="in"):
            if decision.type != "Decision":
                continue
            answers += [node for _, node in
                        self.graph.neighbors(decision.id, direction="in")
                        if node.type == "Answer"]
        self.assertTrue(answers, "no Answer node recorded")
        return answers[-1]

    def test_clean_mission_approves_as_before(self):
        service, view = self._propose()
        approved = service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        self.assertEqual(approved["state"], "APPROVED")
        answer = self._answer_for(view["mission_id"])
        self.assertFalse(answer.payload["preflight_override"])
        self.assertEqual(answer.payload["preflight_findings"], [])
        self.assertEqual(answer.payload["workflow_mode"], "guarded")

    def test_budget_deltas_are_disclosed_once_and_replace_covered_toll(self):
        write_slopcheck_baselines_fixture(self.repo, "present")
        proposed = proposal(writable=("agentos/service.py",))
        proposed["mission"]["structure_growth_budget"] = {
            "files": [{"path": "agentos/service.py", "loc": 12,
                       "high_cc_mass": 24.5}],
            "near_clone_lines": 8,
        }
        _service, view = self._propose(proposal_value=proposed)
        decision = self.graph.require(view["decision_id"])
        findings = decision.payload["verification_preflight"]
        self.assertNotIn("unpaid_slopcheck_toll", codes(findings))
        self.assertEqual(
            [item["name"] for item in findings],
            ["structure_growth_budget.agentos/service.py.loc",
             "structure_growth_budget.agentos/service.py.high_cc_mass",
             "structure_growth_budget.repo.near_clone_lines"],
        )
        self.assertTrue(all(item["severity"] == "advisory"
                            for item in findings))

    def test_null_budget_is_omitted_from_canonical_budgetless_mission(self):
        proposed = proposal()
        proposed["mission"]["structure_growth_budget"] = None
        _service, view = self._propose(proposal_value=proposed)
        self.assertNotIn("structure_growth_budget", view["mission"])
        self.assertEqual(view["mission_digest"], mission_digest(view["mission"]))

    def test_policy_auto_approves_and_records_six_check_receipt(self):
        self._prepare_automatic_approval()
        with mock.patch("agentos.attention.Notifier.notify") as notify:
            service, view = self._propose(verify=self._automatic_commands())

        self.assertEqual(view["state"], "APPROVED")
        answer = self._answer_for(view["mission_id"])
        self.assertEqual(answer.payload["approver"], "agentos-policy")
        self.assertEqual(answer.provenance["creator"], "agentos-policy")
        self.assertEqual(answer.payload["workflow_mode"], "guarded")
        receipt = self._receipt_for_answer(answer)
        self.assertEqual(receipt.payload["actor"], "agentos-policy")
        self.assertEqual(receipt.payload["effect"],
                         "automatic_mission_approval")
        self.assertEqual(
            [check["name"] for check in receipt.payload["checks"]],
            ["guarded-path", "preflight", "hermetic-verification",
             "base-freshness", "risk-tier", "authority-exception"],
        )
        self.assertTrue(all(check["passed"]
                            for check in receipt.payload["checks"]))
        notify.assert_not_called()

    def test_non_default_authority_envelope_still_declines_auto_approval(self):
        # The canonical default envelope (stamped on every composed Mission)
        # must not read as an authority exception — but any deviation from
        # that default still must.
        self._prepare_automatic_approval()
        with mock.patch("agentos.attention.Notifier.notify"):
            service, view = self._propose(verify=self._automatic_commands())
        self.assertEqual(view["state"], "APPROVED")

        mission = self.graph.require(view["mission_id"])
        doctored_payload = json.loads(json.dumps(mission.payload))
        doctored_payload["authority_envelope"]["writable_data"][
            "granted"] = ["src", "an/escalated/path"]
        doctored = SimpleNamespace(id=mission.id, payload=doctored_payload)
        decisions = [node for _, node in self.graph.neighbors(
            view["mission_id"], direction="in") if node.type == "Decision"]
        evaluation = service.automatic_approval_evaluation(
            doctored, decisions[-1])
        self.assertFalse(evaluation["eligible"])
        authority = [check for check in evaluation["checks"]
                     if check["name"] == "authority-exception"][0]
        self.assertFalse(authority["passed"])
        self.assertEqual(authority["observed"]["exception_fields"],
                         ["authority_envelope"])

    def test_auto_approval_policy_hot_reloads_for_the_next_decision(self):
        self._prepare_automatic_approval()
        policy_mod.set_value(
            "autonomy.low_risk_spec_auto_approval", False,
            "test", graph=self.graph)
        first_service, first = self._propose(
            verify=self._automatic_commands())
        self.assertEqual(first["state"], "SPEC_READY")
        self.assertEqual(self.graph.neighbors(
            first["decision_id"], edge_type="answers", direction="in"), [])

        policy_mod.set_value(
            "autonomy.low_risk_spec_auto_approval", True,
            "test", graph=self.graph)
        second_service, second = self._propose(
            verify=self._automatic_commands())
        self.assertEqual(second["state"], "APPROVED")
        self.assertEqual(
            self._answer_for(second["mission_id"]).payload["approver"],
            "agentos-policy")
        self.assertEqual(first_service.show(first["mission_id"])["state"],
                         "SPEC_READY")
        self.assertEqual(second_service.show(second["mission_id"])["state"],
                         "APPROVED")

    def test_guarded_path_leaves_automatic_approval_open(self):
        self._prepare_automatic_approval()
        service, view = self._propose(
            verify=self._automatic_commands(), writable=("agentos/service.py", "src"))
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")
        self.assertEqual(self.graph.neighbors(
            view["decision_id"], edge_type="answers", direction="in"), [])

    def test_invariant_path_leaves_automatic_approval_open(self):
        self._prepare_automatic_approval()
        service, view = self._propose(
            verify=self._automatic_commands(),
            writable=("agentos/invariants.py", "src"))
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_blocking_preflight_finding_alone_leaves_automatic_approval_open(self):
        self._prepare_automatic_approval()
        for severity in ("blocking", None, "unknown"):
            with self.subTest(severity=severity):
                finding = {"code": "synthetic", "message": "observed preflight finding",
                           **({"severity": severity} if severity else {})}
                with mock.patch(
                        "agentos.brain_delegation.preflight_verification",
                        return_value=[finding]):
                    service, view = self._propose(verify=self._automatic_commands())
                self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_warning_only_preflight_finding_still_auto_approves(self):
        # Owner ruling 2026-11-22: warnings are advisory. A pinned-surface
        # warning on docs/FEATURES.md kept every planned spec from approval.
        self._prepare_automatic_approval()
        finding = {"code": "pinned_surface_overlap", "severity": "warning",
                   "message": "observed preflight warning"}
        with mock.patch(
                "agentos.brain_delegation.preflight_verification",
                return_value=[finding]):
            service, view = self._propose(verify=self._automatic_commands())
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_registered_module_outside_the_allowlist_auto_approves_when_not_hazardous(self):
        # Owner ruling 2026-11-21: the containment-hazard inventory, not the
        # hermetic allowlist, decides; nearly every planned spec fell back
        # to a person under the allowlist rule.
        self._prepare_automatic_approval(hermetic=())
        service, view = self._propose(verify=self._automatic_commands())
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_hazardous_registered_module_leaves_automatic_approval_open(self):
        # test_gate is a candidate-mutating module in the hazard inventory.
        self._prepare_automatic_approval(registered=("test_gate",), hermetic=())
        service, view = self._propose(verify=self._automatic_commands("test_gate"))
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def _verification_problems(self, extra):
        from agentos.brain_delegation import ServiceMixin
        payload = {"verification_commands": self._automatic_commands() + [extra]}
        base = _git(self.repo, "rev-parse", "HEAD").strip()
        observed = ServiceMixin._automatic_verification_observation(
            payload, repo_root=str(self.repo), base_commit=base)
        return [problem["code"] for problem in observed["problems"]]

    def test_agentos_module_help_command_is_an_accepted_verification_command(self):
        self._prepare_automatic_approval()
        self.assertEqual(self._verification_problems(
            ["python3", "-m", "agentos.rule_registry", "--help"]), [])

    def test_other_module_commands_stay_unaccepted(self):
        self._prepare_automatic_approval()
        for extra in (["python3", "-m", "agentos.rule_registry", "--write"],
                      ["python3", "-m", "tools.release_gate", "--help"],
                      ["python3", "-m", "agentos.rule_registry", "--help", "x"],
                      ["python3", "-m", "agentos..x", "--help"],
                      ["sh", "-m", "agentos.rule_registry", "--help"]):
            with self.subTest(extra=extra):
                self.assertIn("verification_command_not_registered_unittest",
                              self._verification_problems(extra))

    def test_unavailable_or_malformed_gate_manifest_fails_closed(self):
        self._prepare_automatic_approval()
        manifest = self.repo / "tests" / "gate_manifest.json"
        for state in ("malformed", "unavailable"):
            with self.subTest(state=state):
                if state == "malformed":
                    manifest.write_text("{not-json")
                else:
                    manifest.unlink()
                _git(self.repo, "add", "-A")
                _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
                     "commit", "-qm", f"{state} gate manifest")
                _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                service, view = self._propose(
                    verify=self._automatic_commands())
                self.assertEqual(service.show(view["mission_id"])["state"],
                                 "SPEC_READY")

    def test_malformed_enabled_policy_fails_closed(self):
        self._prepare_automatic_approval()
        path = policy_mod.policy_path()
        before = path.stat().st_mtime_ns
        path.write_text("{not-json")
        # The store reloads only when the file's mtime changes. Linux stamps
        # files from a coarse clock, so a write a moment after set_value can
        # keep the old mtime. Move it forward, as a later edit would.
        os.utime(path, ns=(before, before + 1_000_000))
        service, view = self._propose(verify=self._automatic_commands())
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_base_freshness_failures_leave_automatic_approval_open(self):
        self._prepare_automatic_approval()
        canonical = spec_gate._base_freshness
        for status in ("stale", "unavailable", "malformed"):
            with self.subTest(status=status):
                observed = {
                    "id": "base_freshness", "status": status,
                    "severity": "blocking", "evidence": {"status": status},
                    "priority": 20, "remedy": "operator approval required",
                }
                calls = 0

                def freshness(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return canonical(*args, **kwargs)
                    return observed

                with mock.patch(
                        "agentos.brain_delegation.spec_gate._base_freshness",
                        side_effect=freshness):
                    service, view = self._propose(
                        verify=self._automatic_commands())
                self.assertEqual(service.show(view["mission_id"])["state"],
                                 "SPEC_READY")

    def test_high_risk_alone_leaves_automatic_approval_open(self):
        self._prepare_automatic_approval(home_repository=False)
        service, view = self._propose(verify=self._automatic_commands())
        decision = self.graph.require(view["decision_id"])
        self.assertEqual(decision.payload["evidence_pack"]["risk_tier"], "high")
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_default_authority_envelope_is_not_an_exception(self):
        # Every composed Mission carries the canonical default envelope;
        # its presence alone must not decline automatic approval. A
        # deviation from the default still declines (covered by
        # test_non_default_authority_envelope_still_declines_auto_approval).
        self._prepare_automatic_approval()
        proposed = proposal(verify=self._automatic_commands())
        proposed["mission"]["authority_envelope"] = default_authority_envelope(
            proposed["mission"])
        with mock.patch("agentos.attention.Notifier.notify"):
            service, view = self._propose(proposal_value=proposed)
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    @mock.patch("agentos.spec_gate.evaluate", return_value={
        "status": "ready", "ready": True, "checks": [],
        "blocking_count": 0, "selected_correction": None,
        "corrective_reply": None,
        "approval_authority": "MissionService.approve canonical preflight",
        "advance_after_approval": True,
    })
    def test_goal_delegated_approval_is_revalidated_at_service_boundary(
            self, _readiness):
        service, view = self._propose()
        mission = self.graph.require(view["mission_id"])
        idea = resolve_origin_idea(self.graph, mission)
        self.assertIsNotNone(idea)
        brain = OperatorBrain(service, self.repo, transport="stub")
        brain.conversational_intent(
            f"/goal Complete only Idea {idea.id}")
        command = brain.conversational_intent("/delegate-approvals")
        service.answer_decision(
            decision_id=command["decision_id"], choice="authorize",
            channel="browser",
            approver="brian")
        goal_id = brain.standing_intent()["id"]
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": BRAIN_EPOCH,
            "agent_role": "operator", "repo_root": self.repo.as_posix(),
            "action": "plan_queued", "status": "success",
            "standing_intent_id": goal_id,
            "target": {"idea_id": idea.id, "engine": "stub"},
            "result": {"mission_id": mission.id},
        }, {"creator": "operator-brain"})
        request = {
            "action": "approve", "target": {"mission_id": mission.id},
            "rationale": "The exact scoped specification is ready.",
            "ask_first": True, "mission_id": mission.id,
            "mission_version": service.operator_mission_version(mission.id),
            "world_digest": "sha256:observed-world",
            "advance_after_approval": True,
        }
        delegation = brain._trust_provenance(request)[1]["goal_delegation"]

        with self.assertRaises(ServiceError) as refused:
            service.approve(
                mission_id=mission.id, digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
                approver="operator-brain", goal_delegation=delegation,
                override_preflight=True,
                preflight_override_reason="Delegation cannot override")
        self.assertEqual(refused.exception.code,
                         "brain.delegation.override_forbidden")

        claim = service.claim_operator_brain_action(
            mission_id=mission.id,
            mission_version=request["mission_version"],
            world_digest=request["world_digest"], action="approve",
            actor="operator-brain", goal_delegation=delegation)
        approved = service.approve(
            mission_id=mission.id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
            approver="operator-brain", goal_delegation=delegation)

        self.assertTrue(claim["effect"])
        self.assertEqual(approved["state"], "APPROVED")
        answer = self._answer_for(mission.id)
        self.assertEqual(
            answer.payload["goal_delegation"]["decision_id"],
            command["decision_id"])

    def test_missing_binary_refuses_approval_and_keeps_spec_ready(self):
        service, view = self._propose(verify=[[MISSING, "--check"]])
        with self.assertRaises(ServiceError) as caught:
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
            )
        self.assertEqual(caught.exception.code,
                         "approve.verification_preflight_failed")
        self.assertIn(MISSING, caught.exception.detail["message"])
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_vacuous_negation_refuses_approval(self):
        service, view = self._propose(verify=[["sh", "-c", f"! {MISSING} -q foo"]])
        with self.assertRaises(ServiceError) as caught:
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
            )
        self.assertEqual(
            [f["code"] for f in caught.exception.detail["findings"]],
            ["vacuous_negation"],
        )
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_override_approves_and_is_recorded(self):
        service, view = self._propose(verify=[[MISSING, "--check"]])
        approved = service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
            override_preflight=True,
            preflight_override_reason="Reviewed finding and accept this exception",
        )
        self.assertEqual(approved["state"], "APPROVED")
        answer = self._answer_for(view["mission_id"])
        self.assertTrue(answer.payload["preflight_override"])
        self.assertEqual(answer.payload["preflight_override_reason"],
                         "Reviewed finding and accept this exception")
        self.assertEqual([f["code"] for f in answer.payload["preflight_findings"]],
                         ["binary_not_found"])

    def test_override_reason_is_required_and_bounded(self):
        invalid = (None, "", "   ", "two\nlines", " padded", "x" * 241)
        for reason in invalid:
            with self.subTest(reason=reason):
                with self.assertRaises(ServiceError):
                    MissionService._validate_preflight_override_reason(True, reason)
        self.assertEqual(
            MissionService._validate_preflight_override_reason(True, "human judgment"),
            "human judgment")
        self.assertIsNone(
            MissionService._validate_preflight_override_reason(False, None))

    def test_browser_finding_is_visible_refused_and_overridable(self):
        service, view = self._propose(
            verify=[["python3", "-m", "playwright", "test"]])
        decision = self.graph.require(view["decision_id"])
        self.assertEqual(codes(decision.payload["verification_preflight"]),
                         ["browser_environment"])
        self.assertEqual(codes(service.show(view["mission_id"])["preflight"]),
                         ["browser_environment"])

        with self.assertRaises(ServiceError) as caught:
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
            )
        self.assertEqual(caught.exception.code,
                         "approve.verification_preflight_failed")
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

        approved = service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
            override_preflight=True,
            preflight_override_reason="Browser proof runs outside approval",
        )
        self.assertEqual(approved["state"], "APPROVED")
        answer = self._answer_for(view["mission_id"])
        self.assertTrue(answer.payload["preflight_override"])
        self.assertEqual(codes(answer.payload["preflight_findings"]),
                         ["browser_environment"])

    def test_findings_travel_on_the_decision_and_the_mission_view(self):
        service, view = self._propose(verify=[[MISSING, "--check"]])
        decision = self.graph.require(view["decision_id"])
        self.assertEqual(
            [f["code"] for f in decision.payload["verification_preflight"]],
            ["binary_not_found"],
        )
        shown = service.show(view["mission_id"])
        self.assertEqual([f["code"] for f in shown["preflight"]],
                         ["binary_not_found"])

    def test_answer_decision_refuses_and_forwards_the_override(self):
        service, view = self._propose(verify=[[MISSING, "--check"]])
        with self.assertRaises(ServiceError):
            service.answer_decision(
                decision_id=view["decision_id"], choice="approve")
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")
        result = service.answer_decision(
            decision_id=view["decision_id"], choice="approve",
            override_preflight=True,
            preflight_override_reason="Reviewed finding and accept this exception")
        self.assertEqual(result["state"], "APPROVED")

    def test_root_tests_spellings_are_blocking(self):
        for path in ("tests", "tests/", "./tests"):
            with self.subTest(path=path):
                findings = preflight_verification([], writable_paths=[path])
                self.assertEqual([f["code"] for f in findings],
                                 ["broad_tests_path"])
                self.assertIn("individually", findings[0]["message"])

    def test_specific_test_file_is_accepted(self):
        findings = preflight_verification(
            [], writable_paths=["tests/test_feature.py"])
        self.assertEqual(findings, [])

    def test_broad_tests_path_is_visible_refused_and_overridable(self):
        service, view = self._propose(writable=("tests/",))
        decision = self.graph.require(view["decision_id"])
        self.assertEqual(
            [f["code"] for f in decision.payload["verification_preflight"]],
            ["broad_tests_path"],
        )
        self.assertEqual(
            [f["code"] for f in service.show(view["mission_id"])["preflight"]],
            ["broad_tests_path"],
        )

        with self.assertRaises(ServiceError) as caught:
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
            )
        self.assertEqual(caught.exception.code,
                         "approve.verification_preflight_failed")
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

        approved = service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
            override_preflight=True,
            preflight_override_reason="Focused path is intentional for this mission",
        )
        self.assertEqual(approved["state"], "APPROVED")
        answer = self._answer_for(view["mission_id"])
        self.assertTrue(answer.payload["preflight_override"])
        self.assertEqual(
            [f["code"] for f in answer.payload["preflight_findings"]],
            ["broad_tests_path"],
        )

    def test_specific_test_file_mission_remains_approvable(self):
        service, view = self._propose(writable=("tests/test_feature.py",))
        self.assertEqual(service.show(view["mission_id"])["preflight"], [])
        approved = service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        self.assertEqual(approved["state"], "APPROVED")


class AutomaticApprovalBaseFreshnessTest(NativeGraphCase):
    """Automatic approval against a base that origin/main has moved past.

    Real commits advance origin/main after the spec is composed. Borrows
    ApprovalGateTest's fixture helpers without inheriting its tests.
    """

    setUp = ApprovalGateTest.setUp
    _propose = ApprovalGateTest._propose
    _prepare_automatic_approval = ApprovalGateTest._prepare_automatic_approval
    _automatic_commands = staticmethod(ApprovalGateTest._automatic_commands)

    def _evaluate_after_origin_advances(self, changed_path,
                                        writable=("src",),
                                        modules=("test_alpha",)):
        self._prepare_automatic_approval(registered=modules, hermetic=modules)
        policy_mod.set_value(
            "autonomy.low_risk_spec_auto_approval", False,
            "test", graph=self.graph)
        verify = [command for module in modules
                  for command in self._automatic_commands(module)[:1]]
        verify.append(["git", "diff", "--check"])
        service, view = self._propose(verify=verify, writable=writable)
        self.assertEqual(view["state"], "SPEC_READY")
        base = view["mission"]["repository"]["base_commit"]

        target = self.repo / changed_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("advanced\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", f"advance {changed_path}")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        origin = _git(self.repo, "rev-parse", "origin/main").strip()
        self.assertNotEqual(origin, base)

        policy_mod.set_value(
            "autonomy.low_risk_spec_auto_approval", True,
            "test", graph=self.graph)
        mission = self.graph.require(view["mission_id"])
        decision = self.graph.require(view["decision_id"])
        evaluation = service.automatic_approval_evaluation(mission, decision)
        freshness = [check for check in evaluation["checks"]
                     if check["name"] == "base-freshness"][0]
        self.assertEqual(freshness["observed"]["evidence"]["base_commit"], base)
        self.assertEqual(
            freshness["observed"]["evidence"]["observed_commit"], origin)
        return evaluation, freshness

    def test_disjoint_advance_is_approvable(self):
        evaluation, freshness = self._evaluate_after_origin_advances(
            "docs/elsewhere.md")
        self.assertTrue(evaluation["eligible"])
        self.assertTrue(freshness["passed"])
        self.assertEqual(freshness["observed"]["status"], "stale-but-disjoint")
        evidence = freshness["observed"]["evidence"]
        self.assertEqual(evidence["overlap"], [])
        self.assertEqual(evidence["ignored_overlap"], [])
        self.assertEqual(evidence["changed_paths"], ["docs/elsewhere.md"])

    def test_ignored_baseline_overlap_is_approvable(self):
        # A writable baselines file needs the ratchet lane in verification.
        evaluation, freshness = self._evaluate_after_origin_advances(
            "tools/slopcheck_baselines.json",
            writable=("src", "tools/slopcheck_baselines.json"),
            modules=("test_alpha", "test_structure_ratchet_lane"))
        self.assertTrue(evaluation["eligible"])
        self.assertTrue(freshness["passed"])
        self.assertEqual(freshness["observed"]["status"], "stale-but-disjoint")
        evidence = freshness["observed"]["evidence"]
        self.assertEqual(evidence["overlap"], [])
        self.assertEqual(evidence["ignored_overlap"],
                         ["tools/slopcheck_baselines.json"])

    def test_writable_path_overlap_leaves_automatic_approval_open(self):
        evaluation, freshness = self._evaluate_after_origin_advances(
            "src/out.txt")
        self.assertFalse(evaluation["eligible"])
        self.assertFalse(freshness["passed"])
        self.assertEqual(freshness["observed"]["status"],
                         "stale-with-writable-path-overlap")
        self.assertEqual(freshness["observed"]["evidence"]["overlap"],
                         ["src/out.txt"])
        self.assertTrue(all(check["passed"] for check in evaluation["checks"]
                            if check["name"] != "base-freshness"))


class LaneGapTest(unittest.TestCase):
    """Writable test modules the deploy gate cannot see (#278/#279 class)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "tools").mkdir(parents=True)
        (self.repo / "tools" / "test_gate.py").write_text(
            'CANONICAL_LANES = ["test_alpha", "test_beta"]\n')

    def tearDown(self):
        self.tmp.cleanup()

    def test_unregistered_module_is_blocking(self):
        findings = preflight_verification(
            [], writable_paths=["tests/test_newlane.py"],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["unregistered_test_lane"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("tests/gate_manifest.json", findings[0]["message"])
        self.assertIn("test_newlane", findings[0]["message"])

    def test_registered_module_is_clean(self):
        findings = preflight_verification(
            [], writable_paths=["tests/test_alpha.py"],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_writable_gate_manifest_covers_new_modules(self):
        findings = preflight_verification(
            [], writable_paths=["tests/test_newlane.py",
                                "tests/gate_manifest.json"],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_writable_gate_runner_alone_no_longer_waives(self):
        # Since #683 tools/test_gate.py holds no lane registry, so making
        # it writable cannot register anything; only a writable
        # tests/gate_manifest.json waives the lane-gap check.
        findings = preflight_verification(
            [], writable_paths=["tests/test_newlane.py", "tools/test_gate.py"],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["unregistered_test_lane"])

    def test_repository_without_a_gate_registry_is_not_linted(self):
        (self.repo / "tools" / "test_gate.py").unlink()
        findings = preflight_verification(
            [], writable_paths=["tests/test_newlane.py"],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_no_repo_root_skips_the_check(self):
        findings = preflight_verification(
            [], writable_paths=["tests/test_newlane.py"])
        self.assertEqual(findings, [])

    def test_unregistered_module_remedy_directs_to_an_existing_lane(self):
        findings = preflight_verification(
            [], writable_paths=["tests/test_newlane.py"],
            repo_root=self.repo.as_posix())
        self.assertIn("append", findings[0]["message"])
        self.assertIn("existing canonical_lanes lane", findings[0]["message"])


class MissingTestModuleTest(unittest.TestCase):
    """2026-11-19: approval accepted `python3 -m unittest tests.test_claude`,
    a module that does not exist, so every verification run failed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_alpha.py").write_text("")

    def findings(self, target, writable=()):
        return [finding for finding in preflight_verification(
            [["python3", "-m", "unittest", target]], writable_paths=list(writable),
            repo_root=self.repo.as_posix()) if finding["code"] == "missing_test_module"]

    def test_a_missing_module_is_blocking(self):
        findings = self.findings("tests.test_claude")
        self.assertEqual([finding["severity"] for finding in findings], ["blocking"])
        self.assertIn("tests/test_claude.py does not exist", findings[0]["message"])

    def test_an_existing_module_is_clean(self):
        self.assertEqual(self.findings("tests.test_alpha"), [])

    def test_a_module_the_spec_creates_is_clean(self):
        self.assertEqual(self.findings("tests.test_claude", writable=["tests/test_claude.py"]), [])

    def test_a_class_or_method_target_resolves_to_its_module(self):
        self.assertEqual(self.findings("tests.test_alpha.AlphaTest.test_one"), [])
        self.assertEqual(len(self.findings("tests.test_claude.ClaudeTest.test_one")), 1)

    def test_a_lane_readiness_closure_adds_is_left_to_the_harness(self):
        self.assertEqual(self.findings(spec_gate.RATCHET_LANE), [])


class LaneCountDivergenceTest(unittest.TestCase):
    """Approval refuses a mission that makes tests/gate_manifest.json
    writable while its committed canonical_lanes count already differs
    from tools/test_gate.py's fixed SHARD_COUNT (#... class): the gate
    partitions exactly SHARD_COUNT lanes, so a divergent manifest must not
    be carried through review as writable."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "tools").mkdir(parents=True)
        (self.repo / "tests").mkdir(parents=True)

    def _write(self, shard_count, lane_count):
        (self.repo / "tools" / "test_gate.py").write_text(
            f"SHARD_COUNT = {shard_count}\n")
        lanes = [["test_alpha"]] + [[] for _ in range(lane_count - 1)]
        (self.repo / "tests" / "gate_manifest.json").write_text(
            json.dumps({"canonical_lanes": lanes, "hermetic_modules": []}))

    def test_matching_lane_count_is_clean(self):
        self._write(shard_count=2, lane_count=2)
        findings = preflight_verification(
            [], writable_paths=["tests/gate_manifest.json"],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_divergent_lane_count_is_blocking(self):
        self._write(shard_count=2, lane_count=3)
        findings = preflight_verification(
            [], writable_paths=["tests/gate_manifest.json"],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["gate_lane_count_mismatch"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("3", findings[0]["message"])
        self.assertIn("2", findings[0]["message"])

    def test_divergent_manifest_left_unwritable_is_not_linted(self):
        # Only meaningful when the mission is the one making the manifest
        # writable; an unrelated mission cannot fix or be blamed for a
        # pre-existing divergence it never touches.
        self._write(shard_count=2, lane_count=3)
        findings = preflight_verification(
            [], writable_paths=["src/feature.py"],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_missing_shard_count_is_not_linted(self):
        (self.repo / "tools" / "test_gate.py").write_text("X = 1\n")
        (self.repo / "tests" / "gate_manifest.json").write_text(
            json.dumps({"canonical_lanes": [["test_alpha"]],
                        "hermetic_modules": []}))
        findings = preflight_verification(
            [], writable_paths=["tests/gate_manifest.json"],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])


class StaticFactsLaneCountTest(unittest.TestCase):
    """agentos.static_facts exposes the manifest lane count and the fixed
    shard count as read-only facts, independent of any check's severity or
    remedy projection of them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gate_manifest_lane_count_reads_the_real_manifest(self):
        write_gate_registry_fixture(self.repo, "present", via="manifest")
        self.assertEqual(
            static_facts.gate_manifest_lane_count(self.repo.as_posix()), 1)

    def test_gate_manifest_lane_count_none_when_absent(self):
        self.assertIsNone(
            static_facts.gate_manifest_lane_count(self.repo.as_posix()))

    def test_gate_shard_count_reads_the_real_registry(self):
        (self.repo / "tools").mkdir(parents=True)
        (self.repo / "tools" / "test_gate.py").write_text(
            "SHARD_COUNT = 7\n")
        self.assertEqual(
            static_facts.gate_shard_count(self.repo.as_posix()), 7)

    def test_gate_shard_count_none_when_absent(self):
        self.assertIsNone(static_facts.gate_shard_count(self.repo.as_posix()))


class GateOnlyModuleProofAdvisoryTest(unittest.TestCase):
    """Writable gate-only modules should be named in executor proof."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        manifest = self.repo / "tests" / "gate_manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({
            "canonical_lanes": [[
                "test_alpha", "test_beta", "test_hermetic", "test_apns",
            ]],
            "hermetic_modules": ["test_hermetic"],
        }))

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths, commands=None, payload=None):
        return preflight_verification(
            commands or [], writable_paths=paths,
            repo_root=self.repo.as_posix(), payload=payload)

    def test_contained_command_does_not_cover_gate_only_overlap(self):
        findings = self._findings(
            ["tests/test_alpha.py"],
            [["python3", "-m", "unittest", "tests.test_alpha"]])
        self.assertEqual(codes(findings), ["gate_only_module_proof_gap"])
        self.assertIn("`test_alpha`", findings[0]["message"])

    def test_unnamed_overlap_warns_once_with_every_exact_module_and_remedy(self):
        (self.repo / "tests" / "test_alpha_extra.py").write_text("")
        findings = self._findings(
            ["tests/test_alpha.py", "tests/test_beta.py"],
            [["python3", "-m", "unittest", "tests.test_alpha_extra"]])
        self.assertEqual(codes(findings), ["gate_only_module_proof_gap"])
        self.assertEqual(findings[0]["severity"], "warning")
        self.assertEqual(codes(findings, "blocking"), [])
        self.assertIn("`test_alpha`", findings[0]["message"])
        self.assertIn("`test_beta`", findings[0]["message"])
        self.assertNotIn("test_hermetic", findings[0]["message"])
        self.assertIn("required whole-module pre_landing/host proof", findings[0]["message"])
        self.assertIn("bind a runnable host command", findings[0]["message"])

    def test_contained_command_leaves_every_gate_only_module_uncovered(self):
        findings = self._findings(
            ["tests/test_alpha.py", "tests/test_beta.py"],
            [["python3", "-m", "unittest", "tests.test_alpha"]])
        self.assertEqual(codes(findings), ["gate_only_module_proof_gap"])
        self.assertIn("`test_alpha`", findings[0]["message"])
        self.assertIn("`test_beta`", findings[0]["message"])

    def test_no_gate_only_overlap_is_quiet(self):
        self.assertEqual(self._findings(["tests/test_hermetic.py"]), [])

    def test_required_bound_whole_module_host_coverage_removes_warning(self):
        criterion = spec_gate.HOST_PROOF_CLAUSE + "python3 -m unittest tests.test_alpha"
        row = {"criterion": criterion, "required_proof_type": "command", "required": True,
               "stage": "pre_landing", "environment": "host",
               "command": ["python3", "-m", "unittest", "tests.test_alpha"]}
        payload = {"success_criteria": [criterion], "criterion_obligations": [row]}
        self.assertEqual(self._findings(["tests/test_alpha.py"], payload=payload), [])
        payload["criterion_obligations"] = {criterion: {
            key: value for key, value in row.items() if key != "criterion"}}
        self.assertEqual(self._findings(["tests/test_alpha.py"], payload=payload), [])
        partial = self._findings(["tests/test_alpha.py", "tests/test_beta.py"], payload=payload)
        self.assertEqual(codes(partial), ["gate_only_module_proof_gap"])
        self.assertIn("`test_beta`", partial[0]["message"])
        self.assertNotIn("test_alpha", partial[0]["message"])

    def test_invalid_host_coverage_cannot_suppress_module_warning(self):
        criterion = "Gate-only widget checks pass."
        row = {"criterion": criterion, "required_proof_type": "command", "required": True,
               "stage": "pre_landing", "environment": "host",
               "command": ["python3", "-m", "unittest", "tests.test_alpha"]}
        variants = [{"required": False}, {"required": None},
                    {"criterion": "Unbound criterion"}, {"environment": "contained"},
                    {"stage": "candidate"}, {"required_proof_type": "review"},
                    {"command": ["python3", "-m", "unittest", "tests.test_beta"]},
                    {"command": ["python3", "-m", "unittest", "tests.test_alpha.WidgetTest"]},
                    {"command": ["echo", "tests.test_alpha"]}]
        for change in variants + [{"advisory": True}]:
            with self.subTest(change=change):
                authored = {**row, **change}
                if change == {"advisory": True}:
                    authored.pop("required")
                findings = self._findings(["tests/test_alpha.py"], payload={
                    "success_criteria": [criterion], "criterion_obligations": [authored]})
                self.assertIn("gate_only_module_proof_gap", codes(findings, "warning"))

    def test_host_coverage_without_a_runnable_route_keeps_warning(self):
        criterion = "Gate-only widget checks pass."
        payload = {"success_criteria": [criterion], "criterion_obligations": [{
            "criterion": criterion, "required_proof_type": "command", "required": True,
            "stage": "pre_landing", "environment": "host",
            "command": ["python3", "-m", "unittest", "tests.test_alpha"]}]}
        with mock.patch("agentos.proof_stages.landing_capabilities", return_value={
                "test_alpha": {"hosts": ["deploy_gate"], "reason": "fixture cannot run"}}):
            findings = self._findings(["tests/test_alpha.py"], payload=payload)
        self.assertIn("gate_only_module_proof_gap", codes(findings, "warning"))

    def test_named_nonhermetic_module_keeps_its_blocking_finding(self):
        findings = self._findings(
            ["tests/test_apns.py"],
            [["python3", "-m", "unittest", "tests.test_apns"]])
        self.assertEqual(codes(findings), ["non_hermetic_module", "gate_only_module_proof_gap"])
        self.assertEqual(findings[0]["severity"], "blocking")


class GateOnlyCriterionProofTest(unittest.TestCase):
    """A behavioral criterion proved only by a gate-only test module blocks."""

    CRITERION = "The pinned widget keeps its order (tests.test_pinned.WidgetTest)."
    CONTAINED = ["python3", "-m", "unittest", "tests.test_alpha"]
    HOST = ["python3", "-m", "unittest", "tests.test_pinned"]

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        (self.repo / "tests").mkdir()
        for name in ("test_pinned", "test_alpha"):
            (self.repo / "tests" / f"{name}.py").write_text(
                "import unittest\n\n\nclass WidgetTest(unittest.TestCase):\n"
                "    def test_order(self):\n        pass\n")
        # The Mac-pinned set is empty on a Mac; fix it so results hold anywhere.
        patcher = mock.patch.object(
            spec_gate, "mac_only_modules", return_value=frozenset({"test_pinned"}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def gaps(self, criteria, commands=None, **payload):
        commands = commands or [self.CONTAINED]
        findings = preflight_verification(
            commands, repo_root=self.repo.as_posix(),
            payload={"success_criteria": criteria,
                     "verification_commands": commands, **payload})
        return [finding for finding in findings
                if finding["code"] == "gate_only_module_proof_gap"
                and finding["severity"] == "blocking"]

    def host_row(self, **changes):
        return {"criterion": self.CRITERION, "required": True,
                "required_proof_type": "command", "stage": "pre_landing",
                "environment": "host", "command": self.HOST, **changes}

    def test_criterion_naming_only_a_mac_pinned_module_blocks(self):
        for reference in ("tests/test_pinned.py", "tests.test_pinned",
                          "tests.test_pinned.WidgetTest",
                          "tests.test_pinned.WidgetTest.test_order", "test_pinned"):
            with self.subTest(reference=reference):
                gaps = self.gaps([f"The pinned widget keeps its order ({reference})."])
                self.assertEqual(len(gaps), 1)
                self.assertEqual(gaps[0]["modules"], ["test_pinned"])

    def test_hazardous_module_blocks_even_when_its_class_runs(self):
        gaps = self.gaps(["Push delivery retries (tests.test_apns.RetryTest)."],
                         [["python3", "-m", "unittest", "tests.test_apns.RetryTest"]])
        self.assertEqual([gap["modules"] for gap in gaps], [["test_apns"]])

    def test_explicit_host_proof_clause_is_not_blocked(self):
        clause = spec_gate.HOST_PROOF_CLAUSE + " ".join(self.HOST)
        self.assertEqual(self.gaps([clause]), [])

    def test_contained_run_of_the_criterion_test_proves_it(self):
        cases = {
            "named class of the Mac-pinned module": dict(commands=[
                self.CONTAINED, ["python3", "-m", "unittest", "tests.test_pinned.WidgetTest"]]),
            "contained module the criterion also names": dict(criteria=[
                "The widget keeps its order (tests.test_pinned and tests.test_alpha)."]),
            "criteria_coverage to a contained module": dict(
                criteria_coverage=[[" The pinned widget  keeps its order "
                                    "(tests.test_pinned.WidgetTest)."]]),
        }
        for label, case in cases.items():
            with self.subTest(label):
                criteria = case.pop("criteria", [self.CRITERION])
                self.assertEqual(self.gaps(criteria, **case), [])

    def test_another_class_of_the_module_does_not_prove_the_named_class(self):
        gaps = self.gaps([self.CRITERION], [
            ["python3", "-m", "unittest", "tests.test_pinned.OtherTest"]])
        self.assertEqual(len(gaps), 1)

    def test_message_names_the_criterion_module_and_remedy(self):
        message = self.gaps([self.CRITERION])[0]["message"]
        self.assertIn(self.CRITERION, message)
        self.assertIn("`test_pinned`", message)
        self.assertIn("put the criterion's test in a module contained verification runs",
                      message)
        self.assertIn("name that module in verification_commands", message)
        self.assertIn("required pre_landing host proof that runs the module", message)

    def test_required_host_proof_bound_to_the_criterion_proves_it(self):
        spaced = self.host_row(criterion="The pinned widget  keeps its order "
                                         "(tests.test_pinned.WidgetTest). ")
        for row in (self.host_row(), spaced, {
                key: value for key, value in self.host_row().items()
                if key not in ("required", "environment")}):
            with self.subTest(row=row):
                self.assertEqual(
                    self.gaps([self.CRITERION], criterion_obligations=[row]), [])
        keyed = {self.CRITERION: {key: value for key, value in self.host_row().items()
                                  if key != "criterion"}}
        self.assertEqual(self.gaps([self.CRITERION], criterion_obligations=keyed), [])

    def test_unbound_optional_or_other_module_host_proof_still_blocks(self):
        for row in (self.host_row(required=False),
                    self.host_row(command=self.CONTAINED),
                    self.host_row(criterion="Another criterion."),
                    self.host_row(environment="contained")):
            with self.subTest(row=row):
                gaps = self.gaps([self.CRITERION], criterion_obligations=[row])
                self.assertEqual([gap["modules"] for gap in gaps], [["test_pinned"]])


class ProofDigestHazardTest(unittest.TestCase):
    """Writable sources pinned by the simulator-proof digest (#326 class)."""

    MANIFEST = "docs/design/ios-proof/current/manifest.json"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        manifest = self.repo / self.MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({
            "source_files": ["agentos/server.py",
                             "apps/ios/AgentOS/App/RootTabView.swift"],
            "source_digest": "0" * 64,
            "captures": [{
                "file": "iphone-work.png",
                "source_commit": "a" * 40,
                "source_files": ["apps/ios/AgentOS/App/RootTabView.swift"],
            }],
        }))

    def tearDown(self):
        self.tmp.cleanup()

    CHECK = ["python3", "tools/verify_ios_proof.py", "--check-source-digest"]

    def _findings(self, paths, commands=()):
        return preflight_verification(
            list(commands), writable_paths=paths,
            repo_root=self.repo.as_posix())

    def test_writable_pinned_source_is_blocking_and_names_the_remedy(self):
        findings = self._findings(["agentos/server.py"])
        self.assertEqual(codes(findings, "blocking"),
                         ["proof_digest_invalidation"])
        self.assertIn("agentos/server.py", findings[0]["message"])
        self.assertIn("--advance-source-digest", findings[0]["message"])

    def test_writable_directory_covering_a_source_is_blocking(self):
        findings = self._findings(["apps/ios/"])
        self.assertEqual(codes(findings, "blocking"),
                         ["proof_digest_invalidation"])
        self.assertIn("RootTabView.swift", findings[0]["message"])

    def test_provenance_bound_source_demands_recapture_not_advance(self):
        # RootTabView.swift is bound to a capture's exact commit: advancing
        # the global digest cannot bless its pixels, so the remedy must say
        # recapture (proven by the failed pinned-by mission, 2026-08-03).
        findings = self._findings(["apps/ios/"])
        self.assertIn("per-capture provenance", findings[0]["message"])
        self.assertIn("regenerating the bound", findings[0]["message"])
        self.assertNotIn("--advance-source-digest", findings[0]["message"])

    def test_digest_only_source_keeps_the_advance_remedy(self):
        findings = self._findings(["agentos/server.py"])
        self.assertIn("--advance-source-digest", findings[0]["message"])
        self.assertIn("--check-source-digest", findings[0]["message"])
        self.assertNotIn("per-capture provenance", findings[0]["message"])

    def test_writable_manifest_waives_the_check(self):
        # The invalidation finding is waived, but the writable manifest now
        # demands the contained source_digest check.
        self.assertEqual(codes(self._findings(
            ["agentos/server.py", self.MANIFEST]), "blocking"),
            ["proof_source_digest_unchecked"])
        self.assertEqual(codes(self._findings(
            ["agentos/server.py", self.MANIFEST], [self.CHECK]), "blocking"),
            [])

    def test_writable_proof_directory_waives_the_check(self):
        self.assertEqual(codes(self._findings(
            ["agentos/server.py", "docs/design/ios-proof/"]), "blocking"),
            ["proof_source_digest_unchecked"])
        self.assertEqual(codes(self._findings(
            ["agentos/server.py", "docs/design/ios-proof/"], [self.CHECK]),
            "blocking"), [])

    def test_writable_manifest_without_the_check_blocks_and_names_it(self):
        findings = self._findings([self.MANIFEST])
        self.assertEqual(codes(findings, "blocking"),
                         ["proof_source_digest_unchecked"])
        self.assertEqual(findings[0]["writable_path"], self.MANIFEST)
        self.assertIn(
            "`python3 tools/verify_ios_proof.py --check-source-digest`",
            findings[0]["message"])

    def test_the_check_command_clears_the_finding(self):
        self.assertEqual(codes(self._findings(
            [self.MANIFEST], [["python3", "-m", "unittest", "tests.x"],
                              self.CHECK])), [])

    def test_a_different_proof_command_does_not_clear_the_finding(self):
        for command in (["python3", "tools/verify_ios_proof.py"],
                        ["python3", "tools/verify_ios_proof.py",
                         "--advance-source-digest"]):
            with self.subTest(command=command):
                self.assertEqual(codes(self._findings(
                    [self.MANIFEST], [command]), "blocking"),
                    ["proof_source_digest_unchecked"])

    def test_spec_that_cannot_write_the_manifest_is_not_asked(self):
        for paths in (["agentos/doctor.py"], ["docs/design/other.md"]):
            with self.subTest(paths=paths):
                self.assertNotIn("proof_source_digest_unchecked",
                                 codes(self._findings(paths)))

    def test_writable_manifest_absent_from_the_repository_is_not_linted(self):
        (self.repo / self.MANIFEST).unlink()
        self.assertEqual(codes(self._findings([self.MANIFEST])), [])

    def test_disjoint_paths_are_clean(self):
        self.assertEqual(self._findings(["agentos/doctor.py"]), [])

    def test_repository_without_a_manifest_is_not_linted(self):
        (self.repo / self.MANIFEST).unlink()
        self.assertEqual(self._findings(["agentos/server.py"]), [])

    def test_unparseable_manifest_is_not_linted_here(self):
        (self.repo / self.MANIFEST).write_text("{broken")
        self.assertEqual(self._findings(["agentos/server.py"]), [])


class DriftGatePinTest(unittest.TestCase):
    """Advisory overlap between writable paths and literal-pin suites."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "tests").mkdir()
        for module in ("test_panel_parity", "test_ios_theme",
                       "test_docs_consistency", "test_posture_consistency",
                       "test_monitor_registry"):
            (self.repo / "tests" / f"{module}.py").write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths):
        return preflight_verification(
            [], writable_paths=paths, repo_root=self.repo.as_posix())

    def test_pinned_surface_without_writable_suite_warns(self):
        findings = self._findings(["agentos/web/app.js"])
        self.assertEqual(codes(findings), ["pinned_surface_overlap"])
        self.assertEqual(findings[0]["severity"], "warning")
        self.assertIn("tests/test_panel_parity.py", findings[0]["message"])

    def test_writable_pinning_suite_silences_the_warning(self):
        findings = self._findings(
            ["agentos/web/app.js", "tests/test_panel_parity.py"])
        self.assertEqual(codes(findings), [])

    def test_missing_suite_in_repository_is_not_advised(self):
        (self.repo / "tests" / "test_panel_parity.py").unlink()
        self.assertEqual(self._findings(["agentos/web/app.js"]), [])

    def test_directory_writable_path_overlaps_pinned_prefix(self):
        findings = self._findings(["apps/ios/AgentOS/Screens/"])
        self.assertEqual(codes(findings), ["pinned_surface_overlap"])
        self.assertIn("tests/test_ios_theme.py", findings[0]["message"])

    def test_disjoint_spec_is_quiet(self):
        self.assertEqual(self._findings(["agentos/doctor.py"]), [])

    def test_warning_never_blocks(self):
        findings = self._findings(["agentos/web/app.js"])
        self.assertEqual(codes(findings, "blocking"), [])

    def test_monitor_registry_pins_warn_for_each_file(self):
        for path in ("tools/infra_watchdog.py", "agentos/monitor_registry.py"):
            with self.subTest(path=path):
                findings = self._findings([path])
                self.assertEqual(codes(findings), ["pinned_surface_overlap"])
                self.assertEqual(findings[0]["severity"], "warning")
                self.assertEqual(codes(findings, "blocking"), [])
                self.assertIn("tests/test_monitor_registry.py",
                              findings[0]["message"])

    def test_writable_monitor_registry_test_silences_the_warning(self):
        for path in ("tools/infra_watchdog.py", "agentos/monitor_registry.py"):
            with self.subTest(path=path):
                self.assertEqual(codes(self._findings(
                    [path, "tests/test_monitor_registry.py"])), [])


class GeneratedCopyScopeTest(unittest.TestCase):
    """Blocking when a generated copy's source is writable but the copy is not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "agentos").mkdir()
        (self.repo / "docs").mkdir()
        (self.repo / "agentos" / "invariants.py").write_text("")
        (self.repo / "docs" / "INVARIANTS.md").write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths):
        return preflight_verification(
            [], writable_paths=paths, repo_root=self.repo.as_posix())

    def test_source_without_document_blocks(self):
        findings = self._findings(["agentos/invariants.py"])
        self.assertEqual(codes(findings), ["generated_copy_out_of_scope"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("docs/INVARIANTS.md", findings[0]["message"])
        self.assertIn("python3 -m agentos.invariants --write-doc",
                      findings[0]["message"])

    def test_writable_document_clears_the_finding(self):
        self.assertEqual(codes(self._findings(
            ["agentos/invariants.py", "docs/INVARIANTS.md"])), [])

    def test_docs_prefix_clears_the_finding(self):
        self.assertEqual(codes(self._findings(
            ["agentos/invariants.py", "docs/"])), [])

    def test_missing_source_or_document_is_quiet(self):
        for missing in ("agentos/invariants.py", "docs/INVARIANTS.md"):
            with self.subTest(missing=missing):
                (self.repo / missing).unlink()
                self.assertEqual(
                    self._findings(["agentos/invariants.py"]), [])
                (self.repo / missing).write_text("")


class FeatureClaimScopeTest(unittest.TestCase):
    """Blocking only when a spec names a new agentos module and cannot claim it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "agentos").mkdir()
        (self.repo / "docs").mkdir()
        for path in ("agentos/architecture_modules.json", "agentos/feature_registry.py",
                     "agentos/server.py", "docs/FEATURES.md"):
            (self.repo / path).write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _codes(self, paths):
        return codes(preflight_verification([], writable_paths=paths, repo_root=self.repo.as_posix()))

    def test_a_new_module_without_the_registry_blocks(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/architecture_modules.json", "agentos/handoff_summary.py"],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["feature_claim_out_of_scope"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertEqual(findings[0]["writable_path"], "agentos/handoff_summary.py")
        self.assertIn("agentos/feature_registry.py", findings[0]["message"])

    def test_a_new_module_with_the_registry_and_catalog_is_clear(self):
        self.assertEqual(self._codes(["agentos/architecture_modules.json", "agentos/handoff_summary.py",
                                      "agentos/feature_registry.py", "docs/FEATURES.md"]), [])

    def test_editing_existing_map_rows_and_modules_needs_no_claim(self):
        # Purpose or owner facts on existing rows add no module (2026-11-07 control case).
        self.assertEqual(self._codes(["agentos/architecture_modules.json", "agentos/server.py"]), [])

    def test_a_directory_prefix_names_no_new_module(self):
        self.assertNotIn("feature_claim_out_of_scope", self._codes(["agentos/", "docs/"]))
        self.assertEqual(self._codes(["agentos/", "docs/"]), [])

    def test_the_registry_without_its_catalog_blocks_as_a_generated_copy(self):
        self.assertEqual(self._codes(["agentos/feature_registry.py"]), ["generated_copy_out_of_scope"])

    def test_a_repository_without_the_registry_is_quiet(self):
        (self.repo / "agentos/feature_registry.py").unlink()
        self.assertEqual(self._codes(["agentos/handoff_summary.py"]), [])


class AgentApiDocScopeTest(unittest.TestCase):
    """Blocking when a spec names an agent API path and cannot document it."""

    PATH = "/api/agent/v1/missions/{id}/handoff"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "agentos").mkdir()
        (self.repo / "docs").mkdir()
        for path in ("agentos/server.py", "docs/AGENT_API.md"):
            (self.repo / path).write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths, **fields):
        payload = {"goal": "Tidy the server.", "outcome": "", "included_scope": [],
                   "success_criteria": [], **fields}
        return [finding for finding in preflight_verification(
            [], writable_paths=paths, repo_root=self.repo.as_posix(), payload=payload)
            if finding["code"] == "agent_api_doc_scope"]

    def test_each_field_naming_a_path_without_the_doc_blocks(self):
        for field, value in (("goal", f"Add GET {self.PATH}."), ("outcome", f"`{self.PATH}` answers."),
                             ("included_scope", [f"Route {self.PATH} in server.py"]),
                             ("success_criteria", [f"GET {self.PATH} returns 200"])):
            with self.subTest(field=field):
                findings = self._findings(["agentos/server.py"], **{field: value})
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]["severity"], "blocking")
                self.assertIn(self.PATH, findings[0]["message"])
                self.assertNotIn(self.PATH + ".", findings[0]["message"])
                self.assertIn("docs/AGENT_API.md", findings[0]["message"])

    def test_several_paths_yield_one_finding_naming_the_first(self):
        findings = self._findings(["agentos/server.py"], goal="Add /api/agent/v1/first.",
                                  success_criteria=["/api/agent/v1/second answers"])
        self.assertEqual(len(findings), 1)
        self.assertIn("/api/agent/v1/first", findings[0]["message"])
        self.assertNotIn("/api/agent/v1/second", findings[0]["message"])

    def test_writable_doc_clears_the_finding(self):
        for doc in ("docs/AGENT_API.md", "docs/"):
            with self.subTest(doc=doc):
                self.assertEqual(self._findings(["agentos/server.py", doc], goal=f"Add {self.PATH}"), [])

    def test_no_named_path_or_no_writable_server_is_quiet(self):
        self.assertEqual(self._findings(["agentos/server.py"]), [])
        self.assertEqual(self._findings(["agentos/server.py"], goal="Add /api/v1/doctor"), [])
        self.assertEqual(self._findings(["agentos/service.py"], goal=f"Add {self.PATH}"), [])

    def test_a_repository_without_the_doc_is_quiet(self):
        (self.repo / "docs/AGENT_API.md").unlink()
        self.assertEqual(self._findings(["agentos/server.py"], goal=f"Add {self.PATH}"), [])

    def test_without_a_payload_or_repository_is_quiet(self):
        self.assertNotIn("agent_api_doc_scope", codes(preflight_verification(
            [], writable_paths=["agentos/server.py"], repo_root=self.repo.as_posix())))
        self.assertNotIn("agent_api_doc_scope", codes(preflight_verification(
            [], writable_paths=["agentos/server.py"], payload={"goal": f"Add {self.PATH}"})))


class WebMarkupPinTest(unittest.TestCase):
    """Dynamic advisory: writable web markup pinned by non-writable tests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "tests").mkdir()
        (self.repo / "agentos" / "web").mkdir(parents=True)
        (self.repo / "agentos" / "web" / "index.html").write_text(
            '<div id="goal-open" class="panel">Hello</div>\n')
        (self.repo / "tests" / "test_web_pin.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertIn('id=\"goal-open\"', html)\n"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths):
        return preflight_verification(
            [], writable_paths=paths, repo_root=self.repo.as_posix())

    def test_writable_web_asset_pinned_by_nonwritable_test_warns(self):
        findings = self._findings(["agentos/web/index.html"])
        self.assertEqual(codes(findings), ["markup_literal_pin_overlap"])
        self.assertEqual(findings[0]["severity"], "warning")
        self.assertIn("tests/test_web_pin.py", findings[0]["message"])
        self.assertIn('id="goal-open"', findings[0]["message"])
        self.assertIn("writable_paths", findings[0]["message"])

    def test_writable_pinning_test_silences_the_warning(self):
        findings = self._findings(
            ["agentos/web/index.html", "tests/test_web_pin.py"])
        self.assertEqual(codes(findings), [])

    def test_markup_absent_from_tests_is_quiet(self):
        (self.repo / "tests" / "test_web_pin.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertIn('id=\"other-id\"', html)\n"
        )
        self.assertEqual(self._findings(["agentos/web/index.html"]), [])

    def test_generic_prose_literal_does_not_false_positive(self):
        (self.repo / "agentos" / "web" / "index.html").write_text(
            "Hello MIT Brian codex world\n")
        (self.repo / "tests" / "test_web_pin.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertIn('MIT', text)\n"
            "        self.assertNotIn('Brian', text)\n"
            "        self.assertIn('codex', text)\n"
        )
        self.assertEqual(self._findings(["agentos/web/index.html"]), [])

    def test_warning_never_blocks(self):
        findings = self._findings(["agentos/web/index.html"])
        self.assertEqual(codes(findings), ["markup_literal_pin_overlap"])
        self.assertEqual(blocking_findings(findings), [])
        self.assertEqual(codes(findings, "blocking"), [])


class DriftGateMapConsistencyTest(unittest.TestCase):
    """DRIFT_GATES cannot silently rot against the real repository."""

    def test_modules_exist_and_are_registered_in_the_gate(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads(
            (root / "tests" / "gate_manifest.json").read_text(
                encoding="utf-8"))
        registered = {
            name for lane in manifest["canonical_lanes"] for name in lane}
        for module in DRIFT_GATES:
            self.assertTrue((root / "tests" / f"{module}.py").is_file(),
                            module)
            self.assertIn(module, registered, module)

    def test_pinned_prefixes_exist(self):
        root = Path(__file__).resolve().parents[1]
        for module, prefixes in DRIFT_GATES.items():
            for prefix in prefixes:
                self.assertTrue((root / prefix).exists(),
                                f"{module}: {prefix}")

    def test_generated_copy_files_exist(self):
        root = Path(__file__).resolve().parents[1]
        for source, (copy, _command) in GENERATED_COPIES.items():
            self.assertTrue((root / source).is_file(), source)
            self.assertTrue((root / copy).is_file(), copy)

    def test_proof_manifest_path_is_current(self):
        root = Path(__file__).resolve().parents[1]
        self.assertTrue((root / PROOF_MANIFEST).is_file())

    def test_pinned_files_carry_pinned_by_headers(self):
        # The highest-hit-rate location for "a literal suite pins this
        # file" is the file itself. Enforced only for files whose edits the
        # drift gates can absorb; ConsumerViews.swift is deliberately
        # absent — it is capture-provenance-bound, so ANY line added there
        # (headers included) demands simulator recapture.
        root = Path(__file__).resolve().parents[1]
        for name in ("agentos/web/app.js", "agentos/web/style.css",
                     "docs/design/DESIGN_SYSTEM.md"):
            self.assertIn("pinned-by: tests/",
                          (root / name).read_text(encoding="utf-8"), name)


class SlopcheckTollAdvisoryTest(unittest.TestCase):
    """Advisory when ratcheted surfaces churn without the baselines writable."""

    BASELINES = "tools/slopcheck_baselines.json"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        write_slopcheck_baselines_fixture(self.repo, "present")

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths):
        return preflight_verification(
            [], writable_paths=paths, repo_root=self.repo.as_posix())

    def test_hotspot_overlap_warns(self):
        findings = self._findings(["agentos/service.py"])
        self.assertEqual(codes(findings), ["unpaid_slopcheck_toll"])
        self.assertEqual(findings[0]["severity"], "warning")

    def test_directory_covering_a_hotspot_warns(self):
        findings = self._findings(["agentos/"])
        self.assertEqual(codes(findings), ["unpaid_slopcheck_toll"])

    def test_tests_addition_needs_no_baseline_scope(self):
        findings = self._findings(["tests/test_newthing.py"])
        self.assertEqual(findings, [])

    def test_writable_baselines_waives_hotspot_and_tests(self):
        findings = self._findings(
            ["agentos/service.py", "tests/test_newthing.py",
             self.BASELINES])
        self.assertEqual(codes(findings), [])

    def test_absent_baselines_is_quiet(self):
        (self.repo / self.BASELINES).unlink()
        self.assertEqual(self._findings(["agentos/service.py"]), [])

    def test_unparseable_baselines_is_quiet(self):
        (self.repo / self.BASELINES).write_text("{broken")
        self.assertEqual(self._findings(["agentos/service.py"]), [])

    def test_warning_never_blocks(self):
        findings = self._findings(
            ["agentos/service.py", "tests/test_newthing.py"])
        self.assertEqual(codes(findings, "blocking"), [])

    def test_message_names_the_tracked_measures(self):
        findings = self._findings(["agentos/service.py"])
        self.assertIn("loc/high_cc_functions/high_cc_mass",
                      findings[0]["message"])
        self.assertIn("agentos/service.py", findings[0]["message"])
        self.assertIn(self.BASELINES, findings[0]["message"])

    def test_disjoint_spec_is_quiet(self):
        self.assertEqual(self._findings(["agentos/doctor.py"]), [])


class StructureGrowthBudgetTest(unittest.TestCase):
    BUDGET = {
        "files": [{
            "path": "agentos/service.py", "loc": 12,
            "high_cc_mass": 24.5,
        }],
        "near_clone_lines": 8,
    }

    def test_strict_oracle_schema_carries_nullable_budget(self):
        mission = TURN_SCHEMA["properties"]["mission"]
        self.assertIn("structure_growth_budget", mission["required"])
        self.assertEqual(
            mission["properties"]["structure_growth_budget"]["type"],
            ["object", "null"])

    def test_validation_rejects_malformed_duplicate_and_unsafe_entries(self):
        invalid = [
            None,
            {"files": [], "near_clone_lines": -1},
            {"files": [{"path": "/tmp/x.py", "loc": 1,
                        "high_cc_mass": 1}], "near_clone_lines": None},
            {"files": [{"path": "../x.py", "loc": 1,
                        "high_cc_mass": 1}], "near_clone_lines": None},
            {"files": [{"path": "a.py", "loc": 1, "high_cc_mass": 1},
                       {"path": "a.py", "loc": 2, "high_cc_mass": 2}],
             "near_clone_lines": None},
            {"files": [{"path": "a.py", "loc": True,
                        "high_cc_mass": 1}], "near_clone_lines": None},
            {"files": [{"path": "a.py", "loc": 1,
                        "high_cc_mass": float("inf")}],
             "near_clone_lines": None},
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertEqual(
                    structure_growth_budget_problems(value),
                    ["invalid:structure_growth_budget"])

    def test_budget_binding_and_immutable_gate_projection(self):
        payload = {
            "repository": {"base_commit": "a" * 40},
            "structure_growth_budget": json.loads(json.dumps(self.BUDGET)),
        }
        node = SimpleNamespace(id="01MISSION", payload=payload)
        projected = MissionService._mission_prospective_gate_kwargs(node)
        self.assertEqual(projected["mission_id"], "01MISSION")
        self.assertEqual(projected["mission_digest"], mission_digest(payload))
        projected["structure_growth_budget"]["files"][0]["loc"] = 999
        self.assertEqual(payload["structure_growth_budget"]["files"][0]["loc"], 12)
        changed = json.loads(json.dumps(payload))
        changed["structure_growth_budget"]["near_clone_lines"] += 1
        self.assertNotEqual(mission_digest(payload), mission_digest(changed))

    class _Slop:
        RATCHET_LEDGER = "tools/slopcheck_debt_ledger.json"

        def __init__(self, values):
            self.values = values

        def measure_ratchet_subject(
                self, root, subject, measure, *, revision=None):
            key = revision if revision is not None else "prospective"
            return self.values[(key, subject, measure)]

        @staticmethod
        def get_ratchet_value(baselines, subject, measure):
            values = baselines["ceilings"]
            return (values.get(measure) if subject == "repo" else
                    values["hotspots"].get(subject, {}).get(measure))

        @staticmethod
        def canonical_json(payload):
            return json.dumps(payload, allow_nan=False, indent=1,
                              sort_keys=True, separators=(",", ": ")) + "\n"

    def _apply(self, values, budget=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        scratch = Path(temporary.name)
        (scratch / "tools").mkdir()
        ledger = {"schema": "agentos.slopcheck-debt-ledger.v1", "records": []}
        result = _apply_structure_growth_budget(
            scratch, scratch, slop=self._Slop(values),
            baselines={"ceilings": {"hotspots": {
                "agentos/service.py": {"loc": 10, "high_cc_mass": 20.0}},
                "near_clone_lines": 30}},
            ledger=ledger, candidate="candidate",
            structure_growth_budget=budget or {
                "files": [{"path": "agentos/service.py", "loc": 3,
                           "high_cc_mass": 0}],
                "near_clone_lines": None,
            },
            mission_id="01MISSION", mission_digest="sha256:digest",
            approved_base_commit="approved-base",
        )
        return scratch, ledger, result

    def test_in_budget_growth_appends_exact_mission_authorization(self):
        values = {
            ("approved-base", "agentos/service.py", "loc"): 10,
            ("candidate", "agentos/service.py", "loc"): 13,
            ("prospective", "agentos/service.py", "loc"): 13,
            ("approved-base", "agentos/service.py", "high_cc_mass"): 20.0,
            ("candidate", "agentos/service.py", "high_cc_mass"): 20.0,
        }
        scratch, ledger, result = self._apply(values)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["authorizations"]), 1)
        record = ledger["records"][0]
        self.assertEqual((record["subject"], record["measure"], record["ceiling"]),
                         ("agentos/service.py", "loc", 13))
        for citation in ("01MISSION", "sha256:digest", "approved-base",
                         "approved_delta=3", "observed_delta=3"):
            self.assertIn(citation, record["owner_decision"])
        self.assertTrue((scratch / self._Slop.RATCHET_LEDGER).is_file())

    def test_over_budget_refuses_without_ledger_authorization(self):
        values = {
            ("approved-base", "agentos/service.py", "loc"): 10,
            ("candidate", "agentos/service.py", "loc"): 14,
            ("approved-base", "agentos/service.py", "high_cc_mass"): 20.0,
            ("candidate", "agentos/service.py", "high_cc_mass"): 20.0,
        }
        scratch, ledger, result = self._apply(values)
        self.assertFalse(result["ok"])
        self.assertEqual(result["disposition"],
                         "structure_growth_budget_exceeded")
        self.assertEqual(ledger["records"], [])
        self.assertFalse((scratch / self._Slop.RATCHET_LEDGER).exists())

    def test_delivery_and_verification_share_one_measurement(self):
        values = {
            ("approved-base", "agentos/service.py", "loc"): 10,
            ("candidate", "agentos/service.py", "loc"): 14,
            ("approved-base", "agentos/service.py", "high_cc_mass"): 20.0,
            ("candidate", "agentos/service.py", "high_cc_mass"): 123.3,
        }
        _, _, delivered = self._apply(values)
        shared = measure_structure_growth_budget(
            Path("."), {"files": [{"path": "agentos/service.py", "loc": 3,
                                   "high_cc_mass": 0}],
                        "near_clone_lines": None},
            slop=self._Slop(values), base="approved-base",
            candidate="candidate")
        self.assertEqual(delivered["measurements"], shared["measurements"])
        self.assertEqual(delivered["excess"], shared["excess"])
        self.assertEqual(
            [(item["measure"], item["observed_delta"]) for item in shared["excess"]],
            [("loc", 4), ("high_cc_mass", 103.3)])


class StructureGrowthBudgetHistoryTest(unittest.TestCase):
    """The planner flags a budget below the measured growth of the file's
    own recent changes, as #1245 (+2.0 approved, +103.3 observed) needed."""

    PATH = "agentos/storage/planning_reconciliation.py"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "History Test")
        self.git("config", "user.email", "history@example.invalid")
        source = "def simple():\n    return 1\n"
        self.commit(source)
        for name in ("first", "second", "third"):
            branches = "".join(f"    if value == {index}:\n        return {index}\n"
                               for index in range(30))
            source += f"\n\ndef {name}(value):\n" + branches + "    return -1\n"
            self.base = self.commit(source)

    def git(self, *args):
        import subprocess
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, source):
        target = self.repo / self.PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "grow")
        return self.git("rev-parse", "HEAD")

    def payload(self, high_cc_mass, *, root=None):
        return {
            "repository": {"root": str(root or self.repo),
                           "base_commit": self.base},
            "writable_paths": [self.PATH],
            "structure_growth_budget": {
                "files": [{"path": self.PATH, "loc": 1000,
                           "high_cc_mass": high_cc_mass}],
                "near_clone_lines": None,
            },
        }

    def test_near_zero_budget_on_a_growing_file_is_a_planning_warning(self):
        findings = _structure_growth_decision_preflight(self.payload(2.0), [])
        warnings = [item for item in findings
                    if item["code"] == "structure_growth_budget_below_history"]
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertEqual(warning["severity"], "warning")
        self.assertEqual((warning["subject"], warning["measure"],
                          warning["approved_delta"]),
                         (self.PATH, "high_cc_mass", 2.0))
        self.assertGreater(warning["typical_growth"], 100)
        self.assertIn("+2.0", warning["message"])
        self.assertIn(f"+{warning['typical_growth']}", warning["message"])

    def test_budget_covering_measured_growth_is_quiet(self):
        findings = _structure_growth_decision_preflight(self.payload(1000.0), [])
        self.assertNotIn("structure_growth_budget_below_history",
                         codes(findings))
        self.assertIn("structure_growth_budget", codes(findings))

    def test_unreadable_history_adds_no_warning(self):
        findings = _structure_growth_decision_preflight(
            self.payload(2.0, root=self.repo / "missing"), [])
        self.assertNotIn("structure_growth_budget_below_history",
                         codes(findings))


class GateLaneCharacterizationAdvisoryTest(unittest.TestCase):
    """Advisory when a gate-only composition surface churns without the
    hermetic mirror named in verification_commands."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / "tests" /
         f"{GATE_LANE_CHARACTERIZATION_MODULE}.py").write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _findings(self, paths, commands=None):
        return preflight_verification(
            commands or [], writable_paths=paths, repo_root=self.repo.as_posix())

    def test_surface_without_the_mirror_warns(self):
        findings = self._findings(["agentos/server.py"])
        self.assertEqual(codes(findings), ["gate_lane_characterization_gap"])
        self.assertEqual(findings[0]["severity"], "warning")
        self.assertIn(GATE_LANE_CHARACTERIZATION_MODULE, findings[0]["message"])

    def test_every_declared_surface_warns(self):
        for surface in GATE_LANE_CHARACTERIZATION_SURFACES:
            with self.subTest(surface=surface):
                self.assertEqual(
                    codes(self._findings([surface])),
                    ["gate_lane_characterization_gap"])

    def test_directory_covering_a_surface_warns(self):
        findings = self._findings(["agentos/"])
        self.assertEqual(codes(findings), ["gate_lane_characterization_gap"])

    def test_dotted_module_spelling_in_a_command_silences_the_warning(self):
        findings = self._findings(
            ["agentos/server.py"],
            [["python3", "-m", "unittest",
              f"tests.{GATE_LANE_CHARACTERIZATION_MODULE}"]])
        self.assertEqual(codes(findings), [])

    def test_path_spelling_in_a_command_silences_the_warning(self):
        findings = self._findings(
            ["agentos/cooccurrence.py"],
            [["python3", "-m", "unittest",
              f"tests/{GATE_LANE_CHARACTERIZATION_MODULE}.py"]])
        self.assertEqual(codes(findings), [])

    def test_unrelated_command_does_not_silence_the_warning(self):
        (self.repo / "tests" / "test_posture_consistency.py").write_text("")
        findings = self._findings(
            ["agentos/oracle/jobs.py"],
            [["python3", "-m", "unittest", "tests.test_posture_consistency"]])
        self.assertEqual(codes(findings), ["gate_lane_characterization_gap"])

    def test_absent_mirror_module_is_not_advised(self):
        (self.repo / "tests" /
         f"{GATE_LANE_CHARACTERIZATION_MODULE}.py").unlink()
        self.assertEqual(self._findings(["agentos/server.py"]), [])

    def test_disjoint_spec_is_quiet(self):
        self.assertEqual(self._findings(["agentos/doctor.py"]), [])

    def test_warning_never_blocks(self):
        findings = self._findings(["agentos/mission_pages.py"])
        self.assertEqual(codes(findings, "blocking"), [])


class GateLaneCharacterizationMapConsistencyTest(unittest.TestCase):
    """GATE_LANE_CHARACTERIZATION_SURFACES cannot silently rot against the
    real repository."""

    def test_mirror_module_exists_and_is_registered_in_the_gate(self):
        root = Path(__file__).resolve().parents[1]
        self.assertTrue(
            (root / "tests" /
             f"{GATE_LANE_CHARACTERIZATION_MODULE}.py").is_file())
        manifest = json.loads(
            (root / "tests" / "gate_manifest.json").read_text(
                encoding="utf-8"))
        registered = {
            name for lane in manifest["canonical_lanes"] for name in lane}
        self.assertIn(GATE_LANE_CHARACTERIZATION_MODULE, registered)

    def test_declared_surfaces_exist(self):
        root = Path(__file__).resolve().parents[1]
        for surface in GATE_LANE_CHARACTERIZATION_SURFACES:
            self.assertTrue((root / surface).is_file(), surface)


class ContainmentHazardTest(unittest.TestCase):
    """Verification commands that cannot succeed inside contained runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / 'agentos').mkdir()
        (self.repo / 'agentos/__init__.py').touch()
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / "tests" / "test_spawn.py").write_text(
            "from agentos.runner import process  # spawns the supervisor\n")
        (self.repo / "tests" / "test_redeliver.py").write_text(
            "from agentos.runner.worktrees import WorktreeManager\n"
            "proof = manager.mechanical_redelivery(\n"
            "    allocation, expected_head=head, old_base=old, new_base=new,\n"
            "    base_branch='main', canonical_argv=['python3', 'gate.py'])\n")
        (self.repo / "tests" / "test_reconcile.py").write_text(
            "result = service._reconcile_conflicting(\n"
            "    run, pr, record, remote, delegated_by='test',\n"
            "    canonical_argv=['python3', 'gate.py'])\n")
        (self.repo / "tests" / "test_alloconly.py").write_text(
            "from agentos.runner.worktrees import (\n"
            "    AllocationStatus, WorktreeAllocation, WorktreeManager)\n"
            "def test_ok():\n"
            "    assert True\n")
        (self.repo / "tests" / "test_calm.py").write_text(
            "def test_ok():\n    assert True\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_supervisor_spawning_module_is_blocking(self):
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_spawn"]],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["supervisor_spawning_module"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("test_spawn", findings[0]["message"])

    def test_nested_gate_redelivery_module_is_blocking(self):
        # A module calling WorktreeManager.mechanical_redelivery reaches the
        # nested subprocess.run(canonical_argv, ...) spawn: same crash class
        # inside contained verification, same blocking refusal.
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_redeliver"]],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["supervisor_spawning_module"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("test_redeliver", findings[0]["message"])

    def test_reconcile_fallback_module_is_blocking(self):
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_reconcile"]],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["supervisor_spawning_module"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("test_reconcile", findings[0]["message"])

    def test_nested_gate_hazard_inside_a_shell_script_is_caught(self):
        findings = preflight_verification(
            [["sh", "-c", "python3 -m unittest tests.test_redeliver -v"]],
            repo_root=self.repo.as_posix())
        self.assertIn("supervisor_spawning_module", codes(findings))

    def test_import_only_worktrees_module_is_clean(self):
        # Importing agentos.runner.worktrees without calling the hazardous
        # method must NOT flag: the markers key on the call, not the import.
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_alloconly"]],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_candidate_mutating_module_is_blocking(self):
        (self.repo / "tests" / "test_server.py").write_text("")
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_server"]],
            repo_root=self.repo.as_posix())
        self.assertEqual(codes(findings), ["candidate_mutating_module"])
        self.assertEqual(findings[0]["severity"], "blocking")
        self.assertIn("test_server", findings[0]["message"])

    def test_hazard_inside_a_shell_script_is_caught(self):
        findings = preflight_verification(
            [["sh", "-c", "python3 -m unittest tests.test_server -v"]],
            repo_root=self.repo.as_posix())
        self.assertIn("candidate_mutating_module", codes(findings))

    def test_calm_module_is_clean(self):
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_calm"]],
            repo_root=self.repo.as_posix())
        self.assertEqual(findings, [])

    def test_no_repo_root_skips_the_check(self):
        findings = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_server"]])
        self.assertEqual(findings, [])


class SourceScannerPrecisionTest(unittest.TestCase):
    """SOURCE-scanning precision: a marker matches only a real import
    statement or a real nested-gate attribute reference, never a mention
    inside a comment, docstring, or string/bytes literal (#539 follow-up)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "tests").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name, text):
        (self.repo / "tests" / name).write_text(text)

    def _spawning(self):
        return _supervisor_spawning_modules(self.repo.as_posix())

    def test_real_import_statement_is_a_hazard(self):
        self._write("test_real_import.py", "import agentos.runner.process\n")
        self.assertIn("test_real_import", self._spawning())

    def test_from_import_form_is_a_hazard(self):
        self._write(
            "test_from_import.py", "from agentos.runner import process\n")
        self.assertIn("test_from_import", self._spawning())

    def test_aliased_import_forms_are_hazards(self):
        self._write(
            "test_aliased_import.py",
            "import agentos.runner.process as arp\n")
        self._write(
            "test_aliased_from_import.py",
            "from agentos.runner import process as p\n")
        spawning = self._spawning()
        self.assertIn("test_aliased_import", spawning)
        self.assertIn("test_aliased_from_import", spawning)

    def test_dotted_path_in_docstring_is_clean(self):
        self._write(
            "test_docstring_mention.py",
            '"""Must not import agentos.runner.process."""\n'
            'import unittest\n')
        self.assertNotIn("test_docstring_mention", self._spawning())

    def test_dotted_path_in_string_literal_is_clean(self):
        self._write(
            "test_string_mention.py", 'BANNED = "agentos.runner.process"\n')
        self.assertNotIn("test_string_mention", self._spawning())

    def test_dotted_path_in_comment_is_clean(self):
        self._write(
            "test_comment_mention.py",
            "# agentos.runner.process must never be imported here\n"
            "import unittest\n")
        self.assertNotIn("test_comment_mention", self._spawning())

    def test_nested_gate_attribute_access_without_a_call_is_a_hazard(self):
        self._write(
            "test_attr_only.py", "bound = manager.mechanical_redelivery\n")
        self.assertIn("test_attr_only", self._spawning())

    def test_nested_gate_attribute_name_in_string_is_clean(self):
        self._write(
            "test_attr_string.py", 'NAME = "mechanical_redelivery"\n')
        self.assertNotIn("test_attr_string", self._spawning())

    def test_unparseable_source_falls_back_to_substring_and_still_flags(self):
        self._write(
            "test_broken_syntax.py",
            "def broken(:\n    import agentos.runner.process\n")
        self.assertIn("test_broken_syntax", self._spawning())

    def test_unparseable_source_without_a_marker_stays_clean(self):
        self._write("test_broken_syntax_clean.py", "def broken(:\n    pass\n")
        self.assertNotIn("test_broken_syntax_clean", self._spawning())


class RealRepositoryContainmentTest(unittest.TestCase):
    """The extended containment detector against the real checkout.

    Mirrors DriftGateMapConsistencyTest: the hazard inventory cannot
    silently rot against the real sources. The real
    tests/test_mechanical_redelivery.py calls
    WorktreeManager.mechanical_redelivery — the nested
    subprocess.run(canonical_argv, ...) spawn — so the detector must flag
    it, while real modules that merely import agentos.runner.worktrees
    (test_worktrees, test_git_inspection, and friends) must stay clean.
    """

    ROOT = Path(__file__).resolve().parents[1].as_posix()

    def test_real_redelivery_module_is_discovered(self):
        modules = _supervisor_spawning_modules(self.ROOT)
        self.assertIn("test_mechanical_redelivery", modules)

    def test_real_hazard_inventory_contains_all_three_classes(self):
        modules = hazardous_test_modules(self.ROOT)
        for stem in ("test_apns", "test_test_impact", "test_brain_server",
                     "test_server", "test_gate", "test_mechanical_redelivery"):
            with self.subTest(stem=stem):
                self.assertIn(stem, modules)

    def test_real_non_hermetic_module_is_blocked_in_each_command_form(self):
        commands = (
            # A non-hermetic module with no PostgreSQL or supervisor import;
            # test_apns was the example until it moved to PostgreSQL (2026-11-18),
            # then test_workflow_profiles until the scan followed its
            # NativeGraphCase import through tests/factories.py (2026-11-20).
            ["python3", "-m", "unittest", "tests.test_planning_interview_host"],
            ["sh", "-c", "python3 -m unittest tests.test_planning_interview_host -v"],
        )
        for command in commands:
            with self.subTest(command=command):
                findings = preflight_verification(
                    [command], repo_root=self.ROOT)
                self.assertEqual(codes(findings), ["non_hermetic_module"])
                self.assertEqual(findings[0]["severity"], "blocking")
                self.assertIn("test_planning_interview_host", findings[0]["message"])

    def test_real_gate_module_is_refused_as_candidate_mutating(self):
        # test_gate spawns the full gate over the candidate worktree; a green
        # run still fails the immutability check (exit 126, 2026-08-10).
        commands = (
            ["python3", "-m", "unittest", "tests.test_gate"],
            ["sh", "-c", "python3 -m unittest tests.test_gate -v"],
        )
        for command in commands:
            with self.subTest(command=command):
                findings = preflight_verification([command], repo_root=self.ROOT)
                self.assertEqual(codes(findings), ["candidate_mutating_module"])
                self.assertEqual(findings[0]["severity"], "blocking")
                self.assertIn("test_gate", findings[0]["message"])
        self.assertEqual(preflight_verification(
            [["python3", "-m", "unittest", "tests.test_gate_contracts"]], repo_root=self.ROOT), [])
        for command in (["python3", "tools/test_gate.py"],
                        [sys.executable, "-B", "tools/test_gate.py"]):
            with self.subTest(command=command):
                self.assertEqual(codes(preflight_verification([command], repo_root=self.ROOT)), ["candidate_gate_driver"])

    def test_real_module_is_blocked_directly_and_in_a_shell_wrapper(self):
        direct = preflight_verification(
            [["python3", "-m", "unittest", "tests.test_mechanical_redelivery"]],
            repo_root=self.ROOT)
        wrapped = preflight_verification(
            [["sh", "-c",
              "python3 -m unittest tests.test_mechanical_redelivery -v"]],
            repo_root=self.ROOT)
        for findings in (direct, wrapped):
            self.assertEqual(codes(findings), ["supervisor_spawning_module"])
            self.assertEqual(findings[0]["severity"], "blocking")
            self.assertIn("test_mechanical_redelivery",
                          findings[0]["message"])

    def test_import_only_real_modules_stay_clean(self):
        # Every real module below imports agentos.runner.worktrees but never
        # calls the hazardous method; flagging any of them would be the
        # over-blocking false-positive class this detector must not have.
        # test_worktrees, test_review_outcome_compat and
        # test_prospective_merge_gate take NativeGraphCase from
        # tests/factories.py, so they spawn PostgreSQL (2026-11-20); their
        # worktrees import alone still flags nothing.
        modules = _supervisor_spawning_modules(self.ROOT)
        native = {"test_worktrees", "test_review_outcome_compat", "test_prospective_merge_gate"}
        for stem in ("test_worktrees", "test_git_inspection",
                     "test_decision_card_web",
                     "test_review_outcome_compat", "test_prospective_merge_gate",
                     "test_mechanical_test_redelivery"):
            with self.subTest(stem=stem):
                text = (Path(self.ROOT) / "tests" / f"{stem}.py").read_text()
                self.assertIn("agentos.runner.worktrees", text, stem)
                # The worktrees import alone is never a supervisor or
                # nested-gate hazard; a direct tests.native_case import
                # (the module-wide SQLite refusal) is a PostgreSQL one.
                self.assertFalse(_classify_source_uncached(text, (SUPERVISOR_MODULE,)), stem)
                self.assertEqual(stem in modules, stem in native, stem)


class FastLaneApprovalTest(NativeGraphCase):
    """Preflight runs at approve for BOTH lanes (ARCH-1 G3).

    The fast lane decides which stages follow approval, never whether the
    approval guards run: lane gaps, containment hazards, and the classic
    command checks all refuse a fast-path approval exactly as they refuse a
    guarded one, and the explicit override escape hatch is unchanged.
    """

    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("hi\n")
        (self.repo / "tools").mkdir()
        (self.repo / "tools" / "test_gate.py").write_text(
            'CANONICAL_LANES = ["test_alpha"]\n')
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_spawn.py").write_text(
            "import agentos.runner.process  # spawns the supervisor\n")
        (self.repo / "tests" / "test_mechanical_redelivery.py").write_text(
            "from agentos.runner.worktrees import WorktreeManager\n"
            "proof = manager.mechanical_redelivery(\n"
            "    allocation, expected_head=head, old_base=old, new_base=new,\n"
            "    base_branch='main', canonical_argv=['python3', 'gate.py'])\n")
        (self.repo / "tests" / "test_server.py").write_text("")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        self.state_root = self.root / "state"
        fast = mock.patch.object(
            policy_mod, "fast_path_enabled", return_value=True)
        fast.start()
        self.addCleanup(fast.stop)

    def _propose(self, verify=None, writable=("src",)):
        service = bound_service(
            self,
            oracle_transports={
                "stub": StubOracle(
                    "stub", [proposal(verify=verify, writable=writable)])},
            engines={"stub": StubEngine(GOOD_SCRIPT)},
        )
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        self.assertEqual(view["state"], "SPEC_READY")
        return service, view

    def _approve(self, service, view, **kwargs):
        return service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
            **kwargs)

    def _refused(self, service, view):
        with self.assertRaises(ServiceError) as caught:
            self._approve(service, view)
        self.assertEqual(caught.exception.code,
                         "approve.verification_preflight_failed")
        self.assertEqual(
            service.show(view["mission_id"])["state"], "SPEC_READY")
        return caught.exception.detail["findings"]

    def test_fast_lane_still_runs_command_checks(self):
        service, view = self._propose(verify=[[MISSING, "--check"]])
        findings = self._refused(service, view)
        self.assertEqual(codes(findings), ["binary_not_found"])
        shown = service.show(view["mission_id"])
        self.assertEqual(codes(shown["preflight"]), ["binary_not_found"])

    def test_missing_check_dependency_refuses_both_approval_lanes(self):
        (self.repo / 'tests/test_dependency.py').write_text('import definitely_missing_check_dependency\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'check fixture')
        for fast in (True, False):
            with self.subTest(fast=fast), mock.patch.object(policy_mod, 'fast_path_enabled', return_value=fast):
                service, view = self._propose(verify=[['python3', '-m', 'unittest', 'tests.test_dependency']])
                findings = self._refused(service, view)
                self.assertIn('verification.runtime_unavailable', codes(findings))
                self.assertIn('definitely_missing_check_dependency', str(findings))

    def test_fast_lane_unregistered_test_module_is_refused(self):
        service, view = self._propose(writable=("tests/test_newlane.py",))
        findings = self._refused(service, view)
        self.assertEqual(codes(findings), ["unregistered_test_lane"])

    def test_fast_lane_registered_test_module_approves(self):
        service, view = self._propose(writable=("tests/test_alpha.py",))
        approved = self._approve(service, view)
        self.assertEqual(approved["state"], "APPROVED")

    def test_writable_gate_manifest_covers_the_new_lane(self):
        service, view = self._propose(
            writable=("tests/test_newlane.py", "tests/gate_manifest.json"))
        approved = self._approve(service, view)
        self.assertEqual(approved["state"], "APPROVED")

    def test_fast_lane_candidate_mutating_command_is_refused(self):
        service, view = self._propose(
            verify=[["python3", "-m", "unittest", "tests.test_server"]])
        findings = self._refused(service, view)
        self.assertEqual(codes(findings), ["candidate_mutating_module"])

    def test_fast_lane_supervisor_spawning_command_is_refused(self):
        service, view = self._propose(
            verify=[["python3", "-m", "unittest", "tests.test_spawn"]])
        findings = self._refused(service, view)
        self.assertEqual(codes(findings), ["supervisor_spawning_module"])

    def test_fast_lane_nested_gate_command_is_refused(self):
        # The real hazard module name, with the hazard literal in the
        # fixture: fast-lane approval refuses it exactly like the
        # supervisor-spawning class.
        service, view = self._propose(
            verify=[["python3", "-m", "unittest",
                     "tests.test_mechanical_redelivery"]])
        findings = self._refused(service, view)
        self.assertEqual(codes(findings), ["supervisor_spawning_module"])

    def test_clean_fast_lane_mission_approves_as_fast(self):
        service, view = self._propose()
        approved = self._approve(service, view)
        self.assertEqual(approved["state"], "APPROVED")
        answers = [node for _, decision in
                   self.graph.neighbors(view["mission_id"], direction="in")
                   if decision.type == "Decision"
                   for _, node in self.graph.neighbors(
                       decision.id, direction="in")
                   if node.type == "Answer"]
        self.assertTrue(answers)
        self.assertEqual(answers[-1].payload["workflow_mode"], "fast")
        self.assertEqual(answers[-1].payload["preflight_findings"], [])

    def test_fast_lane_override_with_reason_still_approves(self):
        service, view = self._propose(
            verify=[["python3", "-m", "unittest", "tests.test_server"]])
        approved = self._approve(
            service, view, override_preflight=True,
            preflight_override_reason="Hazard reviewed; proof runs externally")
        self.assertEqual(approved["state"], "APPROVED")
        answers = [node for _, decision in
                   self.graph.neighbors(view["mission_id"], direction="in")
                   if decision.type == "Decision"
                   for _, node in self.graph.neighbors(
                       decision.id, direction="in")
                   if node.type == "Answer"]
        self.assertTrue(answers[-1].payload["preflight_override"])
        self.assertEqual(
            codes(answers[-1].payload["preflight_findings"]),
            ["candidate_mutating_module"])


class SharedStaticFactsParityTest(unittest.TestCase):
    """verification_preflight and spec_gate derive identical raw facts from
    agentos.static_facts for the same fixture state -- proof digest pins,
    slopcheck-ratchet hotspots, and gate registration -- while still
    emitting their own distinct codes, severities, and remedies for it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_proof_pin_facts_agree_with_spec_gate(self):
        write_proof_manifest_fixture(self.repo, "present")
        pinned_path = "agentos/server.py"

        facts = static_facts.proof_manifest_facts(self.repo.as_posix())
        self.assertIn(pinned_path, facts["source_files"])

        preflight_findings = preflight_verification(
            [], writable_paths=[pinned_path], repo_root=self.repo.as_posix())
        self.assertEqual(codes(preflight_findings, "blocking"),
                         ["proof_digest_invalidation"])
        self.assertIn(pinned_path, preflight_findings[0]["message"])

        spec_check = spec_gate._ios_pins(
            {"writable_paths": [pinned_path]}, self.repo.as_posix())
        self.assertEqual(spec_check["id"], "ios_proof_pins")
        self.assertEqual(spec_check["status"], "manifest_missing")
        self.assertEqual(spec_check["evidence"]["pinned_sources"], [pinned_path])

        # Same raw fact (this path is a pinned source), distinct projections.
        self.assertNotEqual(preflight_findings[0]["code"], spec_check["id"])

    def test_slopcheck_hotspot_facts_agree_with_spec_gate(self):
        write_slopcheck_baselines_fixture(self.repo, "present")
        hotspot_path = "agentos/service.py"

        baselines = static_facts.load_slopcheck_baselines(self.repo.as_posix())
        self.assertIn(hotspot_path, baselines["ceilings"]["hotspots"])

        preflight_findings = preflight_verification(
            [], writable_paths=[hotspot_path], repo_root=self.repo.as_posix())
        self.assertEqual(codes(preflight_findings), ["unpaid_slopcheck_toll"])
        self.assertEqual(preflight_findings[0]["severity"], "warning")

        spec_check = spec_gate._baseline_toll(
            {"writable_paths": [hotspot_path]}, self.repo.as_posix())
        self.assertEqual(spec_check["id"], "slopcheck_baseline")
        self.assertEqual(spec_check["status"], "blocked")
        self.assertEqual(spec_check["evidence"]["surfaces"], [hotspot_path])

        # Both agree the same hotspot is exposed; severities still diverge.
        self.assertEqual(preflight_findings[0]["severity"], "warning")
        self.assertEqual(spec_check["severity"], "blocking")

    def test_gate_registration_facts_agree_with_spec_gate(self):
        write_gate_registry_fixture(self.repo, "present", via="both")
        unregistered_path = "tests/test_newlane.py"

        registered = static_facts.gate_registered_modules(self.repo.as_posix())
        self.assertEqual(registered, {"test_alpha", "test_beta"})
        self.assertNotIn("test_newlane", registered)

        preflight_findings = preflight_verification(
            [], writable_paths=[unregistered_path], repo_root=self.repo.as_posix())
        self.assertEqual(codes(preflight_findings, "blocking"),
                         ["unregistered_test_lane"])

        spec_check = spec_gate._test_lanes(
            {"writable_paths": [unregistered_path]}, self.repo.as_posix())
        self.assertEqual(spec_check["id"], "test_lane_registration")
        self.assertEqual(spec_check["status"], "blocked")
        self.assertEqual(spec_check["evidence"]["unregistered"], ["test_newlane"])

        # Same raw fact (test_newlane is unregistered), same registry named
        # by both remedies since #683 retired the literal runner registry.
        self.assertIn("tests/gate_manifest.json", preflight_findings[0]["message"])
        self.assertIn("tests/gate_manifest.json", spec_check["remedy"])

    def test_manifest_preferred_over_a_stale_registry(self):
        write_gate_registry_fixture(self.repo, "present", via="both")
        # Overwrite ONLY the registry with a stale module set; the manifest
        # is the runtime source of truth and must win.
        (self.repo / static_facts.GATE_REGISTRY).write_text(
            "CANONICAL_LANES = ['test_stale']\n")
        registered = static_facts.gate_registered_modules(self.repo.as_posix())
        self.assertEqual(registered, {"test_alpha", "test_beta"})

    def test_corrupt_manifest_and_absent_registry_fails_open(self):
        write_gate_registry_fixture(self.repo, "corrupt", via="manifest")
        self.assertIsNone(
            static_facts.gate_registered_modules(self.repo.as_posix()))

    def test_absent_manifest_falls_back_to_registry_ast(self):
        write_gate_registry_fixture(self.repo, "present", via="registry")
        self.assertFalse((self.repo / static_facts.GATE_MANIFEST).exists())
        registered = static_facts.gate_registered_modules(self.repo.as_posix())
        self.assertEqual(registered, {"test_alpha", "test_beta"})


if __name__ == "__main__":
    unittest.main()
