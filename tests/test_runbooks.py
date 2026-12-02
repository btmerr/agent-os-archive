"""Operator runbooks are indexed, complete, and name only things that exist.

Pure file checks; no network, service, or production state.
"""

import datetime
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUNBOOKS = ROOT / "docs" / "runbooks"
INDEX = RUNBOOKS / "README.md"
FIELDS = ("title", "when", "last_proven")
SECTIONS = ("## Steps", "## Verify")
_OPERATOR = re.compile(r"tools/operator\.py ([a-z][a-z-]+)")
_TOOL = re.compile(r"(tools/[\w/]+\.py)")
_REPO_PATH = re.compile(r"`((?:agentos|docs|tests|tools|corpus)/[\w./-]+\.(?:py|md|json))`")


def runbooks():
    return sorted(path for path in RUNBOOKS.glob("*.md") if path.name != "README.md")


def front_matter(text):
    if not text.startswith("---\n"):
        return {}
    block = text[4:].split("\n---\n", 1)[0]
    return dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)


def operator_commands():
    source = (ROOT / "tools" / "operator.py").read_text(encoding="utf-8")
    return set(re.findall(r'add_parser\(\s*"([a-z-]+)"', source))


class RunbookTest(unittest.TestCase):
    def test_there_are_runbooks_and_every_one_is_indexed(self):
        index = INDEX.read_text(encoding="utf-8")
        self.assertTrue(runbooks())
        for path in runbooks():
            with self.subTest(runbook=path.name):
                self.assertIn(f"]({path.name})", index)
        for link in re.findall(r"\]\(([\w.-]+\.md)\)", index):
            with self.subTest(link=link):
                self.assertTrue((RUNBOOKS / link).is_file(), link)

    def test_each_runbook_says_when_how_and_how_to_verify(self):
        today = datetime.date.today()
        for path in runbooks():
            text = path.read_text(encoding="utf-8")
            with self.subTest(runbook=path.name):
                fields = front_matter(text)
                for field in FIELDS:
                    self.assertTrue(fields.get(field, "").strip(), f"missing {field}")
                proven = datetime.date.fromisoformat(fields["last_proven"])
                self.assertLessEqual(proven, today)
                for section in SECTIONS:
                    self.assertIn(f"\n{section}\n", text)

    def test_named_commands_tools_and_paths_exist(self):
        commands = operator_commands()
        self.assertIn("core-sql", commands)
        for path in [INDEX, *runbooks()]:
            text = path.read_text(encoding="utf-8")
            with self.subTest(runbook=path.name):
                for command in _OPERATOR.findall(text):
                    self.assertIn(command, commands, f"tools/operator.py has no {command} command")
                for tool in _TOOL.findall(text):
                    self.assertTrue((ROOT / tool).is_file(), tool)
                for repo_path in _REPO_PATH.findall(text):
                    self.assertTrue((ROOT / repo_path).exists(), repo_path)

    def test_a_missing_command_would_be_caught(self):
        self.assertNotIn("no-such-command", operator_commands())
        self.assertEqual(_OPERATOR.findall("run tools/operator.py no-such-command now"),
                         ["no-such-command"])


if __name__ == "__main__":
    unittest.main()
