"""Cap lint targets graph APIs, not unrelated literals or wire values."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from agentos.limit_inventory import inspect_source, inventory

ROOT = Path(__file__).resolve().parents[1]


class LimitInventoryTests(unittest.TestCase):
    def test_invalid_graph_pages_and_selector_aliases_are_named(self):
        source = 'from agentos.storage.node_reads import select as lookup\nMAX = 100000\ng.nodes_of_type("Event", limit=MAX)\nlookup(g,"Event",limit=100000)\n'
        _, invalid = inspect_source(source, 'fixture.py')
        self.assertEqual([row['api'] for row in invalid], ['nodes_of_type', 'lookup'])

    def test_protocol_values_and_valid_probe_are_not_false_positives(self):
        source = 'from agentos.storage.node_reads import select\nSTATUS=503\nMODE=0o600\nselect(g,"Event",limit=10001)\ng.nodes_of_type("Event",limit=1000)\n'
        _, invalid = inspect_source(source, 'fixture.py')
        self.assertEqual(invalid, [])

    def test_repository_has_no_oversized_graph_page_calls(self):
        self.assertEqual(inventory(ROOT)['violations'], [])

    def test_real_cli_smoke_reports_its_scope_and_fails_invalid_calls(self):
        with TemporaryDirectory() as directory:
            root = Path(directory); (root / 'agentos').mkdir()
            (root / 'agentos/example.py').write_text('g.nodes_of_type("Event",limit=100000)\n')
            result = subprocess.run([sys.executable, '-B', '-m', 'agentos.limit_inventory',
                '--root', str(root), '--check'], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report['violations'][0]['path'], 'agentos/example.py')
        self.assertIn('Named numeric bounds', report['inventory_scope'])

    def test_census_cli_lowers_but_never_raises_the_baseline(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'agentos').mkdir(); (root / 'tests').mkdir()
            code = root / 'agentos/example.py'
            baseline = root / 'tests/test_mission_contract.py'
            code.write_text('payload.get("goal")\n')
            baseline.write_text('MISSION_GET_CEILING = 3\n')
            command = [sys.executable, '-B', '-m', 'agentos.limit_inventory', '--root', str(root), '--update-census']
            first = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(baseline.read_text(), 'MISSION_GET_CEILING = 1\n')
            code.write_text('payload.get("goal")\npayload.get("limits")\n')
            refused = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn('mission_census_grew', refused.stderr)
            self.assertEqual(baseline.read_text(), 'MISSION_GET_CEILING = 1\n')
