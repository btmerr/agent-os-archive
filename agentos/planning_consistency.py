"""Check explicit mechanical scope claims against the final plan.

This is deliberately not a general prose interpreter. Unknown wording remains
subject to review; recognized restrictions are never erased to make a plan pass.
"""

from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import shlex

from .mission_contract import mission_contract
from .static_facts import GATE_MANIFEST, SLOPCHECK_BASELINES


LEGACY_CONTAINED_CLAUSE = (
    "Run every test module the plan names as a contained verification command.")
_NUMBERS = {word: index for index, word in enumerate(
    ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"))}
_FILE_COUNT = re.compile(
    r"\b(?:its|the|these|exactly|only)\s+(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"\s+(?:listed|writable)\s+files\b", re.I)
#: Files the harness itself requires beside a change. A plan's own wording
#: cannot exclude them: the structure ratchet allows only legal moves in the
#: baselines file, so the exclusion protected nothing. As a blocking conflict
#: it stopped ten plans in five days (2026-11-06 to 11-11) and no correction
#: could clear it, because a correction may not change excluded_scope.
HARNESS_REQUIRED_PATHS = frozenset({SLOPCHECK_BASELINES})
#: An excluded-scope clause that forbids editing outright ("do not edit ...,
#: tools/slopcheck_baselines.json"), as in the 2026-10-14 Answer-wake plan.
_EDIT_DENIAL = re.compile(
    r"\b(?:do not|don't|must not|never|no)\s+(?:edit|edits|modify|change|changes|touch|write)\b", re.I)
#: A qualified exclusion ("beyond", "except") limits an edit rather than forbidding it.
#: "existing" and "other" qualify too: "no edits to any existing test in X" and
#: "no other edits to X" keep a writable file's new work allowed (2026-10-30:
#: both clauses blocked the PX01 and fenced-job re-plans as whole-file bans).
_EDIT_QUALIFIER = re.compile(
    r"\b(?:beyond|except|other than|outside|unless|only|apart from|besides|existing|other)\b", re.I)
#: The binding readiness writes for a retained-candidate continuation
#: (spec_gate.close_retained_candidate).
RETAINED_FIELD = "retained_candidate"


def _retained_repair(payload):
    """(paths readiness added for the retained diff, the plan's own path count), or ((), None).

    Those paths are the retained candidate's existing changes, not new edits:
    an exclusion keeps applying to the correction, and a stated file count
    may name the plan's own paths.
    """
    binding = payload.get(RETAINED_FIELD) if isinstance(payload, dict) else None
    measured = binding.get("measurement") if isinstance(binding, dict) else None
    allowance = binding.get("correction_allowance") if isinstance(binding, dict) else None
    own = allowance["writable_paths"] if isinstance(allowance, dict) and "writable_paths" in allowance else None
    if not isinstance(measured, dict) or not isinstance(own, list) or binding.get("problem"):
        return (), None
    return tuple(path for path in measured.get("files") or [] if path not in own), len(own)


def _clauses(included_scope, excluded_scope, success_criteria):
    for field, values in (("included_scope", included_scope), ("excluded_scope", excluded_scope),
                          ("success_criteria", success_criteria)):
        for index, clause in enumerate(values if isinstance(values, (list, tuple)) else ()):
            if isinstance(clause, str):
                yield field, index, clause


def scope_conflicts(payload, paths):
    """Return only explicit claims contradicted by this exact writable set."""
    contract = mission_contract(payload)
    return _scope_conflicts(paths, list(_clauses(
        contract.included_scope, contract.excluded_scope, contract.success_criteria)))


def _scope_conflicts(paths, clauses, retained=(), own_count=None):
    findings = []
    for field, index, clause in clauses:
        if field == "excluded_scope" and _EDIT_DENIAL.search(clause) and not _EDIT_QUALIFIER.search(clause):
            for path in (path for path in paths if path in clause and path not in HARNESS_REQUIRED_PATHS
                         and path not in retained):
                findings.append({"code": "planning.scope_exclusion_conflict", "field": field,
                    "index": index, "excerpt": clause, "path": path,
                    # Name both sides: a bare "a writable path" left planners unable to
                    # converge (PX06 re-plan, 2026-10-30).
                    "message": f"Writable path {path} is also excluded from editing by "
                               f"excluded_scope[{index}]: \"{clause[:200]}\". Remove one of the two, "
                               "or obtain an authorized scope correction; do not silently drop the restriction."})
        for match in _FILE_COUNT.finditer(clause):
            word = match.group(1).lower()
            count = int(word) if word.isdigit() else _NUMBERS[word]
            if count not in (len(paths), own_count):
                findings.append({"code": "planning.path_count_conflict", "field": field,
                    "index": index, "excerpt": match.group(), "declared_count": count,
                    "canonical_count": len(paths),
                    "message": "The stated file count disagrees with writable_paths. Keep the authorized paths and refer to the canonical writable_paths list instead of duplicating its count in prose."})
    return findings


def findings(payload, *, required_paths=(), deferred_modules=()):
    contract = mission_contract(payload)
    paths = list(dict.fromkeys([*contract.writable_paths, *required_paths]))
    retained, own_count = _retained_repair(payload)
    return authored_findings(writable_paths=paths, included_scope=contract.included_scope,
        excluded_scope=contract.excluded_scope, success_criteria=contract.success_criteria,
        criterion_obligations=payload.get("criterion_obligations"), deferred_modules=deferred_modules,
        retained_paths=retained, own_path_count=own_count)


def authored_findings(*, writable_paths, included_scope, excluded_scope, success_criteria,
                      criterion_obligations, deferred_modules=(), retained_paths=(), own_path_count=None):
    """Pure field check for payload validation, without parsing recursively.

    ``retained_paths`` and ``own_path_count`` permit a retained-candidate
    repair (``_retained_repair``); every other conflict stands.
    """
    clauses = list(_clauses(included_scope, excluded_scope, success_criteria))
    problems = _scope_conflicts(writable_paths, clauses, retained_paths, own_path_count)
    from .proof_stages import authored_rows
    rows = authored_rows({"criterion_obligations": criterion_obligations})
    staged = {row.get("criterion") for row in rows if isinstance(row.get("criterion"), str)
              and isinstance(row.get("stage"), str) and row["stage"] in
              {"pre_landing", "post_deploy", "owner_acceptance"}}
    has_host_proof = deferred_modules or any(row.get("stage") == "pre_landing" for row in rows)
    for field, index, clause in clauses:
        if has_host_proof and clause == LEGACY_CONTAINED_CLAUSE:
            problems.append({"code": "planning.proof_environment_conflict", "field": field,
                "index": index, "modules": list(deferred_modules),
                "message": "The universal contained-test requirement conflicts with required host proof. Use explicit proof stages and retain every required test."})
        if (field == "success_criteria" and clause not in staged
                and re.search(r"\b(?:master(?:'s)?|supervisor(?:'s)?)\s+external proof\b", clause, re.I)
                and re.search(r"\bpasses?\b", clause, re.I)):
            problems.append({"code": "planning.proof_stage_missing", "field": field,
                "index": index, "excerpt": clause,
                "message": "The required external proof has no explicit stage. Assign its exact command to pre_landing/host (or the applicable later stage); do not delete the requirement or require a future result in candidate review."})
    return [{**problem, "severity": "blocking"} for problem in problems]


def preflight(payload, repo_root):
    """Use the same current repository facts at planning and approval."""
    from .spec_gate import _baseline_toll, _criteria_test_coverage
    root = str(repo_root or mission_contract(payload).repository.root)
    baseline = _baseline_toll(payload, root)
    coverage = _criteria_test_coverage(payload, root)
    return findings(payload,
        required_paths=[SLOPCHECK_BASELINES] if baseline["severity"] == "blocking" else [],
        deferred_modules=coverage["evidence"].get("deferred_to_deploy_gate", []))


def require_approval(payload):
    """Reject stored contradictory cards before any preflight override."""
    from .errors import ServiceError
    from .proof_stages import authored_findings as proof_findings
    problems = preflight(payload, None) + proof_findings(payload)
    if problems:
        raise ServiceError("approve.plan_inconsistent", problems)


def facts(payload):
    """Mechanical facts rendered from canonical fields, never authored counts."""
    contract = mission_contract(payload)
    paths = list(contract.writable_paths)
    return {"writable_paths": paths, "writable_path_count": len(paths),
            "max_files": contract.limits.max_files,
            "verification_commands": [list(command) for command in contract.verification_commands]}


def _correction_defects(readiness):
    return [finding for check in readiness.get("checks", [])
            if check.get("id") == "planning_consistency"
            for finding in (check.get("evidence") or {}).get("findings", [])]


def _invalid_proofs(original, readiness):
    """Exact proofs a blocking readiness finding authorizes correcting.

    Command indices alone are insufficient: the finding must also name the
    accepted argv's exact text. A host row needs the specific command finding,
    rather than an unrelated placement error on the same criterion.
    """
    from .proof_stages import authored_rows, placement
    commands = mission_contract(original).verification_commands
    proofs = []
    for check in readiness.get('checks', []):
        if check.get('severity') != 'blocking':
            continue
        evidence = check.get('evidence') or []
        findings = evidence.get('findings', []) if isinstance(evidence, dict) else evidence
        for finding in findings:
            # Evidence may list plain strings; only a structured finding can
            # name a command.
            if not isinstance(finding, dict) or finding.get('severity', 'blocking') != 'blocking':
                continue
            reason = {key: finding.get(key) for key in ('code', 'message')}
            index = finding.get('command_index')
            if (type(index) is int and 0 <= index < len(commands)
                    and finding.get('command') == ' '.join(commands[index])):
                proof = {'field': 'verification_commands', 'command_index': index,
                         'command': list(commands[index]), 'finding': reason}
                if proof not in proofs:
                    proofs.append(proof)
            # A malformed host command, or one no landing host can run, may be
            # replaced on the same row by a valid one (_host_command_repair).
            if (finding.get('code') == 'criterion_proof.host_unrunnable'
                    or (finding.get('code') == 'criterion_proof.stage_invalid'
                        and finding.get('message') == 'Host proof needs an exact named unittest-module command or registered disposable proof script.')):
                for row in authored_rows(original):
                    if (row.get('criterion') == finding.get('criterion')
                            and placement(row) == ('pre_landing', 'host')):
                        proof = {'field': 'criterion_obligations', 'criterion': row.get('criterion'),
                                 'command': row.get('command'), 'finding': reason}
                        if proof not in proofs:
                            proofs.append(proof)
    return proofs


def _host_command_repair(old, new):
    from .proof_stages import authored_findings
    return (isinstance(new, dict) and new.get('command') != old.get('command')
            and {key: value for key, value in old.items() if key != 'command'}
            == {key: value for key, value in new.items() if key != 'command'}
            and new.get('required', not new.get('advisory', False)) is True
            and not authored_findings({'criterion_obligations': [new]}))


def correction_proof_changes(original, revised, readiness, *, retained_contracts=None):
    """Removed commands and same-row host replacements, with their allowing finding."""
    from .proof_stages import authored_rows
    before, after = mission_contract(original), mission_contract(revised)
    old_rows, new_rows = authored_rows(original), authored_rows(revised)
    covered = {tuple(command) for command, criteria in zip(before.verification_commands,
               before.criteria_coverage) if criteria}
    bound = [row.get('command') for row in old_rows]
    unaccepted = _unaccepted_driver_commands(original, readiness, retained_contracts)
    changes = []
    for proof in _invalid_proofs(original, readiness):
        command = proof['command']
        if proof['field'] == 'verification_commands':
            # Unbound driver instructions retain their existing independent
            # authority-floor check in _unaccepted_driver_commands.
            if (proof['finding']['code'] == 'candidate_gate_driver'
                    and tuple(command) not in covered and command not in bound and command not in unaccepted):
                continue
            if tuple(command) not in after.verification_commands:
                changes.append({**proof, 'action': 'removed'})
        else:
            old = next(row for row in old_rows if row.get('criterion') == proof['criterion']
                       and row.get('command') == command)
            for new in new_rows:
                if _host_command_repair(old, new):
                    changes.append({**proof, 'action': 'replaced', 'replacement_command': new['command']})
                    break
    return changes


#: Readiness defects code repairs exactly, without a model turn (PR #1248, change 3).
DETERMINISTIC_REPAIRS = frozenset({"planning.path_count_conflict"})
_COUNT_REPAIR_FIELDS = ("included_scope", "excluded_scope")


def deterministic_repair(payload, readiness):
    """The exactly repaired proposal, or None when a model or owner must decide.

    Applies only when every blocking check is planning_consistency and every
    finding is a closed repair class in a prose scope field: a stated file
    count becomes a reference to the canonical writable_paths list. Criteria
    stay with the model (coverage is keyed by their text); writable paths,
    exclusions and every other field are never touched.
    """
    blocking = [check for check in readiness.get("checks") or [] if check.get("severity") == "blocking"]
    defects = _correction_defects(readiness)
    # Verdicts before the 2026-11-16 dedupe repeat them under canonical_preflight; nothing else may block.
    reported = defects + [row for check in blocking if check.get("id") == "canonical_preflight"
                          for row in (check.get("evidence") if isinstance(check.get("evidence"), list) else [None])]
    if (not blocking or not defects
            or any(check.get("id") not in {"planning_consistency", "canonical_preflight"} for check in blocking)
            or any(not isinstance(row, dict) or row.get("code") not in DETERMINISTIC_REPAIRS
                   or row.get("field") not in _COUNT_REPAIR_FIELDS or type(row.get("index")) is not int
                   for row in reported)):
        return None
    repaired = {**payload}
    for field in _COUNT_REPAIR_FIELDS:
        clauses = list(payload.get(field) or [])
        for row in defects:
            if row["field"] == field and 0 <= row["index"] < len(clauses) and isinstance(clauses[row["index"]], str):
                clauses[row["index"]] = _FILE_COUNT.sub("the canonical writable_paths list", clauses[row["index"]])
        if field in payload:
            repaired[field] = clauses
    return repaired if repaired != payload else None


#: unittest options whose next argument is a value, not a test selection.
_UNITTEST_VALUE_OPTIONS = frozenset({"-k", "-p", "-s", "-t"})


def _selects_tests(command):
    from .spec_gate import _runner_selection
    selection = _runner_selection(command)
    args = selection[1] if selection else []
    values = {index + 1 for index, arg in enumerate(args) if arg in _UNITTEST_VALUE_OPTIONS}
    return any(not arg.startswith("-") and index not in values for index, arg in enumerate(args))


def _stage_on_host(payload, criterion, command):
    """A criterion its only command no longer proves moves to that host proof."""
    rows = _mapping_value(payload, "criterion_obligations")
    if isinstance(rows, dict):
        rows = [{"criterion": key, **row} for key, row in rows.items() if isinstance(row, dict)]
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    if any(row.get("criterion") == criterion and row.get("stage") not in (None, "candidate") for row in rows):
        return
    payload["criterion_obligations"] = [row for row in rows if row.get("criterion") != criterion] + [{
        "criterion": criterion, "required_proof_type": "command", "required": True,
        "stage": "pre_landing", "environment": "host", "command": list(command)}]


def mac_pinned_repair(payload, readiness):
    """The proposal with whole Mac-pinned modules moved to host proof, with its repair record.

    None unless mac_pinned_verification blocks and one of the proposal's own
    unittest commands names a whole pinned module. Each such module leaves its
    command, and a command left selecting nothing is dropped with its
    criteria_coverage row. Each module becomes a required pre_landing host
    proof, and a criterion no remaining command covers moves onto it. The
    remedy is fixed (spec_gate._mac_pinned_verification), so no model turn.
    """
    from . import spec_gate
    if not any(check.get("id") == "mac_pinned_verification" and check.get("severity") == "blocking"
               for check in readiness.get("checks") or []):
        return None
    pinned = {f"tests.{module}" for module in spec_gate.mac_only_modules()}
    contract = mission_contract(payload)
    commands = [list(command) for command in contract.verification_commands]
    authored = _mapping_value(payload, "criteria_coverage")
    coverage = ([list(row) if isinstance(row, list) else [] for row in authored]
                if isinstance(authored, list) and len(authored) == len(commands) else None)
    kept, kept_coverage, dropped, modules = [], [], [], []
    for index, command in enumerate(commands):
        selection = spec_gate._runner_selection(command)
        named = sorted(pinned.intersection(selection[1])) if selection and selection[0] == "unittest" else []
        row = coverage[index] if coverage is not None else []
        modules += [module for module in named if module not in modules]
        remaining = [token for token in command if token not in named]
        if named and not _selects_tests(remaining):
            dropped.append((command, named, row))
            continue
        kept.append(remaining)
        kept_coverage.append(row)
    if not modules:
        return None
    repaired = dict(payload)
    repaired["verification_commands"] = kept
    if coverage is not None:
        repaired["criteria_coverage"] = kept_coverage
    for module in modules:
        spec_gate._bind_host_proof(repaired, ["python3", "-m", "unittest", module])
    covered = {criterion for row in kept_coverage for criterion in row}
    moved = []
    for _, named, row in dropped:
        for criterion in row:
            if criterion not in covered and criterion not in moved:
                _stage_on_host(repaired, criterion, ["python3", "-m", "unittest", *named])
                moved.append(criterion)
    return repaired, {"check": "mac_pinned_verification", "host_proof_modules": modules,
                      "dropped_verification_commands": [command for command, _, _ in dropped],
                      "moved_criteria": moved}


HOST_FORM_MESSAGE = ('Host proof needs an exact named unittest-module command or '
                     'registered disposable proof script.')
CRITERION_NAME_MESSAGE = 'Each proof requirement must name one unique, exact success criterion.'


def _blocking_messages(readiness):
    """(code, message, criterion) of every blocking finding, in any check's evidence form."""
    for check in readiness.get("checks") or []:
        evidence = check.get("evidence") if check.get("severity") == "blocking" else None
        rows = evidence.get("findings") if isinstance(evidence, dict) else evidence
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, dict) and row.get("severity", "blocking") == "blocking":
                yield row.get("code"), row.get("message"), row.get("criterion")


def _host_form(command):
    """The accepted form of a host proof command, or None when it names no test module or script."""
    from .proof_stages import host_checks
    from .spec_gate import canonical_host_command
    if isinstance(command, str):
        try:
            command = shlex.split(command)
        except ValueError:
            return None
    return command if host_checks(command) else canonical_host_command(command)


def _obligation_list(payload):
    """The authored obligation rows as a list (a criterion mapping becomes rows), or None."""
    rows = _mapping_value(payload, "criterion_obligations")
    if isinstance(rows, dict) and all(isinstance(row, dict) for row in rows.values()):
        return [{"criterion": key, **row} for key, row in rows.items()]
    return list(rows) if isinstance(rows, list) else None


def host_proof_form_repair(payload, readiness):
    """The proposal with each host proof readiness called malformed in its accepted form, with its record.

    None unless readiness blocks on HOST_FORM_MESSAGE for a criterion whose
    pre_landing row names test modules or one registered proof script, as a
    list or one string. The rule stays exact (06c86018): the row gets
    ``python3 -m unittest tests.test_x``. A command naming neither stays
    blocked for the correction turn.
    """
    from .proof_stages import placement
    named = {criterion for code, message, criterion in _blocking_messages(readiness)
             if code == "criterion_proof.stage_invalid" and message == HOST_FORM_MESSAGE}
    rows, rewritten = (_obligation_list(payload) if named else None) or [], []
    for index, row in enumerate(rows):
        if isinstance(row, dict) and row.get("criterion") in named and placement(row)[0] == "pre_landing":
            canonical = _host_form(row.get("command"))
            if canonical not in (None, row.get("command")):
                rewritten.append({"criterion": row["criterion"], "authored": row.get("command"), "canonical": canonical})
                rows[index] = {**row, "command": canonical}
    return ({**payload, "criterion_obligations": rows}, {"check": "host_proof_form", "rewritten": rewritten}
            ) if rewritten else None


def _criterion_key(text):
    return " ".join(text.strip().strip("\"'`").split()).casefold().rstrip(".;:")


def _exact_criterion(name, criteria):
    """The one success criterion a near-exact name means, or the name unchanged."""
    if not isinstance(name, str) or name in criteria:
        return name
    matches = [criterion for criterion in criteria if _criterion_key(criterion) == _criterion_key(name)]
    stem = name.strip().removesuffix("\u2026").removesuffix("...")
    if not matches and stem.strip() and stem != name.strip():
        matches = [criterion for criterion in criteria if _criterion_key(criterion).startswith(_criterion_key(stem))]
    return matches[0] if len(matches) == 1 else name


def criterion_name_repair(payload, readiness):
    """The proposal with each proof requirement naming its criterion exactly, with its record.

    None unless readiness blocks on CRITERION_NAME_MESSAGE. A row whose
    criterion differs from exactly one success criterion only in case,
    spacing, outer quotes or end punctuation, or is a unique start of one cut
    off with an ellipsis, takes that criterion's text; a row identical to an
    earlier one is dropped. A row that names no criterion, matches none or
    several, or repeats a criterion with other terms stays blocked.
    """
    if not any(code == "criterion_proof.invalid" and message == CRITERION_NAME_MESSAGE
               for code, message, _ in _blocking_messages(readiness)):
        return None
    criteria = list(mission_contract(payload).success_criteria)
    fixed, renamed, dropped = [], [], 0
    for row in _obligation_list(payload) or ():
        if isinstance(row, dict):
            field = "criterion" if "criterion" in row or "success_criterion" not in row else "success_criterion"
            exact = _exact_criterion(row.get(field), criteria)
            if exact != row.get(field):
                renamed.append({"authored": row[field], "criterion": exact})
                row = {**row, field: exact}
        dropped += row in fixed
        fixed += [] if row in fixed else [row]
    return ({**payload, "criterion_obligations": fixed}, {
        "check": "criterion_proof_names", "renamed": renamed, "dropped_duplicate_rows": dropped}
            ) if renamed or dropped else None


def git_history_repair(payload, readiness):
    """The proposal with the read-only git command git_history_reference names, with its record.

    None unless that check blocks and names an exact command: the base
    listing of each path the history criteria name. The command is appended
    once, with a criteria_coverage row for those criteria when the rows match
    the commands. A criterion that names no path gets no command, so it
    stays blocked for the correction turn.
    """
    check = next((check for check in readiness.get("checks") or []
                  if check.get("id") == "git_history_reference" and check.get("severity") == "blocking"), {})
    command = check.get("command")
    commands = [list(command) for command in mission_contract(payload).verification_commands]
    if not isinstance(command, list) or not command or command in commands:
        return None
    repaired = {**payload, "verification_commands": [*commands, list(command)]}
    coverage = _mapping_value(payload, "criteria_coverage")
    if isinstance(coverage, list) and len(coverage) == len(commands):
        repaired["criteria_coverage"] = [*coverage, [str(text) for text in check.get("evidence") or []]]
    return repaired, {"check": "git_history_reference", "added_verification_commands": [list(command)]}


def host_test_claim_repair(payload, readiness):
    """The proposal with each named-module test-pass claim bound to its host proof, with its record.

    None unless unconfirmable_criteria blocks with a host_only_test_claim
    finding that names one module. Every module the same criterion names gets
    one required pre_landing host row (_stage_on_host) running
    ``python3 -m unittest <modules>``. A generic claim (its finding lists other
    host rows' "modules"), and a criterion already staged pre_landing or later,
    stay blocked for the correction turn.
    """
    check = next((check for check in readiness.get("checks") or []
                  if check.get("id") == "unconfirmable_criteria" and check.get("severity") == "blocking"), {})
    claims = {}
    for finding in check.get("evidence") if isinstance(check.get("evidence"), list) else ():
        if (isinstance(finding, dict) and finding.get("reason") == "host_only_test_claim"
                and isinstance(finding.get("module"), str) and isinstance(finding.get("criterion"), str)):
            modules = claims.setdefault(finding["criterion"], [])
            modules += [] if finding["module"] in modules else [finding["module"]]
    # Findings name each criterion with its whitespace collapsed.
    criteria = {" ".join(text.split()): text for text in mission_contract(payload).success_criteria
                if isinstance(text, str)}
    repaired, bound = dict(payload), []
    for text, modules in claims.items():
        criterion, command = criteria.get(text), ["python3", "-m", "unittest", *modules]
        before = repaired.get("criterion_obligations")
        if criterion is not None:
            _stage_on_host(repaired, criterion, command)
        if repaired.get("criterion_obligations") != before:
            bound.append({"criterion": criterion, "command": command})
    return (repaired, {"check": "host_only_test_claim", "bound_host_proofs": bound}) if bound else None


def _lane_modules(repo_root):
    """The test modules tests/gate_manifest.json canonical_lanes lists, or an empty set.

    A planner proposal carries no repository yet, so without a root this
    checkout's manifest answers, as for proof_stages.host_route.
    """
    repo_root = repo_root or Path(__file__).resolve().parents[1]
    try:
        lanes = json.loads((Path(repo_root) / GATE_MANIFEST).read_text(encoding="utf-8")).get("canonical_lanes")
    except (OSError, ValueError, AttributeError, TypeError):
        return set()
    return {f"tests.{name}" for lane in lanes if isinstance(lane, list)
            for name in lane if isinstance(name, str)} if isinstance(lanes, list) else set()


def _names_module(criterion, writable_paths, module):
    """Whether a criterion or the plan's writable paths name the subject of one test module."""
    subject = module.removeprefix("tests.test_")
    spoken = re.escape(subject).replace("_", "[_ ]")
    return (bool(re.search(rf"(?<![A-Za-z0-9_]){spoken}(?![A-Za-z0-9_])", criterion, re.I))
            or any(path == f"tests/{module.removeprefix('tests.')}.py"
                   or (path.endswith(".py") and not path.startswith("tests/")
                       and path.rsplit("/", 1)[-1][:-3] == subject)
                   for path in writable_paths))


def generic_host_test_claim_repair(payload, readiness):
    """The proposal with each generic test-pass claim bound to its one host proof module, with its record.

    None unless unconfirmable_criteria is the only blocking check and every
    finding is a generic host_only_test_claim whose "modules" list holds one
    module that a tests/gate_manifest.json canonical_lanes lane lists, some
    landing host can run (proof_stages.host_route), and the criterion text or
    a writable path names ("test_policy": "policy" in the criterion,
    tests/test_policy.py or a policy.py source). Each criterion gets one
    required pre_landing host row (_stage_on_host) running
    ``python3 -m unittest <module>``. Several modules, an unregistered or
    unrunnable one, or a claim that does not name it stay blocked.
    """
    from .proof_stages import host_route
    blocking = [check for check in readiness.get("checks") or [] if check.get("severity") == "blocking"]
    findings = (blocking[0].get("evidence")
                if len(blocking) == 1 and blocking[0].get("id") == "unconfirmable_criteria" else None)
    if not isinstance(findings, list) or not findings or any(
            not isinstance(finding, dict) or finding.get("reason") != "host_only_test_claim"
            or not isinstance(finding.get("criterion"), str) or not isinstance(finding.get("modules"), list)
            or len(finding["modules"]) != 1 or not isinstance(finding["modules"][0], str)
            for finding in findings):
        return None
    contract = mission_contract(payload)
    registered = _lane_modules(contract.repository.root)
    writable = [path for path in contract.writable_paths if isinstance(path, str)]
    # Findings name each criterion with its whitespace collapsed.
    criteria = {" ".join(text.split()): text for text in contract.success_criteria if isinstance(text, str)}
    repaired, bound = dict(payload), []
    for finding in findings:
        criterion, [module] = criteria.get(finding["criterion"]), finding["modules"]
        if (criterion is None or module not in registered
                or host_route(module.removeprefix("tests.")) is None
                or not _names_module(finding["criterion"], writable, module)):
            return None
        command = ["python3", "-m", "unittest", module]
        before = repaired.get("criterion_obligations")
        _stage_on_host(repaired, criterion, command)
        if repaired.get("criterion_obligations") == before:
            return None
        bound.append({"criterion": criterion, "command": command})
    return repaired, {"check": "generic_host_test_claim", "bound_host_proofs": bound}


#: Mechanical readiness repairs a planner applies at most once, before any model turn.
MECHANICAL_REPAIRS = (("mac_pinned_verification", mac_pinned_repair),
                      ("host_proof_form", host_proof_form_repair),
                      ("criterion_proof_names", criterion_name_repair),
                      ("git_history_reference", git_history_repair),
                      ("host_only_test_claim", host_test_claim_repair),
                      ("generic_host_test_claim", generic_host_test_claim_repair))

#: Fields a spec_lint field question may rewrite, one entry at a time.
FIELD_QUESTION_FIELDS = ("included_scope", "success_criteria")


def field_questions(payload, readiness):
    """One question per entry the blocking spec_lint findings name, or [].

    Applies only when spec_lint is the sole blocking check and every blocking
    finding quotes a success_criteria or included_scope entry of this
    proposal. Findings on the same entry share its question. Anything else
    stays with the whole-proposal readiness correction.
    """
    blocking = [check for check in readiness.get("checks") or [] if check.get("severity") == "blocking"]
    if not blocking or any(check.get("id") != "spec_lint" for check in blocking):
        return []
    contract = mission_contract(payload)
    questions = {}
    for check in blocking:
        evidence = check.get("evidence")
        for finding in evidence if isinstance(evidence, list) else ():
            if not isinstance(finding, dict) or finding.get("severity") != "blocking":
                continue
            field, text = finding.get("field"), finding.get("text")
            clauses = getattr(contract, field) if field in FIELD_QUESTION_FIELDS else ()
            if text not in clauses:
                return []
            index = clauses.index(text)
            question = questions.setdefault((field, index), {
                "field": field, "index": index, "text": text, "findings": []})
            question["findings"].append({"rule": finding.get("rule"), "fix": finding.get("fix")})
    return list(questions.values())


def field_answer(reply, question):
    """The replacement text a field-question reply carries, or None.

    A message's text is the replacement. A full proposal gives only its entry
    at the asked field and index; every other field it rewrote is ignored.
    """
    text = None
    if reply.get("kind") == "message":
        text = reply.get("text")
    elif reply.get("kind") == "proposal" and isinstance(reply.get("mission"), dict):
        clauses = getattr(mission_contract(reply["mission"]), question["field"])
        text = clauses[question["index"]] if question["index"] < len(clauses) else None
    return text.strip() if isinstance(text, str) and text.strip() else None


def splice_field_answer(payload, question, replacement):
    """The proposal with only the asked entry replaced.

    A replaced criterion's own criteria_coverage and criterion_obligations
    rows carry the new text; nothing else changes. Raises ValueError when the
    entry moved or the replacement duplicates another entry.
    """
    field, index, text = question["field"], question["index"], question["text"]
    clauses = list(getattr(mission_contract(payload), field))
    if not 0 <= index < len(clauses) or clauses[index] != text:
        raise ValueError("planning.field_question_stale")
    if replacement != text and replacement in clauses:
        raise ValueError("planning.field_answer_duplicate")
    spliced = dict(payload)
    clauses[index] = replacement
    spliced[field] = clauses
    if field != "success_criteria":
        return spliced
    rows = _mapping_value(spliced, "criterion_obligations")
    if isinstance(rows, list):
        spliced["criterion_obligations"] = [
            {**row, "criterion": replacement} if isinstance(row, dict) and row.get("criterion") == text
            else row for row in rows]
    elif isinstance(rows, dict) and text in rows:
        spliced["criterion_obligations"] = {
            replacement if key == text else key: value for key, value in rows.items()}
    coverage = _mapping_value(spliced, "criteria_coverage")
    if isinstance(coverage, list):
        spliced["criteria_coverage"] = [
            [replacement if item == text else item for item in row] if isinstance(row, list) else row
            for row in coverage]
    return spliced


def _count_repair(before, after):
    replacement = "the canonical writable_paths list"
    return _FILE_COUNT.sub(replacement, before) == _FILE_COUNT.sub(replacement, after)


def _required_host_commands(payload):
    from .proof_stages import requirements
    return [row['command'] for row in requirements(payload)
            if row['stage'] == 'pre_landing' and row['environment'] == 'host'
            and row.get('required', not row.get('advisory', False)) is True
            and isinstance(row.get('command'), list)]


def _generated_host_criterion_retained(criterion, old_rows, revised):
    commands = _required_host_commands(revised)
    for row in old_rows:
        command = row.get('command')
        if not isinstance(command, list) or command not in commands:
            continue
        generated = {'criterion': 'Required host proof passes on the exact candidate: ' + ' '.join(command),
                     'required_proof_type': 'command', 'required': True,
                     'stage': 'pre_landing', 'environment': 'host', 'command': command}
        if row == generated and criterion == generated['criterion']:
            return True
    return False


def _preserved_clauses(original, revised, defects, old_rows):
    """Known generated text has narrow repairs; other requirements stay exact."""
    old, new = mission_contract(original), mission_contract(revised)
    allowed_counts = {(row.get('field'), row.get('index')) for row in defects
                      if row.get('code') == 'planning.path_count_conflict'}
    legacy = any(row.get('code') == 'planning.proof_environment_conflict' for row in defects)
    changes = []
    for field in ('included_scope', 'success_criteria'):
        targets = list(getattr(new, field))
        sources = list(getattr(old, field))
        for index, clause in enumerate(getattr(old, field)):
            if clause in targets:
                continue
            if legacy and clause == LEGACY_CONTAINED_CLAUSE:
                continue
            if (field, index) in allowed_counts and any(_count_repair(clause, text) for text in targets):
                continue
            if field == 'success_criteria' and _generated_host_criterion_retained(clause, old_rows, revised):
                continue
            changes.append({'field': field, 'criterion' if field == 'success_criteria' else 'clause': clause})
        for clause in targets:
            count_repair = any((field, index) in allowed_counts and _count_repair(source, clause)
                               for index, source in enumerate(sources))
            if clause not in sources and not count_repair:
                changes.append({'field': field, 'added_clause': clause})
    return changes


def _stage_repair_criteria(original, defects):
    criteria = mission_contract(original).success_criteria
    return {criteria[row['index']] for row in defects
            if row.get('code') == 'planning.proof_stage_missing'
            and type(row.get('index')) is int and 0 <= row['index'] < len(criteria)}


def _host_stage_repair(criterion, row):
    from .proof_stages import host_checks, placement
    modules = set(re.findall(r'\btests[./](test_[A-Za-z0-9_]+)', criterion))
    return (placement(row) == ('pre_landing', 'host') and bool(modules)
            and modules == set(host_checks(row.get('command')))
            and row.get('required', not row.get('advisory', False)) is True
            and row.get('required_proof_type', row.get('proof_type')) == 'command')


def _invalid_placement_criteria(defects):
    """Rows readiness itself called unplaceable; the correction turn is told to move them."""
    return {row.get('criterion') for row in defects if row.get('code') == 'criterion_proof.stage_invalid'}


def _placement_repair(old, new, revised):
    """An invalid row may move to one supported placement and nothing else.

    Proof type, requirement and every other authored field stay exact. A
    candidate row cannot carry a command, so the move may drop one only
    when that command still runs as a verification command.
    """
    from .proof_stages import authored_findings
    mutable = {'stage', 'environment', 'command'}
    if (not isinstance(new, dict) or authored_findings({'criterion_obligations': [new]})
            or any(new.get(key) != value for key, value in old.items() if key not in mutable)
            or any(key not in old for key in new if key not in mutable)):
        return False
    command, moved = old.get('command'), new.get('command')
    if moved == command:
        return True
    if command is None or moved is not None or not isinstance(command, list):
        return False
    return list(command) in [list(row) for row in mission_contract(revised).verification_commands]


def _proof_changes(original, revised, defects, old_rows, new_rows, proof_changes):
    """Changing proof placement cannot waive its command, binding, or strength."""
    allowed = _stage_repair_criteria(original, defects)
    invalid = _invalid_placement_criteria(defects)
    old_by_criterion = {row.get('criterion'): row for row in old_rows}
    new_by_criterion = {row.get('criterion'): row for row in new_rows}
    problems = []
    mutable = {'stage', 'environment', 'command', 'required_proof_type', 'proof_type'}
    for criterion, old in old_by_criterion.items():
        new = new_by_criterion.get(criterion)
        if new == old or _generated_host_criterion_retained(criterion, [old], revised):
            continue
        if any(row['field'] == 'criterion_obligations' and row['criterion'] == criterion
               and _host_command_repair(old, new) for row in proof_changes):
            continue
        if (criterion in allowed and new and _host_stage_repair(criterion, new)
                and all(new.get(key) == value for key, value in old.items() if key not in mutable)):
            continue
        if criterion in invalid and _placement_repair(old, new, revised):
            continue
        problems.append({'field': 'criterion_obligations', 'criterion': criterion})
    original_contract = mission_contract(original)
    command_criteria = {criterion for row in original_contract.criteria_coverage for criterion in row}
    for criterion, row in new_by_criterion.items():
        if criterion in old_by_criterion or criterion not in original_contract.success_criteria:
            continue
        if criterion in allowed and _host_stage_repair(criterion, row):
            continue
        expected = 'command' if criterion in command_criteria else 'review'
        from .proof_stages import placement
        if (placement(row)[0] != 'candidate' or row.get('required_proof_type', row.get('proof_type')) != expected
                or row.get('required', not row.get('advisory', False)) is not True):
            problems.append({'field': 'criterion_obligations', 'criterion': criterion})
    return problems


def _coverage_changes(before, after, new_rows, defects, proof_changes, invalid_proofs):
    from .proof_stages import authored_findings
    counts = {row.get('index') for row in defects if row.get('code') == 'planning.path_count_conflict'
              and row.get('field') == 'success_criteria'}
    mapped = {criterion: {tuple(command) for command, covered in zip(
        after.verification_commands, after.criteria_coverage) if criterion in covered
        or index in counts and any(_count_repair(criterion, text) for text in covered)}
        for index, criterion in enumerate(before.success_criteria)}
    for row in new_rows:
        if (row.get('stage') == 'pre_landing' and row.get('environment') == 'host'
                and row.get('required', not row.get('advisory', False)) is True
                and isinstance(row.get('command'), list)):
            mapped.setdefault(row['criterion'], set()).add(tuple(row['command']))
    removed = {tuple(row['command']) for row in proof_changes if row['action'] == 'removed'}
    invalid = {tuple(row['command']) for row in invalid_proofs if row['field'] == 'verification_commands'}
    valid = {criterion for command, covered in zip(after.verification_commands, after.criteria_coverage)
             if tuple(command) not in invalid for criterion in covered}
    valid.update(row.get('criterion') for row in new_rows
                 if row.get('command') in _required_host_commands({'criterion_obligations': [row]})
                 and not authored_findings({'criterion_obligations': [row]}))
    return [{'field': 'criteria_coverage', 'criterion': criterion, 'command': list(command)}
            for command, covered in zip(before.verification_commands, before.criteria_coverage)
            for criterion in covered if (criterion not in valid if tuple(command) in removed
                                         else tuple(command) not in mapped.get(criterion, set()))]


def _unaccepted_driver_commands(original, readiness, retained_contracts):
    """Only an unbound invalid model instruction can leave its proposal."""
    from .proof_stages import authored_rows
    from .verification_preflight import _candidate_driver
    if not isinstance(retained_contracts, tuple) or any(not isinstance(row, dict) for row in retained_contracts):
        return []
    before = mission_contract(original)
    for payload in retained_contracts:
        authored = payload.get('verification_commands', [])
        if not isinstance(authored, list) or any(not isinstance(command, list) for command in authored):
            return []
    retained = [list(command) for payload in retained_contracts
                for command in mission_contract(payload).verification_commands]
    retained += [row.get('command') for payload in (original, *retained_contracts)
                 for row in authored_rows(payload)]
    if any(command is not None and (not isinstance(command, list) or not command
           or not all(isinstance(token, str) for token in command)) for command in retained):
        return []
    try:
        bound = {_candidate_driver(command, None) for command in retained if command} - {None}
    except (OSError, ValueError, RuntimeError):
        return []
    removable = []
    for check in readiness.get('checks', []):
        if check.get('id') != 'canonical_preflight' or check.get('severity') != 'blocking':
            continue
        for finding in check.get('evidence') or []:
            if not isinstance(finding, dict):
                continue
            index = finding.get('command_index')
            if (finding.get('code') != 'candidate_gate_driver' or finding.get('severity') != 'blocking'
                    or type(index) is not int or not 0 <= index < len(before.verification_commands)):
                continue
            command = list(before.verification_commands[index])
            if (finding.get('command') != ' '.join(command) or command in retained
                    or finding.get('binary') in bound
                    or any(list(argv) == command and covered for argv, covered in zip(
                        before.verification_commands, before.criteria_coverage))):
                continue
            removable.append(command)
    return removable


#: Findings that ask the correction to rewrite the clause they name. A scope
#: exclusion conflict asks to retain its restriction, so that clause comes back.
_CLAUSE_REPAIR_CODES = frozenset({
    'planning.path_count_conflict', 'planning.proof_stage_missing', 'planning.proof_environment_conflict'})


def _named_clauses(readiness, field, clauses):
    """Indices of accepted clauses a readiness finding told the correction to change."""
    defects = [row for row in _correction_defects(readiness) if isinstance(row, dict)]
    texts = _invalid_placement_criteria(defects)
    if any(row.get('code') == 'planning.proof_environment_conflict' for row in defects):
        texts.add(LEGACY_CONTAINED_CLAUSE)
    indices = {row['index'] for row in defects if row.get('code') in _CLAUSE_REPAIR_CODES
               and row.get('field') == field and type(row.get('index')) is int}
    return {index for index, clause in enumerate(clauses) if index in indices or clause in texts}


def _pair_rewordings(old, new, olds, news):
    """Each changed original clause with the most similar new clause of its span."""
    scored = sorted((-SequenceMatcher(None, old[i], new[j]).ratio(), i, j)
                    for i in olds if old[i] not in new for j in news if new[j] not in old)
    pairs = {}
    for _, i, j in scored:
        if i not in pairs and j not in pairs.values():
            pairs[i] = j
    return pairs


def _merge_clauses(old, new, named):
    """The revised clauses with every unnamed dropped or reworded original back in its place.

    Returns the merged clauses, the restored original indices and
    {rewording: original}. A clause the revision moved stays where it is; a
    new clause with no original counterpart stays for correction_findings.
    """
    merged, indices, renamed = [], [], {}
    for _, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        pairs = _pair_rewordings(old, new, range(i1, i2), range(j1, j2))
        for i in (i for i in range(i1, i2) if old[i] not in new):
            if i in named:
                merged += [new[pairs[i]]] if i in pairs else []
                continue
            merged.append(old[i])
            indices.append(i)
            if i in pairs:
                renamed[new[pairs[i]]] = old[i]
        merged += [new[j] for j in range(j1, j2) if j not in pairs.values()]
    return merged, indices, renamed


def _restore_clauses(original, repaired, readiness, restored):
    """Scope clauses and criteria come back in place; returns criterion renames and restorations.

    2026-10-29/31: E22, PX03 and PX07 corrections dropped or reworded a clause
    no finding named, and a cli_smoke_coverage correction dropped its
    closure-bound criterion; each was refused as correction_not_preserved.
    """
    renamed, criteria = {}, []
    for field in ('included_scope', 'success_criteria'):
        old, new = original.get(field), repaired.get(field)
        if not all(isinstance(value, list) and all(isinstance(clause, str) for clause in value)
                   for value in (old, new)):
            continue
        merged, indices, rewordings = _merge_clauses(old, new, _named_clauses(readiness, field, old))
        if not indices:
            continue
        repaired[field] = merged
        restored += [{'field': field, 'index': index} for index in indices]
        if field == 'success_criteria':
            renamed, criteria = rewordings, [old[index] for index in indices]
    return renamed, criteria


def _mapping_value(mapping, key, default=None):
    return mapping[key] if key in mapping else default


def _rekey_criteria(repaired, renamed):
    """Obligation and coverage rows of a reworded criterion follow its restored text."""
    rows = repaired.get('criterion_obligations')
    if isinstance(rows, list):
        repaired['criterion_obligations'] = [
            {**row, 'criterion': renamed.get(row.get('criterion'), row.get('criterion'))}
            if isinstance(row, dict) else row for row in rows]
    elif isinstance(rows, dict):
        repaired['criterion_obligations'] = {renamed.get(key, key): value for key, value in rows.items()}
    coverage = _mapping_value(repaired, 'criteria_coverage')
    if isinstance(coverage, list):
        repaired['criteria_coverage'] = [
            [renamed.get(item, item) for item in row] if isinstance(row, list) else row for row in coverage]


def _restore_criterion_rows(original, repaired, criteria):
    """A restored criterion the revision left without an obligation row gets its accepted row."""
    from .proof_stages import authored_rows
    present = {row.get('criterion') for row in authored_rows(repaired)}
    missing = [row for row in authored_rows(original)
               if row.get('criterion') in criteria and row.get('criterion') not in present]
    if not missing:
        return
    rows = repaired.get('criterion_obligations')
    if isinstance(rows, dict):
        repaired['criterion_obligations'] = {**rows, **{
            row['criterion']: {key: value for key, value in row.items() if key != 'criterion'}
            for row in missing}}
    else:
        repaired['criterion_obligations'] = [*(rows if isinstance(rows, list) else []), *missing]


def _restore_criterion_coverage(original, repaired, criteria):
    """A restored criterion maps again to each accepted command it covered that remains."""
    commands, coverage = _mapping_value(repaired, 'verification_commands'), _mapping_value(repaired, 'criteria_coverage')
    accepted = zip(_mapping_value(original, 'verification_commands') or [], _mapping_value(original, 'criteria_coverage') or [])
    if not (isinstance(commands, list) and isinstance(coverage, list) and len(commands) == len(coverage)):
        return
    rows = [list(row) if isinstance(row, list) else row for row in coverage]
    for command, covered in accepted:
        row = rows[commands.index(command)] if command in commands else None
        if isinstance(row, list) and isinstance(covered, list):
            row += [item for item in covered if item in criteria and item not in row]
    if rows != coverage:
        repaired['criteria_coverage'] = rows


#: Fields a corrective model turn may recompute. Every other field is accepted
#: authority (including future policy fields) and is carried over unchanged.
CORRECTION_RECOMPUTED_FIELDS = frozenset({
    'included_scope', 'success_criteria', 'verification_commands', 'criterion_obligations',
    'criteria_coverage', 'planning_readiness_repairs', 'routing', 'routing_decision',
    'routing_rationale', 'obligation_contract', 'planning_impact', 'risks'})


def preserve_correction_authority(original, revised, readiness, *, retained_contracts=None):
    """The corrected proposal with the accepted authority put back, and what was put back.

    A corrective turn is told to fix exactly the readiness findings it was
    shown and keep every other field unchanged. On the core it rewrote outcome,
    why and goal, dropped risks, reworded scope clauses and criteria it was not
    asked to touch, and dropped proof commands; correction_findings refused
    every such turn (2026-10-27: six corrections, each a ten-minute planning
    turn, on four missions). This enforces the rule by construction instead:
    authority fields come back from the original, dropped risks and dropped
    proof commands come back with their coverage, and a dropped or reworded
    scope clause or criterion that no readiness finding named comes back as
    written, in its place, with its obligation and coverage rows. The model's
    repair of the recomputed fields is kept. correction_findings still runs on
    the result, so an added clause, a requirement readiness named and the
    model dropped, an unplaceable proof or a weakened obligation remains a
    refusal.
    """
    repaired = dict(revised)
    restored = []
    for key in sorted((set(original) | set(revised)) - CORRECTION_RECOMPUTED_FIELDS):
        if original.get(key) == revised.get(key):
            continue
        if key in original:
            repaired[key] = original[key]
        else:
            repaired.pop(key, None)
        restored.append({'field': key})
    old_risks = original['risks'] if 'risks' in original else []
    new_risks = revised['risks'] if 'risks' in revised else None
    if (isinstance(old_risks, list) and isinstance(new_risks, list)
            and any(risk not in new_risks for risk in old_risks)):
        repaired['risks'] = list(old_risks) + [risk for risk in new_risks if risk not in old_risks]
        restored.append({'field': 'risks'})
    renamed, criteria = _restore_clauses(original, repaired, readiness, restored)
    if renamed:
        _rekey_criteria(repaired, renamed)
    if criteria:
        _restore_criterion_rows(original, repaired, criteria)
        _restore_criterion_coverage(original, repaired, criteria)
    try:
        before, after = mission_contract(original), mission_contract(repaired)
    except (ValueError, TypeError, KeyError):
        return repaired, restored
    removable = [row['command'] for row in correction_proof_changes(
        original, repaired, readiness, retained_contracts=retained_contracts) if row['action'] == 'removed']
    commands = [list(command) for command in after.verification_commands]
    authored = repaired['criteria_coverage'] if 'criteria_coverage' in repaired else None
    # Coverage rows travel with their command only when the proposal authors
    # them one per command; a derived or absent mapping is left to the contract.
    coverage = ([list(row) for row in authored]
                if isinstance(authored, list) and len(authored) == len(commands) else None)
    # Closure appends commands without coverage rows, so an accepted command
    # may have none; zip alone stopped at the last row and lost the rest
    # (2026-11-19: `python3 -m unittest tests.test_policy tests.test_settings_page`).
    accepted_coverage = [*before.criteria_coverage, *[()] * len(before.verification_commands)]
    for command, covered in zip(before.verification_commands, accepted_coverage):
        command = list(command)
        if command in commands or command in removable:
            continue
        commands.append(command)
        if coverage is not None:
            coverage.append(list(covered))
        restored.append({'field': 'verification_commands', 'command': command})
    if len(commands) != len(after.verification_commands):
        repaired['verification_commands'] = commands
        if coverage is not None:
            repaired['criteria_coverage'] = coverage
    _restore_accepted_rows(original, repaired, readiness, restored, retained_contracts)
    return repaired, restored


def _restore_accepted_rows(original, repaired, readiness, restored, retained_contracts):
    """An accepted obligation row no finding named comes back as written.

    2026-11-19: two corrections dropped the obligation row of a criterion they
    kept; only rows of a dropped and restored criterion came back, so each
    turn was refused as correction_not_preserved and a plain retry passed.
    """
    from .proof_stages import authored_rows
    defects = _correction_defects(readiness)
    old_rows, new_rows = authored_rows(original), authored_rows(repaired)
    proof_changes = correction_proof_changes(original, repaired, readiness,
                                             retained_contracts=retained_contracts)
    named = (_stage_repair_criteria(original, defects) | _invalid_placement_criteria(defects)
             | {row['criterion'] for row in proof_changes if row['field'] == 'criterion_obligations'})
    kept = set(mission_contract(repaired).success_criteria)
    changed = {row['criterion'] for row in _proof_changes(
        original, repaired, defects, old_rows, new_rows, proof_changes)}
    criteria = {row.get('criterion') for row in old_rows} & changed & kept - named
    if not criteria:
        return
    rows = repaired.get('criterion_obligations')
    if isinstance(rows, dict):
        repaired['criterion_obligations'] = {key: value for key, value in rows.items() if key not in criteria}
    elif isinstance(rows, list):
        repaired['criterion_obligations'] = [
            row for row in rows if not (isinstance(row, dict) and row.get('criterion') in criteria)]
    _restore_criterion_rows(original, repaired, criteria)
    restored += [{'field': 'criterion_obligations', 'criterion': criterion} for criterion in sorted(criteria)]


#: Fields whose added clause a correction may carry only when readiness needs it.
ADDABLE_CLAUSE_FIELDS = ('included_scope', 'success_criteria')


def added_clauses(findings):
    """Each added clause as {field, clause} when that is every finding, else [].

    A correction that only added a scope clause or criterion is settled by
    dropping or keeping the additions; any other finding stays a refusal.
    """
    additions = [{'field': row['field'], 'clause': row['added_clause']} for row in findings
                 if isinstance(row, dict) and row.get('field') in ADDABLE_CLAUSE_FIELDS
                 and isinstance(row.get('added_clause'), str)]
    return additions if len(additions) == len(findings) else []


def drop_added_clauses(payload, additions):
    """The proposal without the added clauses, their obligation rows and their coverage entries."""
    contract, dropped = mission_contract(payload), dict(payload)
    removed = {field: {row['clause'] for row in additions if row['field'] == field}
               for field in ADDABLE_CLAUSE_FIELDS}
    for field, clauses in removed.items():
        if clauses:
            dropped[field] = [clause for clause in getattr(contract, field) if clause not in clauses]
    criteria = removed['success_criteria']
    rows = _mapping_value(payload, 'criterion_obligations')
    if criteria and isinstance(rows, list):
        dropped['criterion_obligations'] = [
            row for row in rows if not (isinstance(row, dict) and row.get('criterion') in criteria)]
    elif criteria and isinstance(rows, dict):
        dropped['criterion_obligations'] = {key: value for key, value in rows.items() if key not in criteria}
    if criteria and contract.criteria_coverage:
        dropped['criteria_coverage'] = [
            [item for item in row if item not in criteria] for row in contract.criteria_coverage]
    return dropped


def correction_findings(original, revised, readiness, *, retained_contracts=None):
    """A corrective model turn repairs defects; it cannot renegotiate authority."""
    from .proof_stages import authored_rows
    before, after = mission_contract(original), mission_contract(revised)
    defects = _correction_defects(readiness)
    old_rows, new_rows = authored_rows(original), authored_rows(revised)
    preserved = (set(original) | set(revised)) - CORRECTION_RECOMPUTED_FIELDS
    changes = [{'field': key} for key in preserved if original.get(key) != revised.get(key)]
    # Risks are advisory prose, not authority: a correction turn may add one
    # (every correction on the core did, 2026-10-11) but never drop one.
    old_risks, new_risks = original.get('risks') or [], revised.get('risks') or []
    if not isinstance(new_risks, list) or any(risk not in new_risks for risk in old_risks):
        changes.append({'field': 'risks'})
    for field in ('routing', 'routing_decision'):
        if (original.get(field) or {}).get('selected') != (revised.get(field) or {}).get('selected'):
            changes.append({'field': field + '.selected'})
    changes += _preserved_clauses(original, revised, defects, old_rows)
    proof_changes = correction_proof_changes(original, revised, readiness, retained_contracts=retained_contracts)
    changes += _proof_changes(original, revised, defects, old_rows, new_rows, proof_changes)
    changes += _coverage_changes(before, after, new_rows, defects, proof_changes, _invalid_proofs(original, readiness))
    commands = [list(command) for command in after.verification_commands] + _required_host_commands(revised)
    for field, accepted in (('verification_commands', [list(command) for command in before.verification_commands]),
                            ('criterion_obligations', _required_host_commands(original))):
        removable = [row['command'] for row in proof_changes if row['field'] == field]
        for command in accepted:
            if command not in commands and command not in removable:
                changes.append({'field': 'verification_commands', 'command': command})
    return [{'code': 'planning.correction_not_preserved', 'severity': 'blocking', **change,
             'message': 'Automatic correction must preserve this accepted requirement or control. Use an authorized structured amendment for scope or authority changes; never delete proof to pass readiness.'}
            for change in changes]
