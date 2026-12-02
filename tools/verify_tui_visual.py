#!/usr/bin/env python3
"""Render and interaction-check the Agent OS Textual cockpit.

The fixture is deterministic and never touches the live Agent OS service.
Textual exports the terminal exactly as SVG; the selected local Chrome also
produces convenient PNG review artifacts when available.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from textual.widgets import DataTable, Static, TabbedContent

from agentos.tui_app import AgentOSApp


OUT = ROOT / "docs" / "design" / "tui-proof" / "current"
CHROME = Path(
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


class FixtureAPI:
    base = "fixture://agent-os"

    async def get(self, path: str, **params):
        del params
        if path == "decisions":
            return [{
                "decision_id": "01DECISION",
                "mission_id": "01READY",
                "title": "Approve exact specification?",
                "mission_goal": "Improve every Agent OS interface",
                "age_label": "4m",
                "options": ["approve", "request changes", "discard"],
                "default": "approve",
                "why_now": "The Build is ready for owner authorization.",
                "consequence_if_ignored": (
                    "The Build stays paused and no code runs."),
            }]
        if path == "missions":
            return {"missions": [
                self._mission(
                    "01RUN", "RUNNING",
                    "Polish native Operations decision hierarchy", "codex",
                    "2026-08-01T05:15:00Z"),
                self._mission(
                    "01READY", "SPEC_READY",
                    "Repair compact web navigation", "codex",
                    "2026-08-01T05:10:00Z"),
                self._mission(
                    "01DONE", "MERGED",
                    "Align Backlog naming across surfaces", "claude",
                    "2026-08-01T04:00:00Z"),
                self._mission(
                    "01FAIL", "FAILED",
                    "Validate push notification deep links", "codex",
                    "2026-08-01T03:00:00Z"),
            ], "pagination": {}}
        if path == "backlog":
            return {"ideas": [{
                "id": "01IDEA",
                "payload": {
                    "text": "Improve iPad keyboard navigation",
                    "repository_root": "/Users/owner/agent-os-v1",
                },
                "created_at": "2026-08-01T04:30:00Z",
            }]}
        if path == "brain/thread":
            return {"entries": [
                {"id": "t1", "role": "owner", "is_owner": True,
                 "text": "Keep focusing on iOS UX.",
                 "summary": "Keep focusing on iOS UX."},
                {"id": "t2", "role": "assistant",
                 "text": "Operations is action-first now.",
                 "summary": "Operations is action-first now."},
            ]}
        if path == "doctor":
            return {"ok": True}
        if path == "burn":
            return {"engines": {"codex": {"last_5_hours": {
                "observed_cost_usd": 1.24,
            }}}}
        if path == "events":
            await asyncio.sleep(3600)
        return {}

    @staticmethod
    def _mission(
            mission_id: str, state: str, goal: str, engine: str,
            updated_at: str) -> dict:
        return {
            "mission_id": mission_id,
            "displayed_state": state,
            "goal": goal,
            "repository": {"root": "/Users/owner/agent-os-v1"},
            "engine": engine,
            "updated_at": updated_at,
        }

    async def get_product(self, path: str, **params):
        del path, params
        return {}

    async def post(self, path: str, body=None):
        del path, body
        return {}

    async def aclose(self) -> None:
        return None


def _labels(table: DataTable) -> list[str]:
    return [column.label.plain for column in table.columns.values()]


def _plain(static: Static) -> str:
    rendered = static.render()
    return rendered.plain if hasattr(rendered, "plain") else str(rendered)


def _png(svg: Path, width: int, height: int) -> str | None:
    if not CHROME.is_file():
        return None
    png = svg.with_suffix(".png")
    subprocess.run([
        str(CHROME), "--headless", "--disable-gpu", "--hide-scrollbars",
        f"--window-size={width},{height}", f"--screenshot={png}",
        svg.as_uri(),
    ], cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
       stderr=subprocess.DEVNULL)
    return png.name


async def _capture() -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    report: dict = {"ok": False, "screenshots": [], "checks": {}}
    cases = [
        ((100, 32), [("1", "wide-builds")]),
        ((72, 24), [
            ("1", "compact-builds"),
            ("2", "compact-needs-you"),
            ("3", "compact-history"),
            ("4", "compact-operator"),
        ]),
    ]
    for size, tabs in cases:
        app = AgentOSApp(FixtureAPI())
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.4)
            compact = size[0] < 80
            labels = _labels(app.query_one("#missions-table", DataTable))
            expected = (["state", "goal", "age"] if compact else
                        ["state", "goal", "repo", "engine", "age"])
            report["checks"][f"{size[0]}_build_columns"] = labels == expected
            status = _plain(app.query_one("#status-bar", Static))
            report["checks"][f"{size[0]}_status_primary"] = all(
                phrase in status for phrase in (
                    "1 needs you", "1 building", "0 awaiting owner"))
            if compact:
                report["checks"]["compact_status_omits_secondary"] = (
                    "fixture://" not in status and "$1.24" not in status)
            for key, name in tabs:
                await pilot.press(key)
                await pilot.pause(0.1)
                active = app.query_one(TabbedContent).active
                expected_tab = {
                    "1": "tab-builds", "2": "tab-needs-you",
                    "3": "tab-history", "4": "tab-operator",
                }[key]
                report["checks"][f"{name}_shortcut"] = active == expected_tab
                svg_name = f"{name}.svg"
                svg = Path(app.save_screenshot(filename=svg_name, path=str(OUT)))
                png_name = _png(svg, size[0] * 10, size[1] * 20)
                report["screenshots"].append({
                    "surface": name,
                    "terminal": f"{size[0]}x{size[1]}",
                    "svg": svg.name,
                    "png": png_name,
                })
    report["ok"] = all(report["checks"].values())
    (OUT / "observations.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    report = asyncio.run(_capture())
    passed = sum(report["checks"].values())
    total = len(report["checks"])
    print(f"TUI visual harness: {passed}/{total} checks PASS")
    print(f"Evidence: {OUT.relative_to(ROOT)}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
