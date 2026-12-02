"""Risk register and control coverage (roadmap E08).

The register is a projection of records the repository already keeps: the
trusted assets, adversaries, trust boundaries, enforcement mapping and
residual risks in docs/SECURITY_THREAT_MODEL.md, the owners in
agentos/architecture_modules.json, the gate lanes in tests/gate_manifest.json,
and the landing gate receipts, security exceptions, accepted risks and triage
history in the state root. For each protected asset it lists the threat
scenarios and trust boundaries that apply, the controls (with their
enforcement class, owning module, test, whether that test exists and runs in
the gate, and the newest green landing receipt that covers it), the residual
risks, each open exception or accepted risk, the owners of its controls, its
accountable owner, and missing coverage. ``change_effect`` shows which controls, assets, residual
risks and tests a change touches.

Every object carries ``basis`` and ``inputs`` maps naming, per field, whether
it is an ``observed`` record (read as written) or an ``estimate`` (attached by
matching words, which ``matched`` lists), and what it was read from. The
register reads and never writes. Each asset's accountable owner is assigned
explicitly in ``ACCOUNTABLE_OWNERS``; one absent, empty or whitespace-only is
never inferred from control owners, and the ``risk-register`` command fails
naming each such asset.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import time

DOC = "docs/SECURITY_THREAT_MODEL.md"
SCHEMA = "agentos.risk-register.v2"
CHANGE_SCHEMA = "agentos.risk-register-change.v1"
#: The trusted assets of the threat model and the words that tie a control or risk to each.
ASSETS = {
    "repository and history": ("writ", "push", "merge", "delivered", "candidate", "repository"),
    "approved mission, base commit and digest": ("approv", "digest", "card", "binding", "base commit"),
    "provider credentials and host secrets": ("credential", "secret", "token", "egress", "network", "read"),
    "graph database and hash chain": ("graph", "journal", "chain", "integrity", "receipt"),
    "run evidence and review verdicts": ("evidence", "verification", "review", "verdict", "prompt"),
    "merge grant and remote credentials": ("merge grant", "grant", "push", "remote"),
    "Agent API bearer token": ("bearer", "principal", "api"),
    "host integrity and availability": ("host", "disk", "sandbox", "containment", "restart"),
}
#: The person accountable for each trusted asset, assigned explicitly: Brian owns the repository.
ACCOUNTABLE_OWNERS = {
    "repository and history": "Brian",
    "approved mission, base commit and digest": "Brian",
    "provider credentials and host secrets": "Brian",
    "graph database and hash chain": "Brian",
    "run evidence and review verdicts": "Brian",
    "merge grant and remote credentials": "Brian",
    "Agent API bearer token": "Brian",
    "host integrity and availability": "Brian",
}
#: Landing gate receipts read per register, newest first.
MAX_RECEIPTS = 200
ROW = re.compile(r"^\|(.+)\|\s*$")
TICKS = re.compile(r"`([^`]+)`")
BOUNDARY = re.compile(r"\[(KERNEL|CODE): ([^\]]+)\]")
OBSERVED, ESTIMATE = "observed", "estimate"
RECEIPTS = "<state>/verification-evidence/landing/*/gate-receipt.json"
EXCEPTIONS = "<state>/security-exceptions.json"
LEDGER = "<state>/security-triage.jsonl"
WORDS = "ASSETS words in agentos/risk_register.py"
ACCOUNTABLE = "ACCOUNTABLE_OWNERS in agentos/risk_register.py"
#: Per object kind, each field's basis and the inputs it is read or derived from.
FIELDS = {
    "register": {
        "source": (OBSERVED, "the threat model this register projects"),
        "unowned_assets": (OBSERVED, f"assets whose {ACCOUNTABLE} entry is absent, empty or whitespace-only"),
        "assets": (ESTIMATE, f"{WORDS} matched against the threat model and state-root records"),
        "unassigned_exceptions": (ESTIMATE, f"live exceptions and accepted risks whose path and rule match no {WORDS}"),
        "unmapped_controls": (ESTIMATE, f"{DOC} ## Enforcement mechanisms matching no {WORDS}"),
        "unmapped_threat_scenarios": (ESTIMATE, f"{DOC} ## Adversaries bullets matching no {WORDS}"),
        "unmapped_trust_boundaries": (ESTIMATE, f"{DOC} ## Trust boundaries labels matching no {WORDS}"),
    },
    "asset": {
        "asset": (OBSERVED, f"{DOC} ## Trusted assets, as named in ASSETS"),
        "words": (OBSERVED, WORDS),
        "accountable_owner": (OBSERVED, f"{ACCOUNTABLE} entry for the asset; null when absent, empty or whitespace-only"),
        "threat_scenarios": (ESTIMATE, f"{DOC} ## Adversaries bullets containing one of the words"),
        "trust_boundaries": (ESTIMATE, f"{DOC} ## Trust boundaries [KERNEL: ...]/[CODE: ...] labels containing one of the words"),
        "controls": (ESTIMATE, f"{DOC} ## Enforcement mapping mechanisms containing one of the words"),
        "owners": (ESTIMATE, "agentos/architecture_modules.json domain owners of the matched controls' components"),
        "missing_coverage": (ESTIMATE, "matched controls' test, gate lane and landing receipt gaps"),
        "advisory_only": (ESTIMATE, "every matched control's enforcement class is advisory"),
        "residual_risks": (ESTIMATE, f"{DOC} ## Residual risks containing one of the words"),
        "open_exceptions": (ESTIMATE, "live exceptions and accepted risks whose finding path or rule contains one of the words"),
    },
    "scenario": {
        "scenario": (OBSERVED, f"{DOC} ## Adversaries bullet"),
        "matched": (ESTIMATE, f"{WORDS} found in the scenario"),
    },
    "boundary": {
        "label": (OBSERVED, f"{DOC} ## Trust boundaries [KERNEL: ...]/[CODE: ...] label"),
        "class": (OBSERVED, f"{DOC} ## Trust boundaries label prefix (KERNEL or CODE)"),
        "matched": (ESTIMATE, f"{WORDS} found in the label"),
    },
    "control": {
        "mechanism": (OBSERVED, f"{DOC} ## Enforcement mapping Mechanism"),
        "class": (OBSERVED, f"{DOC} ## Enforcement mapping Class"),
        "component": (OBSERVED, f"{DOC} ## Enforcement mapping Component"),
        "owner": (OBSERVED, "agentos/architecture_modules.json domain_owner of the component's file"),
        "test": (OBSERVED, f"{DOC} ## Enforcement mapping Test"),
        "test_exists": (OBSERVED, "the test file defines the named class and method"),
        "in_gate": (OBSERVED, "tests/gate_manifest.json canonical_lanes"),
        "latest_evidence": (OBSERVED, f"newest green {RECEIPTS} whose covered_checks include the test"),
        "evidence_reason": (OBSERVED, f"why no green {RECEIPTS} covers the test"),
        "touched_by": (OBSERVED, "changed paths equal to the component's or the test's file"),
        "matched": (ESTIMATE, f"{WORDS} found in the mechanism"),
    },
    "evidence": {
        "candidate": (OBSERVED, f"{RECEIPTS} binding.head_commit"),
        "recorded_at": (OBSERVED, f"{RECEIPTS} result.recorded_at"),
        "covered_by": (OBSERVED, f"{RECEIPTS} result.covered_checks entry naming the test or its module"),
        "receipt": (OBSERVED, "the receipt's path under the state root"),
    },
    "gap": {
        "control": (OBSERVED, f"{DOC} ## Enforcement mapping Mechanism"),
        "gaps": (ESTIMATE, "the control's missing test, gate lane or green landing receipt"),
    },
    "risk": {
        "id": (OBSERVED, f"{DOC} ## Residual risks ID"),
        "phase": (OBSERVED, f"{DOC} ## Residual risks phase"),
        "risk": (OBSERVED, f"{DOC} ## Residual risks risk"),
        "why_accepted": (OBSERVED, f"{DOC} ## Residual risks why accepted"),
        "matched": (ESTIMATE, f"{WORDS} found in the risk"),
    },
    "exception": {
        "kind": (OBSERVED, f"security_exception from {EXCEPTIONS}; accepted_risk from {LEDGER}"),
        "fingerprint": (OBSERVED, f"{EXCEPTIONS} or {LEDGER} fingerprint"),
        "reason": (OBSERVED, f"{EXCEPTIONS} reason, or the accepted_risk evidence in {LEDGER}"),
        "approver": (OBSERVED, f"{EXCEPTIONS} approver, or the accepted_risk actor in {LEDGER}"),
        "owner": (OBSERVED, f"newest owner in the finding's {LEDGER} history"),
        "expires_at": (OBSERVED, f"{EXCEPTIONS} expires_at, or the finding's current expires in {LEDGER}"),
        "recorded_at": (OBSERVED, f"{EXCEPTIONS} recorded_at, or the accepted_risk at in {LEDGER}"),
        "scanner": (OBSERVED, f"newest scanner in the finding's {LEDGER} history"),
        "rule": (OBSERVED, f"newest rule in the finding's {LEDGER} history"),
        "path": (OBSERVED, f"newest path in the finding's {LEDGER} history"),
        "severity": (OBSERVED, f"newest severity in the finding's {LEDGER} history"),
        "history": (OBSERVED, f"rows for the fingerprint in {LEDGER}"),
        "matched": (ESTIMATE, f"{WORDS} found in the finding's path and rule"),
    },
    "change": {
        "source": (OBSERVED, "the threat model this change effect projects"),
        "changed": (OBSERVED, "--changed paths and git diff --name-only BASE HEAD"),
        "touched_controls": (OBSERVED, f"{DOC} ## Enforcement mapping rows whose component or test file changed"),
        "affected_assets": (ESTIMATE, f"assets whose {WORDS} match a touched control"),
        "required_proof": (ESTIMATE, "touched controls' tests and agentos.impact_map focused test modules"),
        "unmapped_paths": (OBSERVED, "changed paths absent from agentos/architecture_modules.json"),
    },
    "affected": {
        "asset": (OBSERVED, f"{DOC} ## Trusted assets, as named in ASSETS"),
        "touched_controls": (ESTIMATE, f"touched controls whose mechanism contains one of the asset's {WORDS}"),
        "owners": (ESTIMATE, "agentos/architecture_modules.json domain owners of the touched controls' components"),
        "residual_risks": (ESTIMATE, f"{DOC} ## Residual risks containing one of the asset's words"),
        "open_exceptions": (ESTIMATE, "live exceptions and accepted risks attached to the asset"),
    },
    "control_proof": {
        "test": (OBSERVED, f"{DOC} ## Enforcement mapping Test of a touched control"),
        "module": (OBSERVED, "the test reference's file stem"),
        "reason": (OBSERVED, "the touched control the test proves"),
    },
    "focused_proof": {
        "test": (ESTIMATE, "agentos.impact_map focused_test_modules of the changed paths and their importers"),
        "module": (ESTIMATE, "agentos.impact_map focused test module"),
        "reason": (ESTIMATE, "the changed paths whose impact names the module"),
    },
}


def _marked(kind: str, row: dict) -> dict:
    """``row`` with each field's basis and inputs; an unlisted field is a KeyError."""
    fields = FIELDS[kind]
    return {**row, "basis": {key: fields[key][0] for key in row},
            "inputs": {key: fields[key][1] for key in row}}


def _section(text: str, heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}$(.*?)(?=^#{{1,2}} |\Z)", text, re.MULTILINE | re.DOTALL)
    return match.group(1) if match else ""


def _table(text: str, heading: str) -> list[list[str]]:
    rows = []
    for line in _section(text, heading).splitlines():
        found = ROW.match(line.strip())
        if found and not set(found.group(1)) <= set("-| "):
            rows.append([cell.strip() for cell in found.group(1).split("|")])
    return rows[1:]  # drop the header row


def _matched(text: str, words) -> list[str]:
    lowered = text.lower()
    return [word for word in words if word in lowered]


def _test_exists(root: Path, reference: str) -> bool:
    path, _, symbol = reference.partition("::")
    try:
        source = (root / path).read_text()
    except OSError:
        return False
    return all(re.search(rf"\b(class|def) {re.escape(part)}\b", source) for part in symbol.split(".") if part)


def _gate_modules(root: Path) -> set[str]:
    manifest = json.loads((root / "tests/gate_manifest.json").read_text())
    return {module for lane in manifest.get("canonical_lanes", []) for module in lane}


def _owners(root: Path) -> dict[str, str]:
    data = json.loads((root / "agentos/architecture_modules.json").read_text())
    return {row["path"]: row["domain_owner"] for row in data["modules"] if isinstance(row.get("domain_owner"), str)}


def threat_scenarios(root) -> list[str]:
    """Each ``## Adversaries`` bullet, its wrapped lines joined."""
    bullets: list[str] = []
    for line in _section((Path(root) / DOC).read_text(), "Adversaries").splitlines():
        if line.startswith("- "):
            bullets.append(line[2:].strip())
        elif bullets and line.strip():
            bullets[-1] += " " + line.strip()
    return bullets


def trust_boundaries(root) -> list[dict]:
    """Each distinct ``[KERNEL: ...]``/``[CODE: ...]`` label in ``## Trust boundaries``."""
    found = BOUNDARY.findall(_section((Path(root) / DOC).read_text(), "Trust boundaries"))
    return [{"label": f"{kind}: {text}", "class": kind.lower()} for kind, text in dict.fromkeys(found)]


def landing_receipts(state_dir) -> tuple[list[tuple[str, dict]], int]:
    """At most MAX_RECEIPTS landing gate receipts, newest file first, and how many exist."""
    from .release_checks import landing_receipt_path
    state = Path(state_dir)

    def modified(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    paths = sorted(state.glob(str(landing_receipt_path(state, "*").relative_to(state))), key=modified, reverse=True)
    rows = []
    for path in paths[:MAX_RECEIPTS]:
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(receipt, dict):
            rows.append((str(path.relative_to(state)), receipt))
    return rows, len(paths)


def _green(name: str, receipt: dict) -> list[str]:
    """Covered checks of a green receipt bound to its own directory; nothing for any other."""
    from .release_checks import LANDING_RECEIPT_SCHEMA
    result, binding = receipt.get("result"), receipt.get("binding")
    if (receipt.get("schema") != LANDING_RECEIPT_SCHEMA or not isinstance(result, dict)
            or not isinstance(binding, dict) or result.get("passed") is not True
            or result.get("exit_code") != 0 or not isinstance(result.get("covered_checks"), list)
            or Path(name).parent.name != binding.get("head_commit")):
        return []
    return [check for check in result["covered_checks"] if isinstance(check, str)]


def _covers(check: str, qualified: str) -> bool:
    """Whether ``check`` names ``qualified`` or a module or class above it; ``tests.test_x`` is ``test_x``."""
    check = check.removeprefix("tests.")
    return qualified == check or qualified.startswith(check + ".")


def latest_evidence(test: str, receipts, total: int | None) -> tuple[dict | None, str | None]:
    """The newest green landing receipt covering ``test``, or None and the reason."""
    path, _, symbol = test.partition("::")
    module = Path(path).stem
    if not module:
        return None, "the control names no test"
    if total is None:
        return None, "no state root was read"
    if not total:
        return None, "no landing gate receipt is in the state root"
    qualified = ".".join([module, *filter(None, symbol.split("."))])

    def recorded(row):
        result = row[1].get("result")
        value = result.get("recorded_at") if isinstance(result, dict) else None
        return value if isinstance(value, (int, float)) else float("-inf")

    for name, receipt in sorted(receipts, key=recorded, reverse=True):
        hit = next((check for check in _green(name, receipt) if _covers(check, qualified)), None)
        if hit:
            return _marked("evidence", {"candidate": receipt["binding"]["head_commit"],
                                        "recorded_at": receipt["result"].get("recorded_at"),
                                        "covered_by": hit, "receipt": name}), None
    older = f"; {total - len(receipts)} older were not read" if total > len(receipts) else ""
    return None, f"no green landing gate receipt among the {len(receipts)} newest covers {module}{older}"


def controls(root, *, state_dir=None) -> list[dict]:
    root = Path(root)
    gate, owners = _gate_modules(root), _owners(root)
    receipts, total = landing_receipts(state_dir) if state_dir is not None else ([], None)
    rows = []
    for mechanism, enforcement, component, test in _table((root / DOC).read_text(), "Enforcement mapping"):
        component_ref = (TICKS.findall(component) or [""])[0]
        test_ref = (TICKS.findall(test) or [""])[0]
        module = Path(test_ref.partition("::")[0]).stem
        evidence, reason = latest_evidence(test_ref, receipts, total)
        rows.append({"mechanism": mechanism, "class": enforcement, "component": component_ref,
                     "owner": owners.get(component_ref.partition(":")[0]),
                     "test": test_ref, "test_exists": _test_exists(root, test_ref),
                     "in_gate": module in gate, "latest_evidence": evidence, "evidence_reason": reason})
    return rows


def residual_risks(root) -> list[dict]:
    rows = _table((Path(root) / DOC).read_text(), "Residual risks")
    return [{"id": row[0], "phase": row[1], "risk": row[2], "why_accepted": row[3]} for row in rows if len(row) >= 4]


def open_exceptions(state_dir, now=None) -> list[dict]:
    """Each live security exception and accepted risk, joined to its triage history by fingerprint."""
    from .security_findings import load_exceptions
    from .security_triage import history, report
    now = time.time() if now is None else now
    past = history(state_dir)

    def finding(fingerprint):
        rows = past.get(fingerprint, [])
        newest = {key: next((row.get(key) for row in reversed(rows) if row.get(key)), None)
                  for key in ("owner", "scanner", "rule", "path", "severity")}
        return {**newest, "history": len(rows)}

    # As apply_exceptions: an unexpired row covers its fingerprint and the newest one wins.
    live = {row["fingerprint"]: row for row in load_exceptions(state_dir)
            if isinstance(row.get("fingerprint"), str)
            and isinstance(row.get("expires_at"), (int, float)) and row["expires_at"] > now}
    items = [{"kind": "security_exception", "fingerprint": fingerprint, "reason": row.get("reason"),
              "approver": row.get("approver"), "expires_at": row["expires_at"],
              "recorded_at": row.get("recorded_at"), **finding(fingerprint)}
             for fingerprint, row in sorted(live.items())]
    for row in report(state_dir, now=now):
        if row["status"] != "accepted_risk":
            continue
        rows = past[row["fingerprint"]]
        decision = next((item for item in reversed(rows)
                         if item.get("status") == "accepted_risk" and item.get("evidence")), rows[-1])
        items.append({"kind": "accepted_risk", "fingerprint": row["fingerprint"],
                      "reason": decision.get("evidence"), "approver": decision.get("actor"),
                      "expires_at": rows[-1].get("expires"), "recorded_at": decision.get("at"),
                      **finding(row["fingerprint"])})
    return items


def accountable_owner(asset: str) -> str | None:
    """The asset's explicitly assigned owner, or None when absent or blank; none is inferred."""
    owner = ACCOUNTABLE_OWNERS.get(asset)
    return owner if isinstance(owner, str) and owner.strip() else None


def unowned_assets() -> list[str]:
    """Each asset without an explicit, nonblank accountable owner."""
    return [asset for asset in ASSETS if accountable_owner(asset) is None]


def _finding(item: dict) -> str:
    """The text an exception is attached by: its finding's path and rule."""
    return f"{item['path'] or ''} {item['rule'] or ''}"


def _register(root, state_dir, now) -> tuple[list[dict], dict]:
    root = Path(root)
    every_control, risks = controls(root, state_dir=state_dir), residual_risks(root)
    scenarios, boundaries = threat_scenarios(root), trust_boundaries(root)
    exceptions = open_exceptions(state_dir, now) if state_dir is not None else []
    assets = []
    for asset, words in ASSETS.items():
        applied = [_marked("control", {**control, "matched": _matched(control["mechanism"], words)})
                   for control in every_control if _matched(control["mechanism"], words)]
        missing = [_marked("gap", {"control": control["mechanism"], "gaps": gaps}) for control in applied
                   if (gaps := [*([] if control["test_exists"] else ["its test does not exist"]),
                                *([] if control["in_gate"] else ["its test module runs in no gate lane"]),
                                *([control["evidence_reason"]] if control["latest_evidence"] is None else [])])]
        assets.append(_marked("asset", {
            "asset": asset, "words": list(words), "accountable_owner": accountable_owner(asset),
            "threat_scenarios": [_marked("scenario", {"scenario": text, "matched": _matched(text, words)})
                                 for text in scenarios if _matched(text, words)],
            "trust_boundaries": [_marked("boundary", {**row, "matched": _matched(row["label"], words)})
                                 for row in boundaries if _matched(row["label"], words)],
            "controls": applied,
            "owners": sorted({control["owner"] for control in applied if control["owner"]}),
            "missing_coverage": missing if applied else [_marked("gap", {
                "control": None, "gaps": ["no enforcement-mapping control names this asset"]})],
            "advisory_only": bool(applied) and all(control["class"] == "advisory" for control in applied),
            "residual_risks": [_marked("risk", {**risk, "matched": _matched(risk["risk"], words)})
                               for risk in risks if _matched(risk["risk"], words)],
            "open_exceptions": [_marked("exception", {**item, "matched": found}) for item in exceptions
                                if (found := _matched(_finding(item), words))],
        }))

    def unmapped(texts):
        return [text for text in texts if not any(_matched(text, words) for words in ASSETS.values())]

    return every_control, {"schema": SCHEMA, **_marked("register", {
        "source": DOC, "unowned_assets": unowned_assets(), "assets": assets,
        "unassigned_exceptions": [_marked("exception", {**item, "matched": []}) for item in exceptions
                                  if unmapped([_finding(item)])],
        "unmapped_controls": unmapped(control["mechanism"] for control in every_control),
        "unmapped_threat_scenarios": unmapped(scenarios),
        "unmapped_trust_boundaries": unmapped(row["label"] for row in boundaries),
    })}


def register(root, *, state_dir=None, now=None) -> dict:
    return _register(root, state_dir, now)[1]


def change_effect(root, paths, state_dir=None, *, now=None) -> dict:
    """The controls a change touches, the assets and residual risks behind them, and the tests it needs."""
    from .impact_map import impact
    changed = sorted(dict.fromkeys(str(path) for path in paths))
    every_control, result = _register(root, state_dir, now)
    touched = []
    for control in every_control:
        files = {control["component"].partition(":")[0], control["test"].partition("::")[0]} - {""}
        if hits := [path for path in changed if path in files]:
            touched.append(_marked("control", {**control, "touched_by": hits}))
    names = {control["mechanism"] for control in touched}
    affected = []
    for asset in result["assets"]:
        hits = [control for control in asset["controls"] if control["mechanism"] in names]
        if hits:
            affected.append(_marked("affected", {
                "asset": asset["asset"],
                "touched_controls": [_marked("control", {"mechanism": control["mechanism"],
                                                         "matched": control["matched"]}) for control in hits],
                "owners": sorted({control["owner"] for control in hits if control["owner"]}),
                "residual_risks": asset["residual_risks"], "open_exceptions": asset["open_exceptions"]}))
    proof: dict[str, dict] = {}
    for control in touched:
        row = proof.setdefault(control["test"], {"test": control["test"],
                                                 "module": Path(control["test"].partition("::")[0]).stem,
                                                 "reason": "tests the touched control: "})
        row["reason"] += ("" if row["reason"].endswith(": ") else "; ") + control["mechanism"]
    report = impact(root, changed)
    focused: dict[str, list[str]] = {}
    for row in report["paths"]:
        for module in row["tests"]:
            focused.setdefault(module, []).append(row["path"])
    return {"schema": CHANGE_SCHEMA, **_marked("change", {
        "source": DOC, "changed": changed, "touched_controls": touched, "affected_assets": affected,
        "required_proof": [*(_marked("control_proof", row) for row in proof.values()),
                           *(_marked("focused_proof", {"test": module, "module": module,
                                                       "reason": "focused test module of " + ", ".join(owners)})
                             for module, owners in sorted(focused.items()))],
        "unmapped_paths": report["unknown"],
    })}


def add_cli(sub):
    risk = sub.add_parser("risk-register", help="controls, evidence, gaps and owners for each protected asset; "
                          "fails when an asset has no accountable owner")
    risk.add_argument("--repo", type=Path, default=Path("."))
    risk.add_argument("--asset", help="only the asset whose name contains this text")
    risk.add_argument("--changed", action="append", metavar="PATH",
                      help="show the effect of changing this repository path (repeatable)")
    risk.add_argument("--base", help="with --head: show the effect of the change from BASE to HEAD")
    risk.add_argument("--head", help="with --base: show the effect of the change from BASE to HEAD")


def cli(args, out=None):
    import sys
    from . import paths
    out = out or sys.stdout
    base, head, changed = getattr(args, "base", None), getattr(args, "head", None), getattr(args, "changed", None)
    if bool(base) != bool(head):
        print("risk-register: --base and --head must be given together", file=sys.stderr)
        return 2
    if base or changed:
        from .impact_map import changed_paths
        files = [*(changed_paths(args.repo, base, head) if base else []), *(changed or [])]
        result = change_effect(args.repo, files, state_dir=paths.state_root())
        key = "affected_assets"
    else:
        result = register(args.repo, state_dir=paths.state_root())
        key = "assets"
    if args.asset:
        result[key] = [row for row in result[key] if args.asset.lower() in row["asset"].lower()]
    print(json.dumps(result, indent=2), file=out)
    unowned = unowned_assets()
    for asset in unowned:
        print(f"risk-register: asset {asset!r} has no accountable owner", file=sys.stderr)
    return 1 if unowned else 0
