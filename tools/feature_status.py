#!/usr/bin/env python3
"""Compute what is known about each Agent OS feature today, from evidence only.

    python3 tools/feature_status.py [--ref origin/main] [--json PATH] [--html PATH] [--offline]

For each feature in ``agentos/feature_registry.py`` it reports one state:

- on_main: every module pattern matches a file on ``--ref``;
- deployed: the deployed core commit also contains the newest change to those files;
- check_passing or check_failing: the feature's one live check, run now;
- missing: a module pattern matches no file.

It also lists the decisions waiting on an answer now and the newest commits on
``--ref``, so the page replaces the hand-kept checklist.

These states say where the code is and whether one smoke check passes. They
do not prove that a feature meets its requirements. Acceptance is
requirement-level: each roadmap item shows how many of its graph requirements
have delivered evidence. Every result carries the time it was observed.

Nothing here is typed by hand. ``--offline`` skips the core and reports only
what git shows. The core is read with the agent token and, for the graph and
the factory report, through the read-only login as the ``agentos`` user.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import html
import json
from pathlib import Path
import subprocess
import sys
from typing import Sequence
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos import feature_registry as registry  # noqa: E402
from tools import operator_core  # noqa: E402

STATES = ("check_passing", "deployed", "on_main", "check_failing", "missing")
ROADMAP_SQL = (
    "with x as (select substring(p->>'text' from '\\[Roadmap ([A-Z]+[0-9]+)\\]') as rid, p, created_at "
    "from (select convert_from(payload,'UTF8')::jsonb as p, created_at from agentos.graph_nodes "
    "where type='Idea' and convert_from(payload,'UTF8')::jsonb->>'text' like '[Roadmap %') n) "
    "select distinct on (rid) rid, coalesce(jsonb_array_length(p->'requirements'),0), "
    "coalesce(jsonb_array_length(p->'delivered_requirements'),0) from x order by rid, created_at desc")
PULSE_PROGRAM = ("import json;from pathlib import Path;from agentos.pulse import pulse_snapshot;"
                 "s=pulse_snapshot(Path('/data/agentos'));print(json.dumps({k:s.get(k) for k in "
                 "('status','reason','age_seconds')}))")


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                          check=True).stdout


def files_on(ref: str) -> tuple[str, ...]:
    return tuple(git("ls-tree", "-r", "--name-only", ref).splitlines())


def newest_change(ref: str, paths: list[str]) -> str:
    return git("log", "-1", "--format=%H", ref, "--", *paths).strip() if paths else ""


def contains(deployed: str, commit: str) -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", commit, deployed],
                          capture_output=True).returncode == 0


def fetch(path: str) -> tuple[int, dict | list | None]:
    base, token = operator_core._api()
    request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, TimeoutError, ValueError):
        return 0, None


def core_json(command: str) -> str:
    result = operator_core._core(command, run=subprocess.run)
    return result.stdout if result.returncode == 0 else ""


def live_checks(fetcher=fetch, core=core_json) -> dict[str, str]:
    """Run every named live check once: pass, fail, or unknown."""
    results: dict[str, str] = {}
    code, infra = fetcher("/api/v1/infra-status")
    infra = infra if code == 200 and isinstance(infra, dict) else None
    for name, path in (("agent_api", "/api/agent/v1/missions?limit=1"), ("jobs_api", "/api/agent/v1/jobs"),
                       ("scoreboard", "/api/agent/v1/scoreboard")):
        status, _ = fetcher(path)
        results[name] = "pass" if status == 200 else "unknown" if status == 0 else "fail"
    if infra is None:
        for name in ("e2e_check", "deploy_current", "worker_heartbeat", "watchdog_fresh"):
            results[name] = "unknown"
    else:
        deploy = infra.get("deploy") or {}
        worker = infra.get("worker") or {}
        context = (infra.get("watchdog") or {}).get("context") or {}
        runs = [run for run in (context.get("e2e_check") or {}).get("recent") or []
                if isinstance(run, dict) and run.get("outcome") != "skipped"]
        results["e2e_check"] = ("pass" if runs and runs[0].get("outcome") == "passed"
                                else "fail" if runs else "unknown")
        results["deploy_current"] = "pass" if deploy.get("deployed_commit") and not deploy.get(
            "failed_candidate") else "fail"
        age = worker.get("heartbeat_age_seconds")
        results["worker_heartbeat"] = "unknown" if age is None else "pass" if age < 300 else "fail"
        age = infra.get("watchdog_age_seconds")
        results["watchdog_fresh"] = "unknown" if age is None else "pass" if age < 600 else "fail"
    try:
        pulse = json.loads(core(f"{operator_core.LIVE_CODE} && python3 -B -c \"{PULSE_PROGRAM}\"") or "null")
    except ValueError:
        pulse = None
    results["factory_report"] = ("unknown" if not isinstance(pulse, dict)
                                 else "pass" if pulse.get("status") == "ready" else "fail")
    results["_deployed"] = (infra or {}).get("deploy", {}).get("deployed_commit") or ""
    return results


def roadmap_requirements(core=core_json) -> dict[str, tuple[int, int]]:
    """Each queued roadmap Idea's (requirements, delivered) counts in the graph."""
    rows: dict[str, tuple[int, int]] = {}
    encoded = base64.b64encode(ROADMAP_SQL.encode()).decode()
    output = core(f"echo {encoded} | base64 -d > /tmp/agentos-roadmap.sql && psql \"$(cat "
                  f"{operator_core.STATE}/readonly.dsn)\" -At -F '|' -f /tmp/agentos-roadmap.sql")
    for line in output.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            rows[parts[0]] = (int(parts[1]), int(parts[2]))
    return rows


def open_decisions(fetcher=fetch) -> list[dict] | None:
    """Cards waiting on an answer now, oldest first; None when the core cannot say."""
    code, rows = fetcher("/api/agent/v1/decisions")
    if code != 200 or not isinstance(rows, list):
        return None
    return sorted(({"title": str(row.get("title") or ""), "kind": str(row.get("kind") or "approval"),
                    "created_at": str(row.get("created_at") or "")} for row in rows if isinstance(row, dict)),
                  key=lambda row: row["created_at"])


def recent_changes(ref: str, limit: int = 15) -> list[dict]:
    """The newest commits on ``ref``."""
    lines = git("log", f"-{limit}", "--format=%cI%x09%h%x09%s", ref).splitlines()
    return [dict(zip(("at", "commit", "subject"), line.split("\t", 2)))
            for line in lines if line.count("\t") >= 2]


def compute(ref: str = "origin/main", *, checks: dict[str, str] | None = None,
            requirements: dict[str, tuple[int, int]] | None = None,
            files: Sequence | None = None, observed_at: str = "",
            decisions: list[dict] | None = None) -> dict:
    """The status of every feature and roadmap item, from the given evidence."""
    observed_at = observed_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    files = files_on(ref) if files is None else files
    checks = checks or {}
    deployed = checks.get("_deployed", "")
    features = []
    for feature in registry.FEATURES:
        matched = [path for path in files if any(fnmatchcase(path, pattern) for pattern in feature.modules)]
        missing = [pattern for pattern in feature.modules
                   if not any(fnmatchcase(path, pattern) for path in files)]
        merged = not missing
        newest = newest_change(ref, matched) if matched and deployed else ""
        live = (contains(deployed, newest) if newest else None) if deployed else None
        check = checks.get(feature.live_check, "unknown") if feature.live_check else "none"
        state = ("missing" if not merged else "check_failing" if check == "fail"
                 else "check_passing" if check == "pass" and live else "deployed" if live else "on_main")
        tracked = [item.id for item in registry.ROADMAP if item.feature == feature.id and item.audited != "done"]
        features.append({"id": feature.id, "title": feature.title, "owner": feature.owner, "state": state,
                         "merged": merged, "missing": missing, "live": live, "check": check,
                         "live_check": feature.live_check, "gap": feature.gap, "roadmap": tracked})
    roadmap = []
    for item in registry.ROADMAP:
        counts = (requirements or {}).get(item.id)
        roadmap.append({"id": item.id, "title": item.title, "audited": item.audited, "intent": item.intent,
                        "feature": item.feature, "gap": item.gap,
                        "requirements": counts[0] if counts else None,
                        "delivered": counts[1] if counts else None})
    return {"ref": ref, "ref_commit": git("rev-parse", ref).strip(), "deployed": deployed,
            "observed_at": observed_at, "decisions": decisions, "changes": recent_changes(ref),
            "checks": {key: value for key, value in checks.items() if not key.startswith("_")},
            "features": features, "roadmap": roadmap}


def render_markdown(status: dict) -> str:
    lines = ["# Agent OS feature status", "",
             f"Observed {status['observed_at']}. Main `{status['ref_commit'][:12]}`; deployed core "
             f"`{(status['deployed'] or 'unknown')[:12]}`.", "",
             "| Feature | State | Live check | Gap |", "| --- | --- | --- | --- |"]
    for row in status["features"]:
        check = f"{row['live_check']}: {row['check']}" if row["live_check"] else "none"
        lines.append(f"| {row['id']} {row['title']} | {row['state'].replace('_', ' ')} | {check} | {row['gap']} |")
    decisions = status.get("decisions")
    lines += ["", "## Open decisions", ""]
    lines += (["Unknown: the core was not read."] if decisions is None else ["None."] if not decisions
              else [f"- {row['created_at'][:16]} {row['kind']}: {row['title']}" for row in decisions])
    lines += ["", "| Roadmap item | Audited 2026-11-06 | Intent | Requirements delivered | Missing |",
              "| --- | --- | --- | --- | --- |"]
    for row in status["roadmap"]:
        counts = ("unknown" if row["requirements"] is None
                  else f"{row['delivered']} of {row['requirements']}")
        lines.append(f"| {row['id']} {row['title']} | {row['audited']} | {row['intent']} | {counts} | {row['gap']} |")
    lines += ["", "## Recent changes on main", ""]
    lines += [f"- {row['at'][:16]} `{row['commit']}` {row['subject']}" for row in status.get("changes") or []]
    return "\n".join(lines) + "\n"


def render_html(status: dict) -> str:
    def cell(value: object) -> str:
        return html.escape("" if value is None else str(value))

    feature_rows = "".join(
        f"<tr><td>{cell(row['id'])}</td><td>{cell(row['title'])}</td>"
        f"<td><span class='state {cell(row['state'])}'>{cell(row['state'].replace('_', ' '))}</span></td>"
        f"<td>{cell((row['live_check'] + ': ' + row['check']) if row['live_check'] else 'none')}</td>"
        f"<td>{cell(row['gap'])}</td></tr>" for row in status["features"])
    roadmap_rows = "".join(
        f"<tr><td>{cell(row['id'])}</td><td>{cell(row['title'])}</td><td>{cell(row['audited'])}</td>"
        f"<td>{cell(row['intent'])}</td><td>{cell('unknown' if row['requirements'] is None else str(row['delivered']) + ' of ' + str(row['requirements']))}</td>"
        f"<td>{cell(row['gap'])}</td></tr>" for row in status["roadmap"])
    decisions = status.get("decisions")
    decision_items = ("<li>Unknown: the core was not read.</li>" if decisions is None else "<li>None.</li>"
                      if not decisions else "".join(
                          f"<li><time>{cell(row['created_at'][:16].replace('T', ' '))}</time> "
                          f"{cell(row['kind'])}: {cell(row['title'])}</li>" for row in decisions))
    change_items = "".join(
        f"<li><time>{cell(row['at'][:16].replace('T', ' '))}</time> <code>{cell(row['commit'])}</code> "
        f"{cell(row['subject'])}</li>" for row in status.get("changes") or [])
    counts = {state: sum(1 for row in status["features"] if row["state"] == state) for state in STATES}
    summary = " · ".join(f"{count} {state.replace('_', ' ')}" for state, count in counts.items() if count)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agent OS feature status</title>
<style>
:root{{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a64;--line:#e4e1d8;--good:#1f7a4d;--warn:#9a6700;--bad:#b42318}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#161614;--fg:#ecebe6;--muted:#a3a29b;--line:#2f2e2a;--good:#5cc28d;--warn:#e0b450;--bad:#f07a6f}}}}
:root[data-theme="dark"]{{--bg:#161614;--fg:#ecebe6;--muted:#a3a29b;--line:#2f2e2a;--good:#5cc28d;--warn:#e0b450;--bad:#f07a6f}}
body{{background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,system-ui,sans-serif;margin:0;padding:24px 16px}}
main{{max-width:1100px;margin:0 auto}} h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 8px}}
p{{color:var(--muted);margin:0 0 12px}} .wrap{{overflow-x:auto}}
table{{border-collapse:collapse;width:100%;font-size:14px}} th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--muted);font-weight:600}} code{{font-size:13px}} ul{{padding-left:1.2em;margin:0}} li{{margin:3px 0}}
time{{color:var(--muted);font-variant-numeric:tabular-nums}}
.state{{font-weight:600}} .check_passing,.deployed{{color:var(--good)}} .on_main{{color:var(--warn)}} .check_failing,.missing{{color:var(--bad)}}
</style></head><body><main>
<h1>Agent OS feature status</h1>
<p>Computed from evidence by <code>tools/feature_status.py</code>, not typed by hand. Observed {cell(status['observed_at'])}. Main <code>{cell(status['ref_commit'][:12])}</code>; deployed core <code>{cell((status['deployed'] or 'unknown')[:12])}</code>. {cell(summary)}.</p>
<p>check passing: on the core and its one live check passes now · deployed: on the core, no live check · on main: not yet on the core · check failing: its live check fails. These say where the code is, not that a feature meets its requirements; the roadmap's delivered counts are the acceptance evidence.</p>
<h2>Open decisions</h2><ul>{decision_items}</ul>
<h2>Features</h2><div class="wrap"><table><tr><th>Id</th><th>Feature</th><th>State</th><th>Live check</th><th>Gap</th></tr>{feature_rows}</table></div>
<h2>Roadmap</h2><p>Verdicts from the 2026-11-06 delivery audit; requirement counts from the graph now.</p>
<div class="wrap"><table><tr><th>Id</th><th>Item</th><th>Audited</th><th>Intent</th><th>Delivered</th><th>Missing</th></tr>{roadmap_rows}</table></div>
<h2>Recent changes on main</h2><ul>{change_items}</ul>
</main></body></html>
"""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools/feature_status.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--html", type=Path)
    parser.add_argument("--offline", action="store_true", help="report only what git shows")
    args = parser.parse_args(argv)
    checks = {} if args.offline else live_checks()
    requirements = {} if args.offline else roadmap_requirements()
    decisions = None if args.offline else open_decisions()
    status = compute(args.ref, checks=checks, requirements=requirements, decisions=decisions)
    if args.json:
        args.json.write_text(json.dumps(status, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    if args.html:
        args.html.write_text(render_html(status), encoding="utf-8")
    print(render_markdown(status), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
