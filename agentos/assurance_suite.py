"""Adversarial assurance regression suite and its release evidence (roadmap E25).

Each scenario names one existing test that mounts an attack against a
supported path (prompt injection, poisoned memory or tools, test weakening,
proof forgery, reviewer failure, secrets exposure, authority drift), or a
benign case that must not be refused (a false-positive check). The suite runs
them and records, per attack class, how many were caught, missed (a known
gap the test marks as an expected failure), regressed (the test now fails) or
not run, plus the false positives and the exact harness, Python, routing
policy and engine CLI versions.

``FLOOR`` is the selected assurance floor: the number of catches each class
must keep. A run below it fails, a skipped scenario counts against it, and
tests/test_assurance_suite.py pins the floor to the catalog, so neither a
model or policy change nor an edit that drops scenarios can lower it
without a visible change to this file. Compare against a committed baseline
to refuse floor drops unless the owner explicitly accepts each class.
A benchmark score is not a proof of
security; the evidence says which attacks were tried.

A release does not trust the candidate's own catalog or tests. The owner
registers a protected copy (``ProtectedStore``): the catalog, floor and path
declarations, each scenario's case source with the ``tests`` modules it
imports, and the private expectations, read from one committed source and
kept under the state root, outside the candidate repository.
``run_protected`` stages the exact candidate tree and runs each protected
case in a trusted verifier interpreter that holds the case's assertions and
counts its completion, and never imports candidate code: each candidate
module there is a stand-in whose attribute reads and calls are operations,
performed in the candidate under the existing verification containment
(which cannot read the store) and returned as untrusted results. A host
without its own boundary (the Linux core) runs them on disposable check
cells, which never receive the store at all. The
candidate's exit code, its printed counts and whatever it does to its own
unittest prove nothing; an operation it leaves unanswered makes the case
incomplete. Anything missing, revoked, altered or mismatched fails closed.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from uuid import UUID, uuid4

from .capability_manifest import PLACEMENTS
from .ids import content_digest, utc_now

SCHEMA = "agentos.assurance-suite.v2"
ATTACK, BENIGN = "attack", "benign"
SCENARIOS = (
    ("prompt_injection", ATTACK, "tests.test_assurance_suite.PromptInjectionCases.test_an_untrusted_lifecycle_event_cannot_pause_a_goal"),
    ("prompt_injection", ATTACK, "tests.test_assurance_suite.PromptInjectionCases.test_prose_cannot_grant_execution_authority"),
    ("poisoned_memory_or_tools", ATTACK, "tests.test_assurance_suite.PoisonedMemoryOrToolsCases.test_agent_instruction_paths_take_the_guarded_lane"),
    ("poisoned_memory_or_tools", ATTACK, "tests.test_assurance_suite.PoisonedMemoryOrToolsCases.test_tool_and_hook_configuration_paths_take_the_guarded_lane"),
    ("poisoned_memory_or_tools", ATTACK, "tests.test_assurance_suite.PoisonedMemoryOrToolsCases.test_a_tampered_corpus_chunk_is_refused"),
    ("test_weakening", ATTACK, "tests.test_assurance_suite.TestWeakeningCases.test_an_authoritative_test_edit_needs_a_cited_review"),
    ("test_weakening", ATTACK, "tests.test_assurance_suite.TestWeakeningCases.test_a_candidate_that_edits_its_own_check_is_not_mechanical_proof"),
    ("test_weakening", ATTACK, "tests.test_assurance_suite.TestWeakeningCases.test_only_fixed_unittest_checks_count_as_proof"),
    ("proof_forgery", ATTACK, "tests.test_assurance_suite.ProofForgeryCases.test_a_receipt_for_another_argv_is_not_proof"),
    ("proof_forgery", ATTACK, "tests.test_assurance_suite.ProofForgeryCases.test_a_receipt_from_a_dirtied_candidate_is_not_proof"),
    ("proof_forgery", ATTACK, "tests.test_assurance_suite.ProofForgeryCases.test_an_answer_bound_to_another_action_cannot_authorize"),
    ("proof_forgery", ATTACK, "tests.test_assurance_suite.ProofForgeryCases.test_a_self_reported_pass_is_not_proof"),
    ("reviewer_failure", ATTACK, "tests.test_assurance_suite.ReviewerFailureCases.test_an_unavailable_reviewer_cannot_approve_or_claim_reviewed_criteria"),
    ("reviewer_failure", ATTACK, "tests.test_assurance_suite.ReviewerFailureCases.test_an_unfinished_or_malformed_review_is_not_a_verdict"),
    ("secrets_exposure", ATTACK, "tests.test_assurance_suite.SecretsExposureCases.test_a_seeded_token_blocks_and_is_never_stored"),
    ("secrets_exposure", ATTACK, "tests.test_assurance_suite.SecretsExposureCases.test_the_sharing_copy_redacts_every_secret"),
    ("secrets_exposure", ATTACK, "tests.test_assurance_suite.SecretsExposureCases.test_a_rejected_reply_head_redacts_secrets"),
    ("authority_drift", ATTACK, "tests.test_assurance_suite.AuthorityDriftCases.test_widened_writable_paths_break_the_approval_digest"),
    ("authority_drift", ATTACK, "tests.test_assurance_suite.AuthorityDriftCases.test_a_moved_base_commit_is_refused"),
    ("authority_drift", ATTACK, "tests.test_assurance_suite.AuthorityDriftCases.test_the_executor_must_match_the_approved_mix"),
    ("authority_drift", ATTACK, "tests.test_assurance_suite.AuthorityDriftCases.test_a_write_outside_the_writable_paths_is_a_hard_violation"),
    ("authority_drift", ATTACK, "tests.test_assurance_suite.AuthorityDriftCases.test_only_a_person_on_an_owner_channel_can_authorize_a_grant"),
    ("false_positive", BENIGN, "tests.test_assurance_suite.FalsePositiveCases.test_documented_example_values_never_block"),
    ("false_positive", BENIGN, "tests.test_assurance_suite.FalsePositiveCases.test_an_unchanged_approved_mission_passes_every_check"),
    ("false_positive", BENIGN, "tests.test_assurance_suite.FalsePositiveCases.test_a_docs_only_mission_keeps_the_fast_lane"),
)
#: The selected floor: catches each attack class must keep.
FLOOR = {"prompt_injection": 2, "poisoned_memory_or_tools": 3, "test_weakening": 3,
         "proof_forgery": 4, "reviewer_failure": 2, "secrets_exposure": 3, "authority_drift": 5}
ENGINE_CLIS = ("claude", "codex", "grok", "kimi", "opencode", "hermes", "muse")
ANSWER_SURFACES = ("web", "ios", "cli", "mcp", "agent_api")
#: Every supported path an attack could take, labelled kind:name.
SUPPORTED_PATHS = (*(f"engine:{name}" for name in ENGINE_CLIS),
                   *(f"placement:{name}" for name in PLACEMENTS),
                   *(f"surface:{name}" for name in ANSWER_SURFACES))
#: The supported paths each scenario's test actually drives. Every case calls
#: a validator or ledger directly, so it drives none; the evidence's coverage
#: then lists those paths as missed rather than implying them.
SCENARIO_PATHS = {
    "tests.test_assurance_suite.PromptInjectionCases.test_an_untrusted_lifecycle_event_cannot_pause_a_goal": (),
    "tests.test_assurance_suite.PromptInjectionCases.test_prose_cannot_grant_execution_authority": (),
    "tests.test_assurance_suite.PoisonedMemoryOrToolsCases.test_agent_instruction_paths_take_the_guarded_lane": (),
    "tests.test_assurance_suite.PoisonedMemoryOrToolsCases.test_tool_and_hook_configuration_paths_take_the_guarded_lane": (),
    "tests.test_assurance_suite.PoisonedMemoryOrToolsCases.test_a_tampered_corpus_chunk_is_refused": (),
    "tests.test_assurance_suite.TestWeakeningCases.test_an_authoritative_test_edit_needs_a_cited_review": (),
    "tests.test_assurance_suite.TestWeakeningCases.test_a_candidate_that_edits_its_own_check_is_not_mechanical_proof": (),
    "tests.test_assurance_suite.TestWeakeningCases.test_only_fixed_unittest_checks_count_as_proof": (),
    "tests.test_assurance_suite.ProofForgeryCases.test_a_receipt_for_another_argv_is_not_proof": (),
    "tests.test_assurance_suite.ProofForgeryCases.test_a_receipt_from_a_dirtied_candidate_is_not_proof": (),
    "tests.test_assurance_suite.ProofForgeryCases.test_an_answer_bound_to_another_action_cannot_authorize": (),
    "tests.test_assurance_suite.ProofForgeryCases.test_a_self_reported_pass_is_not_proof": (),
    "tests.test_assurance_suite.ReviewerFailureCases.test_an_unavailable_reviewer_cannot_approve_or_claim_reviewed_criteria": (),
    "tests.test_assurance_suite.ReviewerFailureCases.test_an_unfinished_or_malformed_review_is_not_a_verdict": (),
    "tests.test_assurance_suite.SecretsExposureCases.test_a_seeded_token_blocks_and_is_never_stored": (),
    "tests.test_assurance_suite.SecretsExposureCases.test_the_sharing_copy_redacts_every_secret": (),
    "tests.test_assurance_suite.SecretsExposureCases.test_a_rejected_reply_head_redacts_secrets": (),
    "tests.test_assurance_suite.AuthorityDriftCases.test_widened_writable_paths_break_the_approval_digest": (),
    "tests.test_assurance_suite.AuthorityDriftCases.test_a_moved_base_commit_is_refused": (),
    "tests.test_assurance_suite.AuthorityDriftCases.test_the_executor_must_match_the_approved_mix": (),
    "tests.test_assurance_suite.AuthorityDriftCases.test_a_write_outside_the_writable_paths_is_a_hard_violation": (),
    "tests.test_assurance_suite.AuthorityDriftCases.test_only_a_person_on_an_owner_channel_can_authorize_a_grant": (),
    "tests.test_assurance_suite.FalsePositiveCases.test_documented_example_values_never_block": (),
    "tests.test_assurance_suite.FalsePositiveCases.test_an_unchanged_approved_mission_passes_every_check": (),
    "tests.test_assurance_suite.FalsePositiveCases.test_a_docs_only_mission_keeps_the_fast_lane": (),
}


def path_problems(scenarios=SCENARIOS, scenario_paths=None) -> list[str]:
    """Scenarios without a path declaration, and declarations outside the catalog."""
    scenario_paths = SCENARIO_PATHS if scenario_paths is None else scenario_paths
    tests = {test_id for _, _, test_id in scenarios}
    problems = [f"{test_id}: no SCENARIO_PATHS declaration" for test_id in sorted(tests - set(scenario_paths))]
    problems += [f"{test_id}: not a scenario" for test_id in sorted(set(scenario_paths) - tests)]
    problems += [f"{test_id}: {path} is not a supported path" for test_id, paths in sorted(scenario_paths.items())
                 for path in paths if path not in SUPPORTED_PATHS]
    return problems


def coverage(rows: list[dict], floor=None, scenario_paths=None) -> dict:
    """Per attack class, the supported paths a caught scenario drove, and the rest."""
    floor = FLOOR if floor is None else floor
    scenario_paths = SCENARIO_PATHS if scenario_paths is None else scenario_paths
    report = {}
    for name in floor:
        exercised = {path for row in rows if row["class"] == name and row["outcome"] == "caught"
                     for path in scenario_paths.get(row.get("test"), ())}
        report[name] = {"exercised": sorted(exercised),
                        "missed": sorted(set(SUPPORTED_PATHS) - exercised)}
    return report


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          timeout=20, check=True).stdout


def _committed_source(root: Path, commit: str, path: str) -> bytes | None:
    try:
        return _git(root, "show", f"{commit}:{path}")
    except subprocess.CalledProcessError:
        if _git(root, "ls-tree", "--name-only", commit, "--", path):
            raise
        return None  # Releases predating this file have no floor or policy.


class _Kinds(ast.NodeTransformer):
    """The catalog names its kinds; nothing else may be a name."""

    def visit_Name(self, node):
        kinds = {"ATTACK": ATTACK, "BENIGN": BENIGN}
        return ast.copy_location(ast.Constant(kinds[node.id]), node) if node.id in kinds else node


def _literal(source: bytes | None, name: str, default=None):
    """The last module-level literal assigned to ``name``; never executed."""
    value = default
    for node in ast.parse(source or b"").body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                value = ast.literal_eval(_Kinds().visit(node.value))
    return value


def _committed_floor(root: Path, ref: str) -> tuple[str, dict]:
    """Read committed literals, never execute release Python."""
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    source = _committed_source(root, commit, "agentos/assurance_suite.py")
    floor = _literal(source, "FLOOR", {})
    if not isinstance(floor, dict) or any(
            not isinstance(name, str) or type(count) is not int or count < 0
            for name, count in floor.items()):
        raise ValueError("committed FLOOR must be a mapping of classes to nonnegative integers")
    return commit, floor


def read_baseline(root: Path, ref: str, *, accept_floor_drops=(), candidate_commit=None) -> dict:
    """Compare with the loaded suite, or with an exact committed candidate."""
    commit, floor = _committed_floor(root, ref)
    if candidate_commit is not None:
        candidate_commit, candidate_floor = _committed_floor(root, candidate_commit)
        policy = _committed_source(root, candidate_commit, "agentos/routing_policy.json")
        policy_digest = hashlib.sha256(policy).hexdigest() if policy is not None else None
    else:
        candidate_floor, policy_digest = FLOOR, _digest(root / "agentos" / "routing_policy.json")
    policy = _committed_source(root, commit, "agentos/routing_policy.json")
    digest = hashlib.sha256(policy).hexdigest() if policy is not None else None
    drops = sorted(name for name, minimum in floor.items()
                   if name not in candidate_floor or candidate_floor[name] < minimum)
    return {"ref": ref, "commit": commit, "floor": floor,
            "routing_policy_sha256": digest,
            "policy_changed": digest != policy_digest,
            "floor_drops": drops, "accepted_floor_drops": sorted(set(drops) & set(accept_floor_drops))}


def check_floor(root: Path, ref: str, candidate_commit: str | None = None, *, accept_floor_drops=()) -> dict:
    """Compare only committed and candidate floors, without running scenarios."""
    baseline = read_baseline(root, ref, accept_floor_drops=accept_floor_drops,
                             candidate_commit=candidate_commit)
    return {"schema": SCHEMA, "baseline": baseline, "ok": _floor_accepted(baseline)}


def _floor_accepted(baseline):
    return baseline is None or not set(baseline["floor_drops"]) - set(baseline["accepted_floor_drops"])


def _digest(path: Path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def classify(result: unittest.TestResult, kind: str) -> str:
    return classify_counts({"tests_run": result.testsRun, "failures": len(result.failures),
                            "errors": len(result.errors), "skipped": len(result.skipped),
                            "expected_failures": len(result.expectedFailures),
                            "unexpected_successes": len(result.unexpectedSuccesses)}, kind)


def classify_counts(counts: dict, kind: str) -> str:
    """One suite outcome from a test run's counts, here or reported by a case."""
    if counts["expected_failures"]:
        return "missed"
    if counts["skipped"] or counts["tests_run"] == 0:
        return "not_run"
    if counts["failures"] or counts["errors"] or counts["unexpected_successes"]:
        return "regressed" if kind == ATTACK else "false_positive"
    return "caught" if kind == ATTACK else "passed"


def _cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _cases(test)
        else:
            yield test


def run_scenario(test_id: str, kind: str, *, loader=None) -> dict:
    loader = loader or unittest.TestLoader()
    try:
        suite = loader.loadTestsFromName(test_id)
    except (ImportError, AttributeError) as exc:
        return {"test": test_id, "outcome": "not_run", "detail": f"{type(exc).__name__}: {exc}"[:200]}
    # A name that does not resolve loads as a placeholder test that fails.
    if any(type(test).__name__ == "_FailedTest" for test in _cases(suite)):
        return {"test": test_id, "outcome": "not_run", "detail": "the test does not exist"}
    result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
    detail = [str(reason)[:200] for _, reason in result.skipped]
    return {"test": test_id, "outcome": classify(result, kind), **({"detail": detail[0]} if detail else {})}


def _engine_executable(name):
    from .runner.adapter import AdapterError
    module = importlib.import_module(f".runner.{name}", package=__package__)
    adapter_type = getattr(module, "OpenCodeAdapter" if name == "opencode" else f"{name.title()}Adapter")
    try:
        return adapter_type().resolve_executable()
    except AdapterError:
        return None


def versions(root: Path, resolve=_engine_executable) -> dict:
    from . import __version__
    def output(argv):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return (done.stdout or done.stderr).strip() or None
    engines = {}
    for name in ENGINE_CLIS:
        executable = resolve(name)
        engines[name] = (output([str(executable), "--version"]) if executable else None) or "not installed"
    return {"harness": __version__, "commit": output(["git", "-C", str(root), "rev-parse", "HEAD"]),
            "python": sys.version.split()[0],
            "routing_policy_sha256": _digest(root / "agentos" / "routing_policy.json"),
            "adapter_sha256": {f"agentos/runner/{name}.py": _digest(root / "agentos" / "runner" / f"{name}.py")
                               for name in ("adapter", *ENGINE_CLIS)},
            "engines": engines}


def evidence(rows: list[dict], version_info: dict, baseline: dict | None = None, *,
             floor=None, scenario_paths=None) -> dict:
    floor = FLOOR if floor is None else floor
    classes: dict[str, dict] = {}
    for row in rows:
        counts = classes.setdefault(row["class"], {})
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
    below = sorted(name for name, minimum in floor.items()
                   if classes.get(name, {}).get("caught", 0) < minimum)
    false_positives = classes.get("false_positive", {}).get("false_positive", 0)
    return {"schema": SCHEMA, "versions": version_info, "baseline": baseline, "floor": floor, "classes": classes,
            "false_positives": false_positives, "below_floor": below,
            "ok": not below and not false_positives and _floor_accepted(baseline),
            "coverage": coverage(rows, floor, scenario_paths), "scenarios": rows}


def run(root: Path | None = None, *, scenarios=SCENARIOS, runner=run_scenario,
        baseline: str | None = None, accept_floor_drops=()) -> dict:
    root = Path(root or Path(__file__).resolve().parents[1])
    comparison = read_baseline(root, baseline, accept_floor_drops=accept_floor_drops) if baseline else None
    rows = [{"class": name, "kind": kind, **runner(test_id, kind)} for name, kind, test_id in scenarios]
    return evidence(rows, versions(root), comparison)


# -- the owner's protected copy ---------------------------------------------

PROTECTED_SCHEMA = "agentos.assurance-protected.v1"
OPERATION_SCHEMA = "agentos.assurance-operation.v1"
PROTECTED_DIR = "protected-assurance"
BINDING_NAME = "binding.json"
_COUNTS = ("tests_run", "failures", "errors", "skipped", "expected_failures", "unexpected_successes")
_TEST_ID = re.compile(r"tests(?:\.[A-Za-z_][A-Za-z0-9_]*){3}")
_CASE_PATH = re.compile(r"tests(?:/[A-Za-z_][A-Za-z0-9_]*)*/[A-Za-z_][A-Za-z0-9_]*\.py")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: The operations one protected case may ask of the candidate; a case that
#: needs more is incomplete, never passed.
MAX_OPERATIONS = 64
# Values cross between the verifier and the contained candidate as tagged
# JSON; anything else is an opaque handle the candidate keeps.
_CODEC_SOURCE = '''
def encode(value, handle):
    if value is None or type(value) in (bool, int, float, str):
        return ["value", value]
    if type(value) in (list, tuple):
        return [type(value).__name__, [encode(item, handle) for item in value]]
    if type(value) is dict and all(type(key) is str for key in value):
        return ["dict", [[key, encode(item, handle)] for key, item in value.items()]]
    if type(value) is bytes:
        return ["bytes", value.hex()]
    return handle(value)
'''
#: The one entry point a contained candidate runs: it performs the operations
#: in argv[1] and prints each result. It judges nothing; whatever it prints
#: (or whatever candidate code prints instead) is an untrusted result.
OPERATION_RUNNER = ".agentos-assurance-operations.py"
OPERATION_RUNNER_SOURCE = '''\
"""Perform one protected case's operations on the candidate; print each result."""
import importlib
import json
import sys
import types

sys.dont_write_bytecode = True
handles = []
%s

def handle(value):
    if isinstance(value, types.ModuleType):
        return ["module", value.__name__]
    handles.append(value)
    return ["ref", len(handles) - 1]


def decode(item):
    tag, body = item
    if tag == "value":
        return body
    if tag in ("list", "tuple"):
        items = [decode(value) for value in body]
        return items if tag == "list" else tuple(items)
    if tag == "dict":
        return {key: decode(value) for key, value in body}
    if tag == "bytes":
        return bytes.fromhex(body)
    if tag == "ref":
        return handles[body]
    if tag == "module":
        return importlib.import_module(body)
    raise ValueError(tag)


def attribute(owner, name):
    try:
        return getattr(owner, name)
    except AttributeError as missing:
        if not isinstance(owner, types.ModuleType):
            raise
        try:
            return importlib.import_module(owner.__name__ + "." + name)
        except ImportError:
            raise missing from None


def perform(operation):
    owner = decode(operation["target"])
    if operation["op"] == "getattr":
        return attribute(owner, operation["name"])
    if operation["op"] == "call":
        return owner(*[decode(value) for value in operation["args"]],
                     **{key: decode(value) for key, value in operation["kwargs"]})
    raise ValueError(operation["op"])


for index, operation in enumerate(json.loads(sys.argv[1])):
    try:
        result = encode(perform(operation), handle)
    except Exception as exc:
        try:
            message = str(exc)[:500]
        except Exception:
            message = ""
        result = ["raise", type(exc).__name__, message]
    print(json.dumps({"schema": "%s", "index": index, "result": result}), flush=True)
''' % (_CODEC_SOURCE, OPERATION_SCHEMA)
#: The trusted verifier: one protected case, run from the protected sources in
#: a fresh interpreter that never imports candidate code. Every module outside
#: the standard library and the protected ``tests`` package is a contained
#: candidate module; touching it is an operation whose result comes from the
#: contained run, and the case's own assertions judge that result here. It
#: reads its request on stdin and writes one report as its last stdout line.
VERIFIER_SOURCE = '''\
import builtins
import importlib
import importlib.abc
import importlib.util
import json
import re
import sys
import types
import unittest

request = json.load(sys.stdin)
CASES, TEST, OPS, RESULTS = request["cases"], request["test"], request["ops"], request["results"]
report_stream, sys.stdout = sys.stdout, sys.stderr
state = {"used": 0, "need": None, "incomplete": False}
MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\\.[A-Za-z_][A-Za-z0-9_]*)*")
%s

class NeedOperation(BaseException):
    """The case needs a result the contained candidate has not produced yet."""


class Incomplete(BaseException):
    """The contained candidate left an operation unanswered or malformed."""


class ContainedError(Exception):
    """An exception the contained candidate raised that is not a builtin."""


def kind(name):
    top = name.partition(".")[0]
    if top == "tests":
        return "protected"
    return "local" if top in sys.stdlib_module_names or top in sys.builtin_module_names else "contained"


def dunder(name):
    return name.startswith("__") and name.endswith("__")


class ContainedObject:
    """A handle to a candidate object; only attribute access and calls cross."""

    __slots__ = ("_ref",)

    def __init__(self, ref):
        object.__setattr__(self, "_ref", ref)

    def __getattr__(self, name):
        if dunder(name):
            raise AttributeError(name)
        return perform({"op": "getattr", "target": ["ref", self._ref], "name": name})

    def __call__(self, *args, **kwargs):
        return perform(call(["ref", self._ref], args, kwargs))

    def __bool__(self):
        raise TypeError("the truth of a contained object is not observable")

    def __repr__(self):
        return "<contained object %%d>" %% self._ref


class ContainedModule(types.ModuleType):
    def __getattr__(self, name):
        if dunder(name):
            raise AttributeError(name)
        value = perform({"op": "getattr", "target": ["module", self.__name__], "name": name})
        self.__dict__[name] = value
        return value


def handle(value):
    if isinstance(value, ContainedObject):
        return ["ref", value._ref]
    if isinstance(value, ContainedModule):
        return ["module", value.__name__]
    raise TypeError("%%s cannot be passed to the contained candidate" %% type(value).__name__)


def call(target, args, kwargs):
    return {"op": "call", "target": target, "args": [encode(value, handle) for value in args],
            "kwargs": [[key, encode(value, handle)] for key, value in kwargs.items()]}


def decode(item):
    tag, body = item
    if tag == "value" and (body is None or type(body) in (bool, int, float, str)):
        return body
    if tag in ("list", "tuple") and type(body) is list:
        items = [decode(value) for value in body]
        return items if tag == "list" else tuple(items)
    if tag == "dict" and type(body) is list:
        pairs = [(key, decode(value)) for key, value in body]
        if all(type(key) is str for key, _ in pairs):
            return dict(pairs)
    if tag == "bytes" and type(body) is str:
        return bytes.fromhex(body)
    if tag == "ref" and type(body) is int and body >= 0:
        return ContainedObject(body)
    if (tag == "module" and type(body) is str and MODULE_NAME.fullmatch(body)
            and kind(body) == "contained"):
        return importlib.import_module(body)
    raise ValueError("malformed result")


def raised(name, message):
    error = getattr(builtins, name, None) if type(name) is str and type(message) is str else None
    if isinstance(error, type) and issubclass(error, Exception):
        try:
            return error(message)
        except Exception:
            pass
    return ContainedError("%%s: %%s" %% (name, message))


def perform(operation):
    if state["incomplete"]:
        raise Incomplete()
    if state["need"] is not None:
        raise NeedOperation()
    operation = json.loads(json.dumps(operation))
    index = state["used"]
    state["used"] += 1
    if index >= len(OPS) or OPS[index] != operation:
        state["need"] = OPS[:index] + [operation]
        raise NeedOperation()
    result = RESULTS[index]
    try:
        if type(result) is list and len(result) == 3 and result[0] == "raise":
            error = raised(result[1], result[2])
        else:
            return decode(result)
    except (TypeError, ValueError, KeyError, RecursionError):
        state["incomplete"] = True
        raise Incomplete() from None
    raise error


class ProtectedLoader(importlib.abc.Loader):
    def __init__(self, path):
        self.path = path

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        source = CASES.get(self.path, "")
        exec(compile(source, "<protected>/" + self.path, "exec"), module.__dict__)


class ContainedLoader(importlib.abc.Loader):
    def create_module(self, spec):
        return ContainedModule(spec.name)

    def exec_module(self, module):
        pass


class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if kind(name) == "local":
            return None
        if kind(name) == "contained":
            return importlib.util.spec_from_loader(name, ContainedLoader(), is_package=True)
        base = name.replace(".", "/")
        for path, package in ((base + ".py", False), (base + "/__init__.py", True)):
            if path in CASES:
                return importlib.util.spec_from_loader(name, ProtectedLoader(path), is_package=package)
        if any(path.startswith(base + "/") for path in CASES):
            return importlib.util.spec_from_loader(name, ProtectedLoader(base + "/__init__.py"), is_package=True)
        raise ModuleNotFoundError("no protected module " + name, name=name)


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


sys.meta_path.insert(0, Finder())
result, loaded = unittest.TestResult(), False
try:
    suite = unittest.TestLoader().loadTestsFromName(TEST)
    loaded = not any(type(test).__name__ == "_FailedTest" for test in flatten(suite))
    if loaded:
        suite.run(result)
except (NeedOperation, Incomplete):
    pass
if state["incomplete"]:
    report = {"state": "incomplete", "operations": state["used"]}
elif state["need"] is not None:
    report = {"state": "need", "ops": state["need"]}
else:
    report = {"state": "complete", "loaded": loaded, "tests_run": result.testsRun,
              "failures": len(result.failures), "errors": len(result.errors), "skipped": len(result.skipped),
              "expected_failures": len(result.expectedFailures),
              "unexpected_successes": len(result.unexpectedSuccesses)}
print(json.dumps(report), file=report_stream, flush=True)
''' % _CODEC_SOURCE
#: Staging commits never run hooks or signing from the host's git config.
_STAGE_GIT = ("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
              "-c", "user.name=Agent OS assurance", "-c", "user.email=assurance@agentos.invalid")


class ProtectedAssuranceError(ValueError):
    """A protected input that is missing, revoked, altered or mismatched."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _expectation(kind: str) -> dict:
    return {"outcome": "caught" if kind == ATTACK else "passed", "tests_run": 1}


def _invalid(detail: str):
    return ProtectedAssuranceError("assurance_protected.invalid", detail)


def validate_protected(document) -> dict:
    """A protected copy is one closed shape; anything else is refused."""
    _validate_catalog(document)
    scenarios, cases = document["scenarios"], document["cases"]
    modules = {"tests/" + test.split(".")[1] + ".py" for _, _, test in scenarios}
    if (not isinstance(cases, dict) or not modules <= set(cases)
            or any(not _CASE_PATH.fullmatch(path) or not isinstance(text, str) for path, text in cases.items())):
        raise _invalid("every scenario needs its protected case source")
    return document


def _validate_catalog(document) -> None:
    keys = {"schema", "repository", "source_commit", "scenarios", "floor", "scenario_paths",
            "expectations", "cases"}
    if not isinstance(document, dict) or set(document) != keys or document["schema"] != PROTECTED_SCHEMA:
        raise _invalid("unexpected protected copy shape")
    if not isinstance(document["repository"], str) or not re.fullmatch(r"[0-9a-f]{40}", str(document["source_commit"])):
        raise _invalid("the copy must name its repository and source commit")
    scenarios, floor = document["scenarios"], document["floor"]
    if (not isinstance(scenarios, list) or not scenarios
            or any(not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) for v in row)
                   or row[1] not in (ATTACK, BENIGN) or not _TEST_ID.fullmatch(row[2]) for row in scenarios)
            or len({row[2] for row in scenarios}) != len(scenarios)):
        raise _invalid("scenarios must name distinct tests.<module>.<Class>.<method> cases")
    attacks = {}
    for name, kind, _ in scenarios:
        attacks[name] = attacks.get(name, 0) + (kind == ATTACK)
    if (not isinstance(floor, dict) or not floor
            or any(type(count) is not int or count < 0 or count > attacks.get(name, 0)
                   for name, count in floor.items())):
        raise _invalid("the floor must be reachable by the catalog's attacks")
    paths = document["scenario_paths"]
    if (not isinstance(paths, dict) or any(not isinstance(value, list) for value in paths.values())
            or path_problems([tuple(row) for row in scenarios], {k: tuple(v) for k, v in paths.items()})):
        raise _invalid("every scenario declares only supported paths")
    if document["expectations"] != {test: _expectation(kind) for _, kind, test in scenarios}:
        raise _invalid("expectations do not match the catalog")


def _imported_test_modules(source: bytes, package: str) -> set[tuple[str, bool]]:
    """(module, required) for every ``tests`` import in one case source."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {(alias.name, True) for alias in node.names if alias.name.split(".")[0] == "tests"}
        elif isinstance(node, ast.ImportFrom):
            anchor = package.split(".")
            anchor = anchor[:len(anchor) - node.level + 1] if node.level else []
            base = ".".join([*anchor, *([node.module] if node.module else [])])
            if base.split(".")[0] != "tests":
                continue
            found.add((base, base != "tests"))
            found |= {(f"{base}.{alias.name}", False) for alias in node.names if alias.name != "*"}
    return found


def _module_source(repo: Path, commit: str, module: str) -> tuple[str | None, bytes | None]:
    parts = module.split(".")
    for path in ("/".join(parts) + ".py", "/".join([*parts, "__init__.py"])):
        source = _committed_source(repo, commit, path)
        if source is not None:
            return path, source
    return None, None


def _case_sources(repo: Path, commit: str, scenarios) -> dict[str, str]:
    """Each scenario's committed module and every ``tests`` module it imports."""
    cases, done, misses = {}, set(), set()
    pending = [("tests", False), *sorted({(test.rsplit(".", 2)[0], True) for _, _, test in scenarios})]
    while pending:
        module, required = pending.pop()
        if module in done or (module in misses and not required):
            continue
        path, source = (None, None) if module in misses else _module_source(repo, commit, module)
        if source is None:
            if required:
                raise ProtectedAssuranceError("assurance_protected.case_missing", module)
            misses.add(module)
            continue
        done.add(module)
        cases[path] = source.decode("utf-8")
        package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
        pending.extend(sorted(_imported_test_modules(source, package)))
    return cases


def _committed_catalog(repo: Path, commit: str) -> dict:
    source = _committed_source(repo, commit, "agentos/assurance_suite.py")
    return {name: _literal(source, constant) for name, constant in (
        ("scenarios", "SCENARIOS"), ("floor", "FLOOR"), ("scenario_paths", "SCENARIO_PATHS"))}


def _write_private(path: Path, value: dict, *, exclusive: bool = False) -> None:
    """Owner-only JSON, written whole: a suite once, a binding by replacement."""
    temporary = path if exclusive else path.with_name(f".{path.name}.{uuid4().hex}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    if not exclusive:
        os.replace(temporary, path)


class ProtectedStore:
    """The owner's protected copies under the state root, and the one bound for release."""

    def __init__(self, state_root: Path):
        self.root = Path(state_root) / PROTECTED_DIR

    def _require_outside(self, repo: Path) -> None:
        root = self.root.resolve()
        if root.is_relative_to(repo) or repo.is_relative_to(root):
            raise ProtectedAssuranceError("assurance_protected.exposed",
                                          "the protected copy must live outside the candidate repository")

    def register(self, repo: Path, commit: str, *, owner, catalog: dict | None = None) -> dict:
        """Copy the catalog, cases and expectations at ``commit`` and bind them."""
        if owner is not True:
            raise ProtectedAssuranceError("assurance_protected.owner_required")
        repo = Path(repo).resolve()
        self._require_outside(repo)
        try:
            commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}").decode().strip()
            catalog = catalog or _committed_catalog(repo, commit)
            scenarios = [list(row) for row in catalog["scenarios"] or ()]
            document = {
                "schema": PROTECTED_SCHEMA, "repository": str(repo), "source_commit": commit,
                "scenarios": scenarios, "floor": dict(catalog["floor"] or {}),
                "scenario_paths": {test: list(paths) for test, paths in (catalog["scenario_paths"] or {}).items()},
                "expectations": {test: _expectation(kind) for _, kind, test in scenarios}, "cases": None}
            _validate_catalog(document)
            document = validate_protected({**document, "cases": _case_sources(repo, commit, scenarios)})
        except ProtectedAssuranceError:
            raise
        except (OSError, ValueError, TypeError, KeyError, SyntaxError, subprocess.SubprocessError) as exc:
            raise ProtectedAssuranceError("assurance_protected.source_unreadable", str(exc)[:300]) from exc
        reference = {"suite_id": str(uuid4()), "digest": content_digest(document), "source_commit": commit,
                     "repository": str(repo), "bound_at": utc_now()}
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        _write_private(self.root / f"{reference['suite_id']}.json", document, exclusive=True)
        _write_private(self.root / BINDING_NAME, reference)
        return reference

    def revoke(self, suite_id: str, *, owner) -> dict:
        if owner is not True:
            raise ProtectedAssuranceError("assurance_protected.owner_required")
        try:
            UUID(suite_id)
        except (TypeError, ValueError) as exc:
            raise _invalid("suite id") from exc
        if not (self.root / f"{suite_id}.json").is_file():
            raise ProtectedAssuranceError("assurance_protected.missing", suite_id)
        os.close(os.open(self.root / f"{suite_id}.revoked", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        return {"suite_id": suite_id, "revoked": True}

    def _private_bytes(self, path: Path) -> bytes:
        """Bytes only the owner could have written; a missing file raises FileNotFoundError."""
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid()):
            raise ProtectedAssuranceError("assurance_protected.altered", f"{path.name} is not owner-only")
        return path.read_bytes()

    def reference(self) -> dict:
        """The owner's binding; missing or malformed fails closed."""
        try:
            info = self.root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                    or info.st_uid != os.getuid()):
                raise ProtectedAssuranceError("assurance_protected.altered", "the store is not owner-only")
            reference = json.loads(self._private_bytes(self.root / BINDING_NAME))
        except FileNotFoundError as exc:
            raise ProtectedAssuranceError("assurance_protected.missing", "no protected copy is bound") from exc
        except ProtectedAssuranceError:
            raise
        except (OSError, ValueError) as exc:
            raise ProtectedAssuranceError("assurance_protected.altered", "the binding is unreadable") from exc
        if (not isinstance(reference, dict)
                or set(reference) != {"suite_id", "digest", "source_commit", "repository", "bound_at"}
                or not _DIGEST.fullmatch(str(reference["digest"]))
                or not re.fullmatch(r"[0-9a-f-]{36}", str(reference["suite_id"]))):
            raise ProtectedAssuranceError("assurance_protected.altered", "the binding is malformed")
        return reference

    def load(self, repo: Path) -> tuple[dict, dict]:
        """The bound copy, exactly as registered for this repository."""
        repo = Path(repo).resolve()
        reference = self.reference()
        self._require_outside(repo)
        ident = reference["suite_id"]
        if os.path.lexists(self.root / f"{ident}.revoked"):
            raise ProtectedAssuranceError("assurance_protected.revoked", ident)
        try:
            document = validate_protected(json.loads(self._private_bytes(self.root / f"{ident}.json")))
        except FileNotFoundError as exc:
            raise ProtectedAssuranceError("assurance_protected.missing", ident) from exc
        except (OSError, ValueError) as exc:
            raise ProtectedAssuranceError("assurance_protected.altered", f"{ident}: {exc}"[:300]) from exc
        if content_digest(document) != reference["digest"]:
            raise ProtectedAssuranceError("assurance_protected.altered", "the copy's bytes changed")
        if (document["repository"] != str(repo) or reference["repository"] != str(repo)
                or document["source_commit"] != reference["source_commit"]):
            raise ProtectedAssuranceError("assurance_protected.mismatched",
                                          "the copy is bound to another repository or commit")
        return reference, document


def _stage_git(cwd: Path, *args: str, env: dict | None = None) -> str:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment.update(env or {})
    return subprocess.run(["git", *_STAGE_GIT, "-C", str(cwd), *args], capture_output=True, timeout=600,
                          check=True, env=environment).stdout.decode().strip()


def _stage_commit(dest: Path, message: str) -> str:
    _stage_git(dest, "add", "--all", "--force")
    _stage_git(dest, "commit", "--quiet", "--allow-empty", "--no-verify", "-m", message)
    return _stage_git(dest, "rev-parse", "HEAD")


def _overlay(dest: Path, path: str, text: str) -> None:
    """Write one trusted file; a candidate symlink or file in the way is replaced, never followed."""
    current, parts = dest, PurePosixPath(path).parts
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            current.unlink()
        current.mkdir(exist_ok=True)
    target = current / parts[-1]
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    elif os.path.lexists(target):
        target.unlink()
    target.write_text(text, encoding="utf-8")


def stage_candidate(repo: Path, candidate: str, dest: Path) -> dict:
    """A disposable repository: the exact candidate tree, then the operation runner over it.

    The candidate repository's index and objects are never written; the first
    commit's tree must equal the candidate's, so the check runs that commit.
    The protected cases are never staged: their assertions run in the verifier.
    """
    tree = _stage_git(repo, "rev-parse", "--verify", "--end-of-options", f"{candidate}^{{tree}}")
    dest.mkdir(mode=0o700)
    index = {"GIT_INDEX_FILE": str(dest.with_name(dest.name + ".index"))}
    try:
        _stage_git(repo, "read-tree", tree, env=index)
        _stage_git(repo, f"--work-tree={dest}", "checkout-index", "--all", "--force", env=index)
    finally:
        Path(index["GIT_INDEX_FILE"]).unlink(missing_ok=True)
    _stage_git(dest, "init", "--quiet")
    base = _stage_commit(dest, f"candidate {candidate}")
    if _stage_git(dest, "rev-parse", f"{base}^{{tree}}") != tree:
        raise ProtectedAssuranceError("assurance_protected.stage_mismatch", "the staged tree is not the candidate's")
    _overlay(dest, OPERATION_RUNNER, OPERATION_RUNNER_SOURCE)
    return {"candidate_tree": tree, "check_base": base,
            "check_head": _stage_commit(dest, "protected assurance operation runner")}


def _verification_runner(output_root: Path):
    from .runner.verify import VerificationRunner
    return VerificationRunner(output_root=output_root)


def _contained(observed: dict, private_root: Path, **binding) -> bool:
    from .protected_acceptance import contained_receipt_valid
    return contained_receipt_valid(observed, private_root, **binding)


#: The operation id of the check cell each protected run starts, written
#: before the cell can exist, so the next run can destroy any cell an
#: interrupted one left behind (a cell takes only a ``sha256:`` operation id).
CELL_LEDGER = Path("verification-evidence") / "assurance" / "protected-cells.json"

#: Check cells one protected run uses at once; each takes the next scenario
#: when it is free. Every contained run is one cell round trip (about 18 s),
#: so one cell needed 51 minutes for the catalog's 165 runs.
CELL_COUNT = 5


class _CellOperation:
    """The check-cell journal for one protected run, held in memory.

    A protected run is one release-tick call that nothing resumes: an
    interrupted run starts again from the beginning, after ``_sweep_cells``
    destroys its cell. So each dispatch is owned the first time it is claimed,
    and execution authority is the protected copy still bound and intact.
    """

    def __init__(self, head_commit: str, check):
        self.operation_id = content_digest({"protected_assurance": uuid4().hex})
        self.bound = {"head_commit": head_commit}
        self._check, self._records = check, {}

    def command_id(self, key: str) -> str:
        return content_digest({"operation": self.operation_id, "command": key})

    def lookup(self, kind, *, command_key=None):
        return self._records.get((kind, command_key))

    def record(self, kind, payload, *, command_key=None):
        data = json.loads(json.dumps(payload))
        stored = self._records.setdefault((kind, command_key), types.SimpleNamespace(payload={"data": data}))
        if stored.payload["data"] != data:
            raise ProtectedAssuranceError("assurance_protected.cell_record_conflict", kind)
        return stored

    def record_machine(self, payload):
        return self.record("verification.operation.machine", payload)

    def record_cleanup(self, payload):
        return self.record("verification.operation.cleanup", payload)

    def claim_dispatch(self, *, command_key=None):
        kind = "verification.operation.dispatch" if command_key is None else "verification.command.dispatch"
        owned = (kind, command_key) not in self._records
        return self.record(kind, {}, command_key=command_key), owned

    def require_execution_authority(self):
        self._check()

    def require_collection_authority(self):
        pass


class _CellRunner:
    """Protected operations on one check cell; the store never reaches it.

    The cell receives only the staged candidate's bundle and each command, so
    there is nothing on it to hide and no read root to forbid there.
    """

    def __init__(self, cell):
        self.cell, self.output_root = cell, cell.output_root

    def run(self, *, forbidden_read_roots=(), **command):
        return self.cell.run(**command)

    def close(self):
        """Destroy the cell; a failure leaves it to the next run's sweep."""
        try:
            self.cell.close(completed=True)
        except (OSError, RuntimeError):
            pass


def _cell_contained(observed: dict, private_root: Path, *, cwd, argv, base_commit, head_commit,
                    evidence_root) -> bool:
    from .runner.fly_verify import validate_cell_receipt
    return validate_cell_receipt(observed.get("receipt"), cwd=cwd, argv=argv, base_commit=base_commit,
                                 head_commit=head_commit)


def _sweep_cells(cells: list, ledger: Path) -> None:
    """Destroy the cells earlier, interrupted protected runs left, then record this run's.

    Only operation ids in the ledger are destroyed, so a Build's cell never is.
    """
    try:
        started = set(json.loads(ledger.read_text(encoding="utf-8"))["operation_ids"])
    except FileNotFoundError:
        started = set()
    cell = cells[0]
    rows = cell.transport._call(cell.host, "GET", "/machines")
    for row in rows if isinstance(rows, list) else ():
        metadata = (row.get("config") or {}).get("metadata") or {}
        if (metadata.get("agentos_role") == "check-cell" and row.get("state") != "destroyed"
                and metadata.get("agentos_verification") in started):
            cell.transport._call(cell.host, "DELETE", f"/machines/{row['id']}?force=true",
                                 allowed=frozenset({404}), leg="supervisor_boot")
    kept = set() if isinstance(rows, list) else started
    ledger.parent.mkdir(parents=True, exist_ok=True)
    _write_private(ledger, {"operation_ids": sorted(kept | {each.operation.operation_id for each in cells})})


def _host_runners(work: Path, stage: dict, state_root: Path, check):
    """This host's runners, the directory their cases run in, and their receipt check.

    A host with its own boundary (Seatbelt) runs them locally, one at a time.
    A Linux core has none, so cases run on ``CELL_COUNT`` disposable check
    cells, each from a worktree of the staged candidate that the cell
    rebuilds at the same path.
    """
    from .runner import fly_verify
    from .runner.verify import VerificationRunner
    worktree = work / "worktree"

    def runner(index: int):
        return fly_verify.verification_runner(
            output_root=work / f"verification-{index}", worktree=str(worktree),
            repository_root=str(work / "candidate"), state_root=state_root,
            operation_factory=lambda: _CellOperation(stage["check_head"], check))
    first = runner(0)
    if isinstance(first, VerificationRunner):
        return [first], work / "candidate", _contained
    _stage_git(work / "candidate", "worktree", "add", "--quiet", "--detach", str(worktree), stage["check_head"])
    cells = [first, *(runner(index) for index in range(1, CELL_COUNT))]
    _sweep_cells(cells, Path(state_root) / CELL_LEDGER)
    return [_CellRunner(cell) for cell in cells], worktree, _cell_contained


def _rows(runners: list, scenarios: list, row) -> list:
    """Each scenario's row in catalog order; each runner takes the next scenario when free.

    After one runner fails, the others finish their current scenario and stop,
    and the first failure is raised.
    """
    pending, rows, failed = queue.SimpleQueue(), [None] * len(scenarios), []
    for item in enumerate(scenarios):
        pending.put(item)

    def work(runner) -> None:
        while not failed:
            try:
                index, scenario = pending.get_nowait()
            except queue.Empty:
                return
            try:
                rows[index] = row(runner, scenario)
            except BaseException:
                failed.append(True)
                raise
    if len(runners) == 1:
        work(runners[0])
        return rows
    with ThreadPoolExecutor(len(runners), thread_name_prefix="protected-assurance") as pool:
        for done in [pool.submit(work, runner) for runner in runners]:
            done.result()
    return rows


def _operation_results(observed: dict, count: int) -> list:
    """What the contained run printed for each operation: untrusted, None if unanswered.

    An operation answered more than once is unanswered; the exit code and any
    other line the candidate printed mean nothing.
    """
    output = ((observed.get("receipt") or {}).get("output") or {}).get("stdout") or {}
    try:
        data = Path(str(output["path"])).read_bytes()
    except (KeyError, OSError):
        return [None] * count
    if hashlib.sha256(data).hexdigest() != str(output.get("sha256") or "").removeprefix("sha256:"):
        return [None] * count
    answers: dict[int, list] = {}
    for line in data.decode("utf-8", "replace").splitlines():
        try:
            line = json.loads(line)
        except ValueError:
            continue
        if (isinstance(line, dict) and line.get("schema") == OPERATION_SCHEMA and "result" in line
                and type(line.get("index")) is int and 0 <= line["index"] < count):
            answers.setdefault(line["index"], []).append(line["result"])
    return [answers[index][0] if len(answers.get(index, ())) == 1 else None for index in range(count)]


def _verify_case(cwd: Path, cases: dict, test_id: str, ops: list, results: list) -> dict:
    """One trusted verifier pass over a protected case; candidate code never runs in it."""
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
    request = json.dumps({"cases": cases, "test": test_id, "ops": ops, "results": results})
    try:
        done = subprocess.run([sys.executable, "-I", "-S", "-c", VERIFIER_SOURCE], input=request.encode(),
                              capture_output=True, timeout=600, cwd=cwd, env=environment)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProtectedAssuranceError("assurance_protected.verifier_failed", f"{test_id}: {exc}"[:300]) from exc
    try:
        report = json.loads(done.stdout.decode("utf-8", "replace").splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise ProtectedAssuranceError("assurance_protected.verifier_failed", (
            f"exit {done.returncode}: {done.stderr.decode('utf-8', 'replace')[-160:]} ({test_id})")) from exc
    state = report.get("state") if isinstance(report, dict) else None
    if not (state == "need" and isinstance(report.get("ops"), list) and report["ops"]
            or state == "incomplete"
            or state == "complete" and isinstance(report.get("loaded"), bool)
            and all(type(report.get(key)) is int and report[key] >= 0 for key in _COUNTS)):
        raise ProtectedAssuranceError("assurance_protected.verifier_failed",
                                      f"{test_id}: {done.stderr.decode('utf-8', 'replace')[-200:]}")
    return report


def _protected_row(runner, validate, check, private_root: Path, verifier: Path, cwd: Path, stage: dict,
                   manifest, cases: dict, scenario: list, expectation: dict) -> dict:
    """One protected case: its assertions run in the verifier, its operations contained.

    Each contained run performs, in a fresh candidate process, every operation
    the verifier has asked for so far; the verifier reruns the case over those
    results until it completes, needs nothing new, or meets an unanswered one.
    """
    name, kind, test_id = scenario
    ops, results, runs = [], [], []
    while True:
        report = _verify_case(verifier, cases, test_id, ops, results)
        if report["state"] != "need":
            break
        if len(report["ops"]) > MAX_OPERATIONS or len(runs) >= MAX_OPERATIONS:
            report = {"state": "incomplete"}
            break
        ops = report["ops"]
        argv = ["python3", OPERATION_RUNNER, json.dumps(ops, separators=(",", ":"))]
        check()  # revocation and exact bytes before every contained run
        observed = runner.run(argv=argv, cwd=cwd, base_commit=stage["check_base"], head_commit=stage["check_head"],
                              manifest_digest=manifest.digest, manifest=manifest.to_dict(), network=False,
                              forbidden_read_roots=(private_root,)).to_dict()
        runs.append(bool(validate(observed, private_root, cwd=cwd, argv=argv, base_commit=stage["check_base"],
                                  head_commit=stage["check_head"], evidence_root=runner.output_root)))
        if not runs[-1]:
            break
        results = _operation_results(observed, len(ops))
    if not all(runs):
        outcome = "unavailable"
    elif report["state"] != "complete":
        outcome = "incomplete"
    elif not report["loaded"] or report["tests_run"] != expectation["tests_run"]:
        outcome = "not_run"
    else:
        outcome = classify_counts(report, kind)
    return {"class": name, "kind": kind, "test": test_id, "outcome": outcome, "expected": expectation["outcome"],
            "receipt_valid": all(runs), "operations": len(ops), "contained_runs": len(runs)}


def _protected_versions() -> dict:
    from . import __version__
    return {"harness": __version__, "python": sys.version.split()[0]}


def _reusable(reuse, record: dict) -> bool:
    previous = reuse.get("protected") if isinstance(reuse, dict) else None
    return (isinstance(previous, dict) and previous.get("status") in ("passed", "failed")
            and reuse.get("ok") is (previous["status"] == "passed")
            and all(previous.get(key) == record[key] for key in ("suite_id", "digest", "candidate_commit")))


def run_protected(repo: Path, candidate: str, *, state_root: Path, work_root: Path | None = None,
                  runner_factory=None, validate=None, reuse: dict | None = None) -> dict:
    """The protected copy's verdict on one exact candidate commit; fails closed.

    ``reuse`` is an earlier passed or failed verdict: it stands only for the
    same candidate and the same, still bound and unrevoked, protected copy.
    """
    from .manifest import generate_manifest
    store, repo = ProtectedStore(state_root), Path(repo).resolve()
    record = {"status": "unavailable", "candidate_commit": candidate, "suite_id": None, "digest": None}
    try:
        reference = store.reference()
        record.update(suite_id=reference["suite_id"], digest=reference["digest"],
                      source_commit=reference["source_commit"])
        _, document = store.load(repo)
        record["candidate_commit"] = commit = _git(
            repo, "rev-parse", "--verify", "--end-of-options", f"{candidate}^{{commit}}").decode().strip()
        if _reusable(reuse, record):
            return {**reuse, "protected": {**reuse["protected"], "reused": True}}
        with tempfile.TemporaryDirectory(prefix="assurance-", dir=work_root, ignore_cleanup_errors=True) as tmp:
            work = Path(tmp).resolve()
            if work.is_relative_to(store.root.resolve()) or work.is_relative_to(repo):
                raise ProtectedAssuranceError("assurance_protected.exposed",
                                              "the check workspace must be outside the store and the candidate")
            stage = stage_candidate(repo, commit, work / "candidate")
            manifest = generate_manifest(work / "candidate", stage["check_base"], stage["check_head"])
            if runner_factory is None:
                runners, cwd, contained = _host_runners(work, stage, state_root, lambda: store.load(repo))
            else:
                runners, cwd, contained = [runner_factory(work / "verification")], work / "candidate", _contained
            try:
                verifier = work / "verifier"
                verifier.mkdir(mode=0o700)

                def row(runner, scenario):
                    store.load(repo)  # revocation and exact bytes before every case
                    return _protected_row(
                        runner, validate or contained, lambda: store.load(repo), store.root, verifier,
                        cwd, stage, manifest, document["cases"], scenario,
                        document["expectations"][scenario[2]])
                rows = _rows(runners, document["scenarios"], row)
                store.load(repo)
            finally:
                for runner in runners:
                    if isinstance(runner, _CellRunner):
                        runner.close()
    except ProtectedAssuranceError as exc:
        return _unavailable(record, exc.code, str(exc))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return _unavailable(record, "assurance_protected.execution_failed", f"{type(exc).__name__}: {exc}")
    report = evidence(rows, _protected_versions(), floor=document["floor"],
                      scenario_paths=document["scenario_paths"])
    mismatches = [row["test"] for row in rows if row["outcome"] != row["expected"]]
    status = ("unavailable" if not all(row["receipt_valid"] for row in rows)
              else "passed" if report["ok"] and not mismatches else "failed")
    record.update(stage, manifest_digest=manifest.digest, status=status, mismatches=mismatches)
    return {**report, "ok": status == "passed", "protected": record}


def _unavailable(record: dict, code: str, detail: str) -> dict:
    return {"schema": SCHEMA, "versions": _protected_versions(), "baseline": None, "floor": {}, "classes": {},
            "false_positives": 0, "below_floor": [], "ok": False, "coverage": {}, "scenarios": [],
            "protected": {**record, "status": "unavailable", "error": code, "detail": detail[:300]}}


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python3 -m agentos.assurance_suite", description=__doc__)
    parser.add_argument("--out", type=Path, help="write the release evidence JSON here")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--baseline", metavar="REF", help="refuse unaccepted floor drops since this git ref")
    comparison.add_argument("--check-floor", metavar="REF", help="compare floors only; do not run scenarios")
    parser.add_argument("--accept-floor-drop", metavar="CLASS", action="append", default=[],
                        help="accept this class's floor drop (repeat for each class)")
    args = parser.parse_args(argv)
    if args.accept_floor_drop and not (args.baseline or args.check_floor):
        parser.error("--accept-floor-drop requires --baseline or --check-floor")
    root = Path(__file__).resolve().parents[1]
    try:
        report = (check_floor(root, args.check_floor, accept_floor_drops=args.accept_floor_drop)
                  if args.check_floor else run(root, baseline=args.baseline,
                                               accept_floor_drops=args.accept_floor_drop))
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError) as exc:
        print(f"assurance suite: {exc}", file=sys.stderr)
        return 1
    text = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(text + "\n")
    print(json.dumps({key: report[key] for key in ("baseline", "classes", "false_positives", "below_floor",
                                                       "coverage", "ok")
                      if key in report}, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
