"""Read-only private deployment trust projection for /trust and /api/v1/trust.

One snapshot is built from evidence other components already write under the
state root, and both the page and the JSON are projections of it. Every
section is bound to the attested deployed commit and tree: evidence for a
different head is stale and absent evidence is unknown. Paths, remote URLs and
failure detail text are never copied out of the state root.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
from pathlib import Path
import re

from . import claims
from .release_checks import landing_receipt_path


TRUST_SCHEMA = "agentos-deployment-trust.v1"
#: The watchdog ticks every two minutes; /status calls it quiet after 300 s.
STALE_AFTER_SECONDS = 300
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
ENGINES = ("claude", "grok", "kimi", "muse", "opencode")
STATUSES = ("verified", "stale", "unknown", "failed")  # Ascending severity.
_DEPLOY = "continuous-deploy.json"
_WATCHDOG = "infra-watchdog/status.json"
_HEX40 = re.compile(r"[0-9a-f]{40}")
# Check, module and probe identifiers only: no separators that could carry a path.
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\[\]-]{0,199}")
_SIGNALS = {"passed": ("verified", "probe_passed"),
            "failed": ("failed", "probe_failed")}
_CERTIFICATION = ("No compliance certification is claimed. This page reports "
                  "observed deployment evidence only.")


def _read(path: Path):
    try:
        if path.stat().st_size > MAX_EVIDENCE_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _commit(value) -> str | None:
    return value if isinstance(value, str) and _HEX40.fullmatch(value) else None


def _epoch(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _names(values) -> list[str]:
    return [item for item in values or [] if isinstance(item, str) and _NAME.fullmatch(item)]


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _observation(klass, status, reason, *, at, now, bound, evidence, **extra) -> dict:
    return {"class": klass, "status": status, "reason": reason,
            "observed_at": _iso(at),
            "age_seconds": None if at is None else max(0, round(now - at)),
            "bound_to": {"commit": bound[0], "tree": bound[1]},
            "evidence": evidence, **extra}


def _worst(observations) -> dict:
    return max(observations, key=lambda item: STATUSES.index(item["status"]))


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _receipt_state(receipt, commit, tree):
    binding = _dict(receipt.get("binding"))
    head, bound_tree = binding.get("head_commit"), binding.get("tree")
    if head != commit or not isinstance(bound_tree, str) or not bound_tree:
        return "stale", "deployment_changed", tree
    if tree is not None and bound_tree != tree:
        return "stale", "deployment_changed", tree
    if _dict(receipt.get("result")).get("passed") is not True:
        return "failed", "gate_failed", bound_tree
    return "verified", "gate_passed", bound_tree


def _red(rows: list[dict], covered: list[str]) -> list[str]:
    failed = _names(row.get("check") for row in rows if row.get("passed") is not True)
    return [name for name in failed if name not in covered]


def _rows(container: dict, key: str) -> list[dict]:
    return [row for row in container.get(key) or [] if isinstance(row, dict)]


def _graded(receipt: dict, status: str, reason: str):
    """Executed and covered names, per-check grades and the section grade."""
    rows = _rows(receipt, "executed_checks")
    executed = _names(row.get("check") for row in rows)
    if status != "verified":
        return executed, [], [(name, status, reason) for name in executed], (status, reason)
    covered = _names(_dict(receipt.get("result")).get("covered_checks"))
    red = _red(rows, covered)
    grades = [(name, "verified", "check_passed") for name in covered]
    grades += [(name, "failed", "check_failed") for name in red]
    section = (("failed", "check_failed") if red else
               (status, reason) if covered else ("unknown", "coverage_missing"))
    return executed, covered, grades, section


def _release_checks(state_root: Path, commit, tree, now) -> dict:
    evidence = None if commit is None else f"verification-evidence/landing/{commit}/gate-receipt.json"
    receipt = None if commit is None else _read(landing_receipt_path(state_root, commit))
    if receipt is None:
        return _observation("release_check", "unknown", "coverage_missing", at=None, now=now,
                            bound=(commit, tree), evidence=evidence,
                            covered_checks=[], executed_checks=[], checks=[])
    status, reason, tree = _receipt_state(receipt, commit, tree)
    executed, covered, grades, section = _graded(receipt, status, reason)
    at, bound = _epoch(_dict(receipt.get("result")).get("recorded_at")), (commit, tree)
    checks = [_observation("release_check", state, why, at=at, now=now, bound=bound,
                           evidence=evidence, check=name) for name, state, why in grades]
    return _observation("release_check", *section, at=at, now=now, bound=bound,
                        evidence=evidence, covered_checks=covered,
                        executed_checks=executed, checks=checks)


def _safe(value) -> str | None:
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def _probe_entry(row: dict, commit, now, at) -> dict:
    status, reason = _SIGNALS.get(row.get("signal"), ("unknown", "probe_unavailable"))
    bound = _commit(row.get("deployed_commit"))
    if status != "unknown" and bound != commit:
        status, reason = "stale", "deployment_changed"
    return _observation("informational", status, reason, at=at, now=now, bound=(bound, None),
                        evidence=_WATCHDOG, mission_id=_safe(row.get("mission_id")),
                        probe_digest=_safe(row.get("probe_digest")))


def _probe_grade(live, at, entries, now) -> tuple[str, str]:
    if not isinstance(live, dict) or at is None:
        return "unknown", "probe_unavailable"
    if now - at > STALE_AFTER_SECONDS:
        return "stale", "probe_stale"
    if entries:
        worst = _worst(entries)
        return worst["status"], worst["reason"]
    return "unknown", "probe_unavailable" if "error" in live else "no_probes"


def _probes(state_root: Path, bound, now) -> dict:
    status_file = _read(state_root / _WATCHDOG) or {}
    live = _dict(status_file.get("context")).get("live_proof")
    at = _epoch(status_file.get("at"))
    fresh = isinstance(live, dict) and at is not None and now - at <= STALE_AFTER_SECONDS
    entries = [_probe_entry(row, bound[0], now, at)
               for row in _rows(_dict(live), "results")] if fresh else []
    return _observation("informational", *_probe_grade(live, at, entries, now), at=at, now=now,
                        bound=bound, evidence=_WATCHDOG, probes=entries)


def _failed_candidate(deploy: dict, now) -> dict | None:
    failure = deploy.get("failed_candidate")
    if not isinstance(failure, dict):
        return None
    commit, at = _commit(failure.get("commit")), _epoch(failure.get("failed_at"))
    return _observation("exception", "failed", "candidate_failed", at=at, now=now,
                        bound=(commit, None), evidence=_DEPLOY, commit=commit,
                        failed_at=_iso(at), failed_modules=_names(failure.get("failed_modules")))


def _boundaries(bound) -> dict:
    terms = [{"class": "informational", "term": term, "mechanism": entry["mechanism"],
              "observed": entry["observed"]} for term, entry in claims.LEXICON.items()]
    engines = [{"class": "informational", "engine": engine, **claims.engine_claim(engine)}
               for engine in ENGINES]
    return _observation("informational", "unknown", "declared_not_observed", at=None, now=0,
                        bound=bound, evidence=None, terms=terms, engines=engines)


def _clock() -> datetime:
    return datetime.now(timezone.utc)


def _now_epoch(now: datetime | None) -> float:
    observed = now or _clock()
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    return observed.timestamp()


def trust_snapshot(state_root: Path, *, now: datetime | None = None) -> dict:
    """Project observed deployment evidence under ``state_root`` only."""
    root, epoch = Path(state_root), _now_epoch(now)
    deploy = _read(root / _DEPLOY) or {}
    commit, proved = _commit(deploy.get("deployed_commit")), _epoch(deploy.get("proved_at"))
    release = _release_checks(root, commit, _commit(deploy.get("deployed_tree")), epoch)
    bound = (commit, release["bound_to"]["tree"])
    failed = _failed_candidate(deploy, epoch)
    deployment = _observation(
        "deployment", *(("verified", "deployment_attested") if commit and proved is not None
                        else ("unknown", "deployment_unattested")),
        at=proved, now=epoch, bound=bound, evidence=_DEPLOY, deployed_commit=commit,
        proved_at=_iso(proved), failed_candidate=None if failed is None else {
            key: failed[key] for key in ("commit", "failed_at", "failed_modules")})
    candidate = _observation(
        # Without an attested tree, the tree is only as known as the receipt binding.
        "identity", *(("verified", "bound") if all(bound) else
                      (release["status"], release["reason"]) if commit else
                      ("unknown", "deployment_unattested")),
        at=proved, now=epoch, bound=bound, evidence=_DEPLOY, commit=commit, tree=bound[1])
    worst = _worst([candidate, deployment, release])
    return {
        "schema": TRUST_SCHEMA, "candidate": candidate, "deployment": deployment,
        "release_checks": release, "probes": _probes(root, bound, epoch),
        "exceptions": {"failed_candidate": failed,
                       "host_load_deferral": {"present": "host_load_deferral" in deploy}},
        "boundaries": _boundaries(bound),
        "certification": {"status": "none", "statement": _CERTIFICATION},
        "access": {"visibility": "private", "public_sharing": "not_enabled",
                   "authorization": "browser"},
        "freshness": {"generated_at": _iso(epoch), "verdict": worst["status"],
                      "worst_reason": worst["reason"],
                      "stale_after_seconds": STALE_AFTER_SECONDS},
    }


_STYLE = """
:root { --bg:#f2efe6; --surface:#faf8f1; --well:#eae6d8; --ink:#1e241f;
  --ink2:#4c584f; --ink3:#7d8a80; --line:#d4cfbe; --acc:#0a7046; --amber:#815a00;
  --red:#a63a2e; --mono:"Commit Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace; }
@media (prefers-color-scheme: dark) { :root { --bg:#0a0f0c; --surface:#0d1410;
  --well:#08100b; --ink:#cde6d3; --ink2:#8fb39c; --ink3:#587a68; --line:#1c2a21;
  --acc:#2ee88a; --amber:#f0b45c; --red:#ff6f61; } }
* { box-sizing:border-box; min-width:0; }
body { margin:0; background:var(--bg); color:var(--ink); font-family:var(--mono);
  font-size:13.5px; line-height:1.6; }
header { padding:10px 16px 12px; border-bottom:1px solid var(--line); display:flex;
  align-items:baseline; gap:12px; flex-wrap:wrap; }
header h1 { font-size:15px; margin:0; }
a { color:var(--ink3); }
main { max-width:860px; margin:0 auto; padding:16px; }
#verdict { border:1px solid var(--line); border-radius:8px; padding:14px 16px;
  margin-bottom:16px; font-weight:700; font-size:15px; }
h2 { font-size:12px; color:var(--ink3); text-transform:uppercase;
  letter-spacing:.08em; margin:18px 0 8px; }
section { background:var(--surface); border:1px solid var(--line); border-radius:8px;
  padding:10px 12px; margin-bottom:10px; overflow-wrap:anywhere; }
.verified { color:var(--acc); } .failed { color:var(--red); }
.stale, .unknown { color:var(--amber); }
code { background:var(--well); padding:1px 5px; border-radius:4px; }
ul { margin:4px 0; padding-left:18px; }
"""
_SECTIONS = (("Candidate", "candidate", "identity"),
             ("Deployment", "deployment", "deployment"),
             ("Release checks", "release_checks", "release check"),
             ("Probes", "probes", "informational"),
             ("Boundaries", "boundaries", "informational"))


def _text(value) -> str:
    return html.escape("—" if value is None else str(value))


def _status_line(observation: dict) -> str:
    status = _text(observation.get("status"))
    bound = observation.get("bound_to") or {}
    return (f'<p><b class="{status}">{status}</b> · {_text(observation.get("reason"))}'
            f' · observed {_text(observation.get("observed_at"))}'
            f' · commit <code>{_text(bound.get("commit"))}</code>'
            f' tree <code>{_text(bound.get("tree"))}</code>'
            f' · evidence <code>{_text(observation.get("evidence"))}</code></p>')


def _items(snapshot: dict, key: str) -> list[str]:
    section = snapshot[key]
    if key == "release_checks":
        return [f'{_text(row["check"])}: {_text(row["status"])}' for row in section["checks"]]
    if key == "probes":
        return [f'{_text(row["probe_digest"])}: {_text(row["status"])} ({_text(row["reason"])})'
                for row in section["probes"]]
    if key == "boundaries":
        return ([f'{_text(row["term"])} — {_text(row["mechanism"])}; {_text(row["observed"])}'
                 for row in section["terms"]]
                + [f'{_text(row["engine"])}: {_text(row["summary"])}' for row in section["engines"]])
    return []


def _section(snapshot: dict, title: str, key: str, label: str) -> str:
    items = "".join(f"<li>{item}</li>" for item in _items(snapshot, key))
    return (f'<h2>{_text(title)} ({_text(label)})</h2><section id="{key}">'
            f'{_status_line(snapshot[key])}{f"<ul>{items}</ul>" if items else ""}</section>')


def _exceptions(snapshot: dict) -> str:
    failed = snapshot["exceptions"]["failed_candidate"]
    line = ("none" if failed is None else
            f'<code>{_text(failed["commit"])}</code> failed {_text(failed["failed_at"])}'
            f' · modules {_text(", ".join(failed["failed_modules"]) or None)}')
    deferral = "present" if snapshot["exceptions"]["host_load_deferral"]["present"] else "absent"
    return (f'<h2>Exceptions</h2><section id="exceptions"><p>Failed candidate: {line}</p>'
            f'<p>Host load deferral: {deferral}</p></section>')


def render_html(snapshot: dict) -> str:
    """Server-render the snapshot and embed it verbatim for machine readers."""
    embedded = (json.dumps(snapshot, sort_keys=True).replace("&", "\\u0026")
                .replace("<", "\\u003c").replace(">", "\\u003e"))
    fresh, access = snapshot["freshness"], snapshot["access"]
    sections = "".join(_section(snapshot, *row) for row in _SECTIONS)
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<title>Deployment trust — Agent OS</title>\n<style>{_STYLE}</style>\n</head>\n<body>\n'
        '<header><h1>Deployment trust</h1><a href="/status">status</a>'
        '<a href="/api/v1/trust">/api/v1/trust</a></header>\n<main>\n'
        f'<div id="verdict" class="{_text(fresh["verdict"])}">Verdict: {_text(fresh["verdict"])}'
        f' · {_text(fresh["worst_reason"])} · generated {_text(fresh["generated_at"])}</div>\n'
        f'{sections}{_exceptions(snapshot)}\n'
        f'<h2>Certification</h2><section id="certification"><p>'
        f'{_text(snapshot["certification"]["status"])} — '
        f'{_text(snapshot["certification"]["statement"])}</p></section>\n'
        f'<h2>Access</h2><section id="access"><p>Visibility {_text(access["visibility"])}'
        f' · public sharing {_text(access["public_sharing"])}</p></section>\n'
        f'<script type="application/json" id="trust-snapshot">{embedded}</script>\n'
        '</main>\n</body>\n</html>\n')


def get_trust_page(request, service, _parsed, _match) -> None:
    request._send_text(render_html(trust_snapshot(service.state_root)),
                       "text/html; charset=utf-8")


def get_trust_json(request, service, _parsed, _match) -> None:
    request._send_json(trust_snapshot(service.state_root))
