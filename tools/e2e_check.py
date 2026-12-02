"""Hourly end-to-end check of the live core (owner reset, 2026-10-28, step 2).

"Functional" means one tiny idea on the linked trial repository goes from
the queue through planning, approval, a Build, verification, review and
delivery to a merged pull request with no owner touch. Unit tests run on
fakes; every failure of the week before this check existed was in the real
setup (Fly Machines, the host catalog, restarts, output caps), so this check
runs on the live core against the real pipeline.

The infra watchdog calls ``tick`` once a minute. A tick advances one saved
state machine by at most a few API calls and never waits, so it survives a
core restart: the state lives in the state root. Results are appended to
``e2e-check-results.jsonl`` and summarized in the watchdog status that
``/api/v1/infra-status`` serves. Two failed runs in a row page the owner.

Kill switch: create ``e2e-check.disabled`` in the state root.
"""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

REPOSITORY = "btmerr/agentos-textstats-trial-20260912"
INTERVAL_SECONDS = 3600
RUN_LIMIT_SECONDS = 90 * 60
#: An owner card on the check's Build that stays this long means the
#: pipeline needed a person, which fails the run.
CARD_GRACE_SECONDS = 10 * 60
STATE = "e2e-check.json"
RESULTS = "e2e-check-results.jsonl"
DISABLED = "e2e-check.disabled"
BASE_URL = "http://127.0.0.1:4747"
PREFIX = "/api/agent/v1"
#: Planning on Claude (the Brain's Machine), the Build on Codex.
PLAN = {"engine": "claude", "execution_engine": "codex", "review_engine": "auto"}
PLANNING_KINDS = ("new_idea", "planning", "plan_queued_idea", "reply")
#: The planning engine counts as down when its last this-many finished
#: planning jobs all failed, the oldest of them within the window.
PLANNING_FAILS, PLANNING_WINDOW_SECONDS = 3, 1800
KEEP_RESULTS = 24
FAILED_STATES = {"FAILED", "CANCELLED", "RECOVERY_REQUIRED", "ALREADY_SATISFIED"}
#: A skipped start is tried again this much sooner than a full interval.
SKIP_RETRY_SECONDS = 600
#: Skipped starts in a row that page, so a long outage is never silent.
SKIPS_THAT_PAGE = 3
#: The core's release state (agentos/deploy.py CORE_RELEASE_PENDING_NAME and
#: the idle hold in continuous-deploy.json): a run started then holds the
#: release for its whole Build (2026-10-30).
PENDING_RELEASE = "fly-core-pending-release.json"
DEPLOY_STATE = "continuous-deploy.json"
#: Skips that wait on a core release. The release bounds them itself (its idle
#: hold ends after six hours) and the deploy-lag finding covers a release
#: that never comes, so they never page: a page here would block Brain
#: approvals for hours of busy drain (2026-10-31).
RELEASE_WAITS = ("a core release is pending", "the core release is waiting for idle")


class Api:
    """The core's agent API over loopback with the core's own agent token."""

    def __init__(self, token, base=BASE_URL, timeout=30):
        self.token, self.base, self.timeout = token, base, timeout

    def call(self, method, path, body=None):
        request = urllib.request.Request(
            self.base + PREFIX + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read().decode() or "{}")
            except ValueError:
                return error.code, {}


def _read(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _write(path, data):
    temporary = Path(f"{path}.tmp")
    temporary.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(temporary, path)


def repository_root(root):
    """The checkout of the linked trial repository, or None."""
    registry = _read(Path(root) / "repositories.json", {})
    entries = registry.get("repositories") if isinstance(registry, dict) else None
    for entry in (entries or {}).values():
        if isinstance(entry, dict) and entry.get("slug") == REPOSITORY and entry.get("status") == "linked":
            return entry.get("root")
    return None


def verification_commands(stamp):
    """The check's exact commands. Planners left free added `git diff --name-only HEAD`
    checks, which always fail on the committed candidate (2026-11-01 16:53Z). The tests
    are named, because readiness blocks unittest discovery: on 2026-11-05 15:37Z the
    planner asked the owner about it instead of planning, and the check failed."""
    last_line = (f"import sys; lines=open('E2E_CHECK.md',encoding='utf-8').read().splitlines(); "
                 f"sys.exit(0 if lines and lines[-1]=='check {stamp}' else 1)")
    return [["git", "diff", "--check"], ["python3", "-c", last_line],
            ["python3", "-m", "unittest", "tests.test_cli", "tests.test_counts", "-v"]]


def idea_text(now):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    return (f"End-to-end check {stamp}: append exactly one line `check {stamp}` to E2E_CHECK.md at the "
            "repository root, creating the file if it is missing. Change nothing else. "
            "verification_commands must be exactly these argv lists and no others: "
            f"{json.dumps(verification_commands(stamp))}. Do not add a check that compares against "
            "HEAD: verification runs on the committed candidate, so such a diff is always empty.")


def tick(root, now=None, api=None):
    """Advance the check by one step; returns the summary for the watchdog."""
    root, now = Path(root), time.time() if now is None else now
    if (root / DISABLED).exists():
        return {"status": "disabled"}
    state = _read(root / STATE, {})
    if api is None:
        try:
            token = (root / "agent-token").read_text().strip()
        except OSError:
            return {"status": "unconfigured", "reason": "no agent token"}
        api = Api(token)
    run = state.get("run")
    try:
        if run is None:
            if now - float(state.get("last_started") or 0) >= INTERVAL_SECONDS:
                run = _start(root, api, now, state)
        else:
            run = _advance(api, run, now)
    except (OSError, ValueError, KeyError, TypeError) as error:
        run = run or {"started_at": now, "stage": "start"}
        if not run.get("error"):
            run["error"] = f"{type(error).__name__}: {error}"[:200]
    if isinstance(run, dict) and run.get("outcome"):
        _finish(root, api, state, run, now)
        run = None
    if state.get("stale"):
        state["stale"] = _retire(api, state["stale"])
    state["run"] = run
    _write(root / STATE, state)
    return summary(state)


def skip_reason(root, api, now):
    """Why a run must not start now, or None: a known outage or a pending
    release is not a pipeline failure, and a run started then only holds the
    release (2026-10-30: runs failed for 90 minutes into a parked fleet)."""
    if (Path(root) / PENDING_RELEASE).exists():
        return RELEASE_WAITS[0]
    if (_read(Path(root) / DEPLOY_STATE, {}) or {}).get("idle_hold"):
        return RELEASE_WAITS[1]
    # The planning engine is down when its last few planning jobs all failed
    # recently: the rule of the Brain's breaker (agentos/planning_breaker.py),
    # read from the agent API's job list. /api/v1/readiness needs a browser
    # session, so the agent token got HTTP 404 there and every run skipped.
    status, jobs = api.call("GET", "/jobs?limit=50")
    if status != 200 or not isinstance(jobs, list):
        return None
    finished = sorted((job for job in jobs if isinstance(job, dict) and job.get("kind") in PLANNING_KINDS
                       and job.get("status") in ("done", "error") and job.get("finished_at")
                       and (job.get("meta") or {}).get("engine") == PLAN["engine"]),
                      key=lambda job: float(job["finished_at"]), reverse=True)[:PLANNING_FAILS]
    if (len(finished) == PLANNING_FAILS and all(job["status"] == "error" for job in finished)
            and now - float(finished[-1]["finished_at"]) <= PLANNING_WINDOW_SECONDS):
        return f"planning on {PLAN['engine']} failed {PLANNING_FAILS} times in a row"
    return None


def _start(root, api, now, state):
    checkout = repository_root(root)
    if checkout is None:
        return {"started_at": now, "stage": "start", "outcome": "failed",
                "reason": f"{REPOSITORY} is not linked on this core"}
    reason = skip_reason(root, api, now)
    if reason is not None:
        state["last_started"] = now - INTERVAL_SECONDS + SKIP_RETRY_SECONDS
        return {"started_at": now, "stage": "start", "outcome": "skipped", "reason": reason}
    state["last_started"] = now
    status, idea = api.call("POST", "/backlog", {"text": idea_text(now), "repo_root": checkout,
                                                  "tags": ["e2e-check"]})
    if status != 200 or not idea.get("id"):
        return {"started_at": now, "stage": "queue", "outcome": "failed",
                "reason": f"queue refused: HTTP {status} {str(idea)[:160]}"}
    status, job = api.call("POST", f"/backlog/{idea['id']}/plan", PLAN)
    if status != 200 or not job.get("job_id"):
        return {"started_at": now, "stage": "plan", "idea_id": idea["id"], "outcome": "failed",
                "reason": f"plan refused: HTTP {status} {str(job)[:160]}"}
    return {"started_at": now, "stage": "planning", "idea_id": idea["id"], "job_id": job["job_id"]}


def _advance(api, run, now):
    if not run.get("job_id") and not run.get("mission_id"):
        return {**run, "outcome": "failed", "reason": f"start failed: {run.get('error')}"}
    if now - run["started_at"] > RUN_LIMIT_SECONDS:
        return {**run, "outcome": "failed",
                "reason": f"no merge within {RUN_LIMIT_SECONDS // 60} min (stuck in {run.get('detail') or run['stage']})"}
    if run["stage"] == "planning":
        status, job = api.call("GET", f"/jobs/{run['job_id']}")
        result = job.get("result") or {}
        if job.get("status") == "done" and result.get("mission_id"):
            return {**run, "stage": "build", "mission_id": result["mission_id"]}
        if job.get("status") in ("error", "dismissed") and not _sweep_retries(job, now):
            code = (job.get("error") or {}).get("code")
            return {**run, "outcome": "failed", "reason": f"planning failed: {code}"}
        if job.get("status") == "done":
            return {**run, "outcome": "failed", "reason": f"planning ended without a Build: {str(result)[:160]}"}
        return {**run, "detail": f"planning {job.get('status')} attempt {job.get('attempt')}"}
    status, mission = api.call("GET", f"/missions/{run['mission_id']}")
    state = mission.get("state")
    if state == "MERGED":
        return {**run, "outcome": "passed", "reason": "merged"}
    if state in FAILED_STATES:
        return {**run, "outcome": "failed",
                "reason": f"Build {state}: {str(mission.get('blocked_reason') or '')[:160]}"}
    if state == "SPEC_READY" and not run.get("approved_at"):
        body = mission.get("mission") or {}
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
        status, approved = api.call("POST", f"/missions/{run['mission_id']}/approve", {
            "digest": mission.get("mission_digest"),
            "base_commit": (payload.get("repository") or {}).get("base_commit")})
        if status != 200:
            return {**run, "outcome": "failed", "reason": f"approval refused: HTTP {status} {str(approved)[:160]}"}
        return {**run, "approved_at": now, "detail": "approved"}
    _, cards = api.call("GET", "/decisions")
    cards = cards if isinstance(cards, list) else cards.get("decisions") or []
    for card in cards:
        if card.get("mission_id") != run["mission_id"]:
            continue
        seen = run.setdefault("cards", {})
        first = seen.setdefault(card.get("decision_id"), now)
        if now - first >= CARD_GRACE_SECONDS:
            return {**run, "outcome": "failed",
                    "reason": f"owner card for {int(now - first)} s: {str(card.get('title') or card.get('kind'))[:120]}"}
    return {**run, "detail": f"{state} {str(mission.get('blocked_reason') or '')[:80]}".strip()}


def _sweep_retries(job, now):
    """Whether the core's transient sweep will still retry this failed job.

    Any other error ends the run now instead of after 90 minutes: an owner
    retry is always offered, so retry_available alone never ended it. The
    sweep's own rule decides: a copy of it here missed that a rolled-back
    publication is never retried, so a run cut by a release waited out its
    90 minutes (2026-11-04)."""
    if job.get("status") != "error":
        return False
    from agentos.planning_retry_transient import will_retry
    return will_retry(job, now)


def _finish(root, api, state, run, now):
    mission = run.get("mission_id")
    if run["outcome"] == "failed" and mission:
        # Best effort: a stuck check Build must not hold the file the next run edits.
        status, _ = api.call("POST", f"/missions/{mission}/cancel",
                             {"reason": f"end-to-end check failed: {run.get('reason')}"[:300]})
        if status != 200:
            # A delivered (DRAFT_READY) Build cancels only as superseded, so it waits for the next pass.
            state["stale"] = (state.get("stale") or [])[-(KEEP_RESULTS - 1):] + [mission]
    if run["outcome"] == "failed" and not mission and run.get("idea_id"):
        # No Build ever existed, so nothing else closes the check's Idea: a planner
        # question left one claimed in planning for 116 hours (2026-11-05).
        try:
            api.call("POST", f"/backlog/{run['idea_id']}/retire",
                     {"reason": f"end-to-end check failed: {run.get('reason')}"[:300]})
        except OSError:
            pass
    if run["outcome"] == "passed" and mission and state.get("stale"):
        state["stale"] = _supersede(api, state["stale"], mission)
    record = {"started_at": run["started_at"], "finished_at": now, "outcome": run["outcome"],
              "reason": run.get("reason"), "stage": run.get("stage"), "idea_id": run.get("idea_id"),
              "mission_id": mission, "minutes": round((now - run["started_at"]) / 60, 1)}
    with open(Path(root) / RESULTS, "a") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
    state["recent"] = (state.get("recent") or [])[-(KEEP_RESULTS - 1):] + [record]


def _supersede(api, stale, successor):
    """Cancel each earlier check Build whose plain cancel was refused, as superseded
    by this merged check; the core's sweep then closes its pull request. Returns
    the ones to try again: a refusal is final, a server or transport error is not.
    Four delivered check Builds stayed open up to 17 hours this way (2026-11-03)."""
    kept = []
    for index, mission in enumerate(stale):
        try:
            status, _ = api.call("POST", f"/missions/{mission}/cancel", {
                "superseded_by": successor,
                "reason": {"tag": "base_moved", "note": f"a later end-to-end check merged: {successor}"}})
        except OSError:
            return kept + stale[index:]
        if status >= 500:
            kept.append(mission)
    return kept


def _retire(api, stale):
    """Send each stale check Build the plain cancel again, once a tick. A Build
    in VERIFYING refuses cancel and then delivers or fails on its own, so it
    stayed listed until a later pass superseded it. Returns the ones to keep:
    a merged or cancelled Build is done, a delivered (DRAFT_READY) one waits
    for the next pass to supersede it, and a transport error or a failed read
    keeps them for the next tick."""
    kept = []
    for index, mission in enumerate(stale):
        try:
            status, body = api.call("GET", f"/missions/{mission}")
            state = body.get("state") if status == 200 and isinstance(body, dict) else None
            if state is None or state == "DRAFT_READY":
                kept.append(mission)
                continue
            if state in ("MERGED", "CANCELLED"):
                continue
            status, _ = api.call("POST", f"/missions/{mission}/cancel",
                                 {"reason": "a stale end-to-end check Build"})
        except (OSError, ValueError):
            return kept + stale[index:]
        if status != 200:
            kept.append(mission)
    return kept


def summary(state):
    recent = state.get("recent") or []
    run = state.get("run")
    return {"status": "running" if run else "idle",
            "stage": (run or {}).get("detail") or (run or {}).get("stage"),
            "passed_in_a_row": next((i for i, item in enumerate(reversed(recent)) if item["outcome"] != "passed"),
                                    len(recent)),
            "recent": [{"outcome": item["outcome"], "minutes": item.get("minutes"), "reason": item.get("reason")}
                       for item in recent[-6:]]}


def page(summary):
    """A page when the last two finished runs both failed, naming why, or when
    the last starts were all skipped for a reason other than a release wait.
    A skip never hides the failures around it."""
    recent = [item for item in summary.get("recent") or [] if item.get("reason") not in RELEASE_WAITS]
    skipped = next((i for i, item in enumerate(reversed(recent)) if item["outcome"] != "skipped"), len(recent))
    if skipped >= SKIPS_THAT_PAGE:
        return (f"end-to-end check skipped {skipped} times in a row: "
                + str(recent[-1].get("reason"))[:160])
    ran = [item for item in recent if item["outcome"] != "skipped"]
    if len(ran) >= 2 and all(item["outcome"] == "failed" for item in ran[-2:]):
        return "end-to-end check failed twice: " + "; ".join(str(item["reason"])[:120] for item in ran[-2:])
    return None
