"""Agent OS terminal cockpit — Textual widgets.

Imported lazily by ``agentos.tui.main``; importing this module requires the
granted optional dependency ``textual`` (docs/DEPENDENCY_POLICY.md). All
non-visual logic lives in ``agentos.tui`` as pure functions.

Design: the expert terminal view of the same product (Work / Builds /
Library direction). Indigo commits and progresses, sage marks finished
truth only, amber is reserved for real decision-backed attention, red is
failure, dim is resting/stopped/unknown. Raw Mission vocabulary stays in
the Operator layer and disclosed detail.
"""

from __future__ import annotations

import asyncio

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    DataTable, Footer, Input, RichLog, Static, TabbedContent, TabPane,
)

from .tui import (
    APIError, AgentAPI, DEFAULT_ACTOR, age_label, backlog_row, burn_summary,
    decision_row, eligible_actions, event_cursor, is_history, is_needs_you,
    mission_row, repo_name, state_style, synthesize_cursor,
)

# Semantic roles (design authority 1.1.0): indigo commits/progresses,
# sage is finished truth only, amber is reserved for real Needs-you
# attention (decision-backed), red is failure, dim is everything resting.
AMBER = "#E8A33D"
SAGE = "#3FB26F"
INDIGO = "#7B7BF0"
RED = "#E5484D"
DIM = "#8A8F98"

STATE_COLORS = {"progress": INDIGO, "ready": INDIGO,
                "finished": SAGE, "failed": RED}


def markup_state(displayed: str | None) -> str:
    glyph, token, klass = state_style(displayed)
    color = STATE_COLORS.get(klass, DIM)
    return f"[{color}]{glyph} {token}[/]"


def trace_claim_label(status: str | None) -> str:
    return {
        "confirmed": "confirmed", "failed": "failed",
        "not_applicable": "not applicable",
    }.get(str(status or ""), "not recorded")


def trace_criterion_label(status: str | None) -> str:
    return {
        "supported": "criterion evidence recorded",
        "mission_evidence_recorded": "mission-level evidence only",
        "failed": "recorded evidence failed",
    }.get(str(status or ""), "evidence missing")


class ConfirmScreen(ModalScreen[bool]):
    """y/n confirmation for consequential verbs (approve, retry, answer)."""

    BINDINGS = [Binding("y", "yes", "confirm"),
                Binding("n,escape", "no", "cancel")]

    def __init__(self, prompt: str):
        super().__init__()
        self._prompt = prompt

    def compose(self) -> ComposeResult:
        yield Static(f"{self._prompt}\n\n[b]y[/b] confirm · [b]n[/b] cancel",
                     id="confirm-box")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class DecisionScreen(Screen):
    """One decision: full framing, numbered options, one answer."""

    BINDINGS = [Binding("escape", "app.pop_screen", "back")]

    def __init__(self, decision: dict):
        super().__init__()
        self.decision = decision

    def compose(self) -> ComposeResult:
        yield VerticalScroll(Static(id="decision-body"), id="decision-scroll")
        yield Footer()

    def on_mount(self) -> None:
        d = self.decision
        effects = d.get("option_effects") or {}
        lines = [
            f"[{AMBER}]■ NEEDS YOU[/] · {d.get('age_label') or ''}",
            "",
            f"[b]{d.get('title') or 'Decision'}[/b]",
            "",
        ]
        if d.get("mission_goal"):
            lines += [f"[b]{d['mission_goal']}[/b]", ""]
        if d.get("why_now"):
            lines += [str(d["why_now"]), ""]
        for index, option in enumerate(d.get("options") or [], start=1):
            marker = " (default)" if option == d.get("default") else ""
            lines.append(f"[b]{index}[/b] · {option}{marker}")
            effect = effects.get(option)
            if effect:
                lines.append(f"    [{DIM}]{effect}[/]")
        if d.get("consequence_if_ignored"):
            lines += ["", f"[{DIM}]if ignored: "
                          f"{d['consequence_if_ignored']}[/]"]
        lines += ["", f"[{DIM}]press an option number to answer · "
                      f"esc to go back[/]",
                  f"[{DIM}]operator · Decision {d.get('decision_id') or ''}"
                  f" · Mission {d.get('mission_id') or ''}[/]"]
        self.query_one("#decision-body", Static).update("\n".join(lines))

    def on_key(self, event) -> None:
        options = self.decision.get("options") or []
        if event.key.isdigit():
            index = int(event.key) - 1
            if 0 <= index < len(options):
                self.answer(options[index])

    @work
    async def answer(self, choice: str) -> None:
        goal = " ".join(str(self.decision.get("mission_goal")
                             or "this Build").split())[:60]
        confirmed = await self.app.push_screen_wait(
            ConfirmScreen(
                f"Answer '{choice}' — this resumes: {goal}"))
        if not confirmed:
            return
        app: AgentOSApp = self.app
        try:
            await app.api.post(
                f"decisions/{self.decision.get('decision_id')}/answer",
                {"choice": choice, "actor": DEFAULT_ACTOR})
        except APIError as error:
            app.flash(f"answer failed: {error.detail}", error=True)
            return
        app.flash(f"answered · {choice}")
        app.pop_screen()
        app.refresh_data()


class MissionScreen(Screen):
    """Mission detail: story, truthful actions, live stream tail."""

    BINDINGS = [Binding("escape", "app.pop_screen", "back")]

    def __init__(self, mission_id: str):
        super().__init__()
        self.mission_id = mission_id
        self.detail: dict = {}
        self.build_detail: dict = {}
        self.actions: list[dict] = []
        self._stream_count = 0

    def compose(self) -> ComposeResult:
        yield VerticalScroll(Static(id="mission-body"), id="mission-scroll")
        yield RichLog(id="mission-stream", wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.load()
        self.set_interval(3.0, self.tail)

    @work(exclusive=True)
    async def load(self) -> None:
        app: AgentOSApp = self.app
        mission_result, build_result = await asyncio.gather(
            app.api.get(f"missions/{self.mission_id}"),
            app.api.get_product(f"builds/{self.mission_id}"),
            return_exceptions=True,
        )
        if isinstance(mission_result, APIError):
            error = mission_result
            app.flash(f"mission load failed: {error.detail}", error=True)
            return
        if isinstance(mission_result, BaseException):
            raise mission_result
        self.detail = mission_result
        self.build_detail = (
            build_result if isinstance(build_result, dict) else {})
        self.actions = eligible_actions(self.detail)
        self.render_detail()
        self.tail()

    def render_detail(self) -> None:
        d = self.detail
        mission = d.get("mission") or {}
        repository = d.get("repository") or mission.get("repository") or {}
        # 1. State and current standing; 2. goal/repo; 3. the human action.
        lines = [
            markup_state(d.get("displayed_state") or d.get("state")),
            "",
            f"[b]{' '.join(str(d.get('goal') or '').split())}[/b]",
            f"[{DIM}]repo[/] {repo_name(repository.get('root'))}"
            f"  [{DIM}]updated[/] {age_label(d.get('updated_at'))}",
        ]
        if d.get("blocked_reason"):
            lines.append(f"[{DIM}]waiting on · {d['blocked_reason']}[/]")
        if self.actions:
            lines.append("")
            verbs = " · ".join(
                f"[b]{action['key']}[/b] {action['label']}"
                for action in self.actions)
            lines.append(verbs)
        # 4. Chronology.
        story = d.get("story") or []
        if story:
            lines.append("")
            for entry in story:
                at = entry.get("at")
                stamp = age_label(at) if at else "·"
                lines.append(f"[{DIM}]{stamp:>4}[/] {entry.get('text') or ''}")
        # 5. Proof: the exact bindings behind the result.
        digest = d.get("mission_digest") or mission.get("mission_digest")
        base = repository.get("base_commit")
        proof = []
        if digest:
            proof.append(f"digest {str(digest)[:23]}…")
        if base:
            proof.append(f"base {str(base)[:12]}")
        if proof:
            lines += ["", f"[{DIM}]proof · {' · '.join(proof)}[/]"]
        # 6. Derived criterion trace: missing links stay visibly missing.
        trace = self.build_detail.get("intent_trace") or {}
        criteria = trace.get("criteria") or []
        if trace:
            trace_status = str(trace.get("status") or "incomplete").upper()
            color = SAGE if trace_status == "COMPLETE" else AMBER
            lines += ["", f"[{color}]■ INTENT TRACE · {trace_status}[/]"]
            delta = trace.get("interpretation_delta") or {}
            delta_status = str(delta.get("status") or "not_recorded")
            lines.append(
                f"[{DIM}]interpretation · {delta_status.replace('_', ' ')}[/]")
            for source in trace.get("source_refs") or []:
                lines.append(
                    f"[{DIM}]source · {source.get('label') or 'Artifact'} "
                    f"{source.get('id') or '—'}[/]")
            for criterion in criteria:
                status = str(criterion.get("status") or "missing_evidence")
                glyph = "✓" if status == "supported" else "✕" \
                    if status == "failed" else "?"
                row_color = SAGE if status == "supported" else RED \
                    if status == "failed" else AMBER
                lines += [
                    "",
                    f"[{row_color}]{glyph} criterion "
                    f"{criterion.get('number') or '—'} · "
                    f"{criterion.get('label') or trace_criterion_label(status)}[/]",
                    str(criterion.get("criterion") or "Not recorded"),
                ]
                claims = criterion.get("claims") or {}
                lines.append(
                    f"[{DIM}]verification "
                    f"{trace_claim_label((claims.get('verification') or {}).get('status'))}"
                    f" · review "
                    f"{trace_claim_label((claims.get('review') or {}).get('status'))}"
                    f" · criterion result "
                    f"{trace_claim_label((claims.get('outcome') or {}).get('status'))}[/]")
                missing = criterion.get("missing_links") or []
                if missing:
                    lines.append(
                        f"[{DIM}]missing · {' · '.join(map(str, missing))}[/]")
            gaps = trace.get("missing_links") or []
            if gaps:
                lines.append(f"[{DIM}]trace gaps · {' · '.join(map(str, gaps))}[/]")
        # 7. Disclosed operator internals, clearly labeled.
        lines += [
            "",
            f"[{DIM}]operator · Mission {self.mission_id}"
            f" · engine {d.get('engine') or '—'}"
            f" · raw state {d.get('state') or '—'}[/]",
        ]
        self.query_one("#mission-body", Static).update("\n".join(lines))

    @work(exclusive=True, group="tail")
    async def tail(self) -> None:
        app: AgentOSApp = self.app
        try:
            stream = await app.api.get(f"missions/{self.mission_id}/stream")
        except APIError:
            return  # transient; detail already carries the story
        if not isinstance(stream, list):
            return
        log = self.query_one("#mission-stream", RichLog)
        for line in stream[self._stream_count:]:
            log.write(str(line))
        self._stream_count = max(self._stream_count, len(stream))

    def on_key(self, event) -> None:
        for action in self.actions:
            if event.key == action["key"]:
                if action["endpoint"] is None:
                    self.jump_to_decision()
                else:
                    self.run_action(action)
                return

    def jump_to_decision(self) -> None:
        app: AgentOSApp = self.app
        for decision in app.decisions:
            if decision.get("mission_id") == self.mission_id:
                app.push_screen(DecisionScreen(decision))
                return
        app.flash("no open decision found for this mission", error=True)

    @work
    async def run_action(self, action: dict) -> None:
        app: AgentOSApp = self.app
        if action.get("confirm"):
            confirmed = await app.push_screen_wait(
                ConfirmScreen(f"{action['label']} · {self.mission_id}?"))
            if not confirmed:
                return
        before = str(self.detail.get("displayed_state")
                     or self.detail.get("state") or "")
        try:
            await app.api.post(action["endpoint"], action["body"])
        except APIError as error:
            app.flash(
                f"{action['label']} failed: {error.detail} — nothing was "
                f"changed; retrying is safe", error=True)
            return
        # Stage 1: the request was accepted. Not the outcome.
        app.flash(f"{action['label']} · requested")
        observed = None
        for _ in range(8):
            await asyncio.sleep(3.0)
            try:
                fresh = await app.api.get(f"missions/{self.mission_id}")
            except APIError:
                continue
            state = str(fresh.get("displayed_state")
                        or fresh.get("state") or "")
            if state and state != before:
                observed = state
                self.detail = fresh
                break
        if observed:
            # Stage 2: a durable state change was actually observed.
            app.flash(f"{action['label']} · observed: {observed}")
        else:
            app.flash(
                f"{action['label']} accepted; no state change observed yet")
        self.load()
        app.refresh_data()


class AgentOSApp(App):
    """Work / History / Brain / Backlog over the agent API."""

    TITLE = "Agent OS"
    CSS = f"""
    TabbedContent {{ height: 1fr; }}
    #status-bar {{ height: 1; color: {DIM};
                   background: $surface; padding: 0 1; }}
    .section {{ color: {DIM}; text-style: bold; padding: 1 1 0 1; }}
    DataTable {{ height: auto; max-height: 14; }}
    .empty-state {{ color: {DIM}; padding: 1 2; height: auto; }}
    #mission-stream {{ height: 1fr; border-top: solid $surface; }}
    #confirm-box {{ padding: 2 4; background: $surface;
                    border: solid {AMBER}; width: auto; height: auto; }}
    ConfirmScreen {{ align: center middle; }}
    #brain-log {{ height: 1fr; min-height: 5; }}
    #backlog-table {{ max-height: 2; }}
    """

    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("r", "refresh", "refresh"),
        Binding("m", "load_older", "older history"),
        Binding("1", "show_tab('tab-builds')", "builds", show=False),
        Binding("2", "show_tab('tab-needs-you')", "needs you", show=False),
        Binding("3", "show_tab('tab-history')", "history", show=False),
        Binding("4", "show_tab('tab-operator')", "operator", show=False),
    ]

    def __init__(self, api: AgentAPI):
        super().__init__()
        self.api = api
        self._compact_layout = False
        self.decisions: list[dict] = []
        self.missions: list[dict] = []
        self.attention: list[dict] = []
        self.history: list[dict] = []
        self.backlog: list[dict] = []
        self.history_cursor: str | None = None
        self.doctor: dict = {}
        self.burn: dict = {}
        self.brain_enabled = False
        self.brain_goal_status: str | None = None
        self.last_event_age: str = "—"

    def compose(self) -> ComposeResult:
        with TabbedContent():
            with TabPane("Builds", id="tab-builds"):
                yield DataTable(id="missions-table", cursor_type="row")
                yield Static("Loading Builds…", id="missions-state",
                             classes="empty-state")
            with TabPane("Needs you", id="tab-needs-you"):
                yield Static("DECISIONS", classes="section")
                yield DataTable(id="decisions-table", cursor_type="row")
                yield Static("Loading decisions…", id="decisions-state",
                             classes="empty-state")
                yield Static("OTHER APPROVALS · RECOVERY",
                             id="attention-heading", classes="section")
                yield DataTable(id="attention-table", cursor_type="row")
                yield Static("Loading owner actions…", id="attention-state",
                             classes="empty-state")
            with TabPane("History", id="tab-history"):
                yield DataTable(id="history-table", cursor_type="row")
                yield Static("Loading History…", id="history-state",
                             classes="empty-state")
                yield Static(f"[{DIM}]m · load older[/]", classes="section")
            with TabPane("Operator", id="tab-operator"):
                yield Static(
                    "ASSISTANT · Operator: /goal · /follow-up · /steer",
                    id="brain-heading", classes="section")
                yield RichLog(id="brain-log", wrap=True, markup=True)
                yield Input(placeholder="Ask Assistant", id="brain-input")
                yield Static("BACKLOG · queues to first linked repo",
                             classes="section")
                yield DataTable(id="backlog-table", cursor_type="row")
                yield Static("Loading queued Ideas…", id="backlog-state",
                             classes="empty-state")
                yield Input(placeholder="New idea", id="idea-input")
        yield Static("connecting…", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        self._compact_layout = self.size.width < 80
        self._configure_collection_columns()
        self.query_one("#backlog-table", DataTable).add_columns(
            "idea", "repo", "age")
        self.refresh_data()
        self.refresh_brain()
        self.refresh_status()
        self.events_loop()
        self.set_interval(60.0, self.refresh_status)

    def on_resize(self, event) -> None:
        """Keep primary state and goal legible in constrained terminals."""
        compact = event.size.width < 80
        if compact == self._compact_layout or not self.is_mounted:
            return
        self._compact_layout = compact
        self._configure_collection_columns()
        self.render_tables()
        self.render_status()

    def _configure_collection_columns(self) -> None:
        mission_columns = (
            ("state", "goal", "age") if self._compact_layout
            else ("state", "goal", "repo", "engine", "age"))
        decision_columns = (
            ("decision", "age") if self._compact_layout
            else ("decision", "build", "age"))
        decisions = self.query_one("#decisions-table", DataTable)
        decisions.clear(columns=True)
        decisions.add_columns(*decision_columns)
        for table_id in (
                "attention-table", "missions-table", "history-table"):
            table = self.query_one(f"#{table_id}", DataTable)
            table.clear(columns=True)
            table.add_columns(*mission_columns)

    def _mission_cells(self, mission: dict) -> tuple:
        row = mission_row(mission)
        return (row[0], row[1], row[4]) if self._compact_layout else row

    def _decision_cells(self, decision: dict) -> tuple:
        row = decision_row(decision)
        return (row[0], row[2]) if self._compact_layout else row

    # -- data refresh ------------------------------------------------------

    @work(exclusive=True, group="refresh")
    async def refresh_data(self) -> None:
        try:
            decisions, page, backlog = await asyncio.gather(
                self.api.get("decisions"),
                self.api.get("missions", limit=100),
                self.api.get("backlog"),
            )
        except APIError as error:
            detail = error.detail or error.code
            for state_id in (
                    "missions-state", "decisions-state", "attention-state",
                    "history-state", "backlog-state"):
                state = self.query_one(f"#{state_id}", Static)
                state.update(f"Unavailable · {detail}")
                state.display = True
            self.flash(f"refresh failed: {error.detail}", error=True)
            return
        self.decisions = decisions if isinstance(decisions, list) else []
        rows = (page or {}).get("missions") or []
        decision_missions = {
            str(decision.get("mission_id")) for decision in self.decisions
            if decision.get("mission_id")}
        self.missions = [m for m in rows
                         if not is_history(m) and not is_needs_you(m)]
        self.attention = [
            m for m in rows if is_needs_you(m)
            and str(m.get("mission_id")) not in decision_missions]
        self.history = [m for m in rows if is_history(m)]
        self.history_cursor = (
            ((page or {}).get("pagination") or {}).get("next_cursor"))
        self.backlog = backlog if isinstance(backlog, list) else (
            (backlog or {}).get("ideas") or [])
        self.render_tables()
        self.render_status()

    @work(exclusive=True, group="brain-refresh")
    async def refresh_brain(self) -> None:
        log = self.query_one("#brain-log", RichLog)
        brain_input = self.query_one("#brain-input", Input)
        heading = self.query_one("#brain-heading", Static)
        self.brain_enabled = False
        self.brain_goal_status = None
        brain_input.disabled = True
        log.clear()
        log.write(f"[{DIM}]Loading Brain…[/]")
        try:
            thread = await self.api.get("brain/thread")
        except APIError as error:
            log.clear()
            log.write(f"[{RED}]Brain unavailable · "
                      f"{error.detail or error.code}[/]")
            return
        roles = (thread or {}).get("roles") or {}
        self.brain_enabled = bool((thread or {}).get("enabled"))
        brain_input.disabled = not self.brain_enabled
        if not self.brain_enabled:
            heading.update(f"[{DIM}]BRAIN OFF[/]")
            log.clear()
            log.write(
                f"[{DIM}]Brain is off. Enable it in Settings before sending "
                "messages.[/]")
            return
        heading.update(
            "ASSISTANT · Operator: /goal · /follow-up · /steer")
        assistant_entries = [
            entry for entry in (roles.get("assistant") or {}).get("entries") or []
            if entry.get("text")][-12:]
        operator = roles.get("operator") or {}
        operator_entries = [
            entry for entry in operator.get("entries") or []
            if entry.get("text")][-8:]
        log.clear()
        goal = operator.get("goal") or {}
        self.brain_goal_status = (
            str(goal.get("status")) if goal.get("status") else None)
        if goal.get("statement"):
            log.write(
                f"[{GREEN}]OPERATOR · {goal.get('status') or 'active'}[/] "
                f"{goal['statement']}")
        if operator.get("active_branch"):
            log.write(f"[{GREEN}]BRANCHED APPROACH · active[/]")
        entries = assistant_entries + operator_entries
        if not entries:
            log.write(f"[{DIM}]No current Brain activity. Ask Assistant or "
                      "use /goal … to assign Operator.[/]")
            return
        for entry in sorted(entries, key=lambda item: str(item.get("id") or "")):
            owner = (entry.get("is_owner")
                     or entry.get("role") in ("owner", "user"))
            role = str(entry.get("agent_role") or "operator").upper()
            speaker = "YOU" if owner else role
            log.write(f"[b]{speaker}[/b] "
                      f"{entry.get('summary') or entry.get('text') or ''}")
            if entry.get("branch_origin_summary"):
                log.write(f"[{DIM}]Starting from · "
                          f"{entry['branch_origin_summary']}[/]")
            if entry.get("proposal_digest"):
                log.write(f"[{DIM}]Proposal digest · "
                          f"{entry['proposal_digest']}[/]")

    @staticmethod
    def _refill(table: DataTable, rows: list[tuple], keys: list[str]) -> None:
        """Clear and refill, preserving the cursor's row identity."""
        selected = None
        if table.row_count and table.cursor_row is not None:
            try:
                selected = table.coordinate_to_cell_key(
                    (table.cursor_row, 0)).row_key.value
            except Exception:
                selected = None
        table.clear()
        for row, key in zip(rows, keys):
            table.add_row(*row, key=key)
        if selected is not None and selected in keys:
            table.move_cursor(row=keys.index(selected))

    def render_tables(self) -> None:
        self._refill(
            self.query_one("#decisions-table", DataTable),
            [self._decision_cells(d) for d in self.decisions],
            [str(d.get("decision_id")) for d in self.decisions])
        self._refill(
            self.query_one("#attention-table", DataTable),
            [self._mission_cells(m) for m in self.attention],
            [str(m.get("mission_id")) for m in self.attention])
        self._refill(
            self.query_one("#missions-table", DataTable),
            [self._mission_cells(m) for m in self.missions],
            [str(m.get("mission_id")) for m in self.missions])
        self._refill(
            self.query_one("#history-table", DataTable),
            [self._mission_cells(m) for m in self.history],
            [str(m.get("mission_id")) for m in self.history])
        backlog = self.query_one("#backlog-table", DataTable)
        backlog.clear()
        for idea in self.backlog:
            text, repo, age, idea_id = backlog_row(idea)
            backlog.add_row(text, repo, age, key=idea_id)
        self._collection_state(
            "missions-state", self.missions, "No active Builds.")
        self._collection_state(
            "decisions-state", self.decisions, "No decisions need you.")
        self._collection_state(
            "attention-state", self.attention,
            "No additional owner actions.")
        attention_visible = bool(self.attention)
        self.query_one("#attention-heading", Static).display = attention_visible
        self.query_one("#attention-table", DataTable).display = attention_visible
        self.query_one("#attention-state", Static).display = attention_visible
        self._collection_state(
            "history-state", self.history, "No settled Builds yet.")
        self._collection_state(
            "backlog-state", self.backlog, "No queued Ideas.")

    def _collection_state(
            self, widget_id: str, rows: list, empty_copy: str) -> None:
        state = self.query_one(f"#{widget_id}", Static)
        state.update(empty_copy if not rows else "")
        state.display = not rows

    @work(exclusive=True, group="status")
    async def refresh_status(self) -> None:
        try:
            self.doctor, self.burn = await asyncio.gather(
                self.api.get("doctor"), self.api.get("burn"))
        except APIError as error:
            self.set_status(f"[{RED}]✗ {self.api.base} · "
                            f"{error.detail or error.code}[/]")
            return
        self.render_status()

    def render_status(self) -> None:
        # Attention counts open Decisions only; "0 needs you" is a statement
        # about decisions, never a claim that the system is healthy.
        needs = len(self.decisions)
        needs_part = (f"[{AMBER}]■ {needs} needs you[/]" if needs
                      else f"[{DIM}]0 needs you[/]")
        primary = (
            f"{needs_part} · [{INDIGO}]{len(self.missions)} building[/] · "
            f"{len(self.attention)} awaiting owner")
        if self._compact_layout:
            self.set_status(f"{primary} · events {self.last_event_age}")
        else:
            self.set_status(
                f"{primary} · {burn_summary(self.burn)} · "
                f"events {self.last_event_age} · [{DIM}]{self.api.base}[/]")

    def set_status(self, markup: str) -> None:
        self.query_one("#status-bar", Static).update(markup)

    # -- live events -------------------------------------------------------

    @work(exclusive=True, group="events")
    async def events_loop(self) -> None:
        # Never an empty `since`: that replays all history. Start at "now".
        import time
        cursor: str | None = synthesize_cursor(int(time.time() * 1000))
        backoff = 5.0
        while True:
            try:
                params = {"limit": 100}
                if cursor:
                    params["since"] = cursor
                envelope = await self.api.get("events", **params)
                backoff = 5.0
            except APIError:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            cursor = event_cursor(envelope, cursor)
            events = (envelope or {}).get("events") or []
            if events:
                self.last_event_age = "now"
                self.refresh_data()
                self.render_status()

    # -- interactions ------------------------------------------------------

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value if event.row_key else None
        if key is None:
            return
        table_id = event.data_table.id
        if table_id == "decisions-table":
            for decision in self.decisions:
                if str(decision.get("decision_id")) == key:
                    self.push_screen(DecisionScreen(decision))
                    return
        elif table_id in ("missions-table", "history-table",
                          "attention-table"):
            self.push_screen(MissionScreen(key))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        if event.input.id == "brain-input":
            self.send_brain(text)
        elif event.input.id == "idea-input":
            self.submit_idea(text)

    @work
    async def send_brain(self, message: str) -> None:
        log = self.query_one("#brain-log", RichLog)
        if not self.brain_enabled:
            log.write(f"[{RED}]not sent · Brain is off[/]")
            return
        log.write(f"[b]YOU[/b] {message}")
        operator_commands = {
            "/goal", "/intent", "/pause", "/resume", "/complete",
            "/supersede", "/follow-up", "/followup", "/steer",
            "/steer-from",
        }
        parts = message.split(maxsplit=2)
        command = parts[0].lower() if parts else ""
        agent_role = "operator" if command in operator_commands else "assistant"
        if (command in {"/follow-up", "/followup", "/steer", "/steer-from"}
                and self.brain_goal_status != "active"):
            log.write(f"[{RED}]not sent · set an active /goal first[/]")
            return
        body = {"message": message, "agent_role": agent_role}
        if parts and parts[0].lower() == "/steer-from":
            if len(parts) < 3:
                log.write(f"[{RED}]Use /steer-from TURN_ID new approach[/]")
                return
            body = {"message": parts[2], "mode": "steer",
                    "parent_turn_id": parts[1], "agent_role": "operator"}
        try:
            accepted = await self.api.post("brain/message", body)
        except APIError as error:
            log.write(f"[{RED}]not sent · {error.detail}[/]")
            return
        classification = (accepted or {}).get("classification")
        if classification in {"follow_up", "steer"} \
                and (accepted or {}).get("queue_state") == "queued":
            label = "Approach change" if classification == "steer" else "Follow-up"
            log.write(f"[{DIM}]{label} queued until the current Build finishes.[/]")
            return
        boundary = (accepted or {}).get("turn_id")
        if boundary is None:
            self.refresh_brain()
            return
        for _ in range(15):
            await asyncio.sleep(2.0)
            try:
                thread = await self.api.get("brain/thread")
            except APIError:
                continue
            role_thread = (((thread or {}).get("roles") or {}).get(agent_role)
                           or {})
            reply = self._reply_for_turn(
                role_thread.get("entries") or [], boundary)
            if reply:
                log.write(
                    f"[b]{agent_role.upper()}[/b] "
                    f"{reply.get('summary') or reply.get('text') or ''}")
                return
        log.write(f"[{DIM}]Message recorded. Brain is still working.[/]")

    @staticmethod
    def _reply_for_turn(entries: list, boundary) -> dict | None:
        if boundary is None:
            return None
        return next((
            entry for entry in entries
            if not entry.get("is_owner")
            and entry.get("role") not in ("owner", "user")
            and entry.get("in_reply_to") == boundary
        ), None)

    @work
    async def submit_idea(self, text: str) -> None:
        try:
            repos = await self.api.get("repos")
        except APIError as error:
            self.flash(f"repos unavailable: {error.detail}", error=True)
            return
        rows = repos if isinstance(repos, list) else (
            (repos or {}).get("repositories") or [])
        roots = [row.get("root") for row in rows if row.get("root")]
        if not roots:
            self.flash("no linked repository to queue the idea to",
                       error=True)
            return
        try:
            await self.api.post("backlog", {
                "text": text, "repo_root": roots[0], "actor": DEFAULT_ACTOR})
        except APIError as error:
            self.flash(f"idea failed: {error.detail}", error=True)
            return
        self.flash(f"idea queued · {repo_name(roots[0])}")
        self.refresh_data()

    # -- actions -----------------------------------------------------------

    def action_show_tab(self, tab_id: str) -> None:
        self.query_one(TabbedContent).active = tab_id

    def action_refresh(self) -> None:
        self.refresh_data()
        self.refresh_status()

    @work
    async def _load_older(self) -> None:
        if not self.history_cursor:
            self.flash("no older pages")
            return
        try:
            page = await self.api.get("missions", limit=100,
                                      cursor=self.history_cursor)
        except APIError as error:
            self.flash(f"paging failed: {error.detail}", error=True)
            return
        rows = (page or {}).get("missions") or []
        known = {m.get("mission_id") for m in self.missions + self.history}
        self.history += [m for m in rows
                         if is_history(m) and m.get("mission_id") not in known]
        self.history_cursor = (
            ((page or {}).get("pagination") or {}).get("next_cursor"))
        self.render_tables()

    def action_load_older(self) -> None:
        self._load_older()

    def flash(self, message: str, error: bool = False) -> None:
        self.notify(message, severity="error" if error else "information",
                    timeout=6)

    async def on_unmount(self) -> None:
        await self.api.aclose()
