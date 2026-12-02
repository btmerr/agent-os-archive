"""Wait signals and commit-bound notification grace use observed facts."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agentos.detectors import confirm_silent_park, idle_window_seconds, idle_windows
from agentos.streamview import turn_open


class DetectorLimitTests(unittest.TestCase):
    def test_default_windows_are_longer_without_execution_authority(self):
        self.assertEqual(idle_window_seconds(), 60)
        self.assertEqual(idle_windows(), 3)

    def test_silent_park_needs_grace_and_distinct_ticks_and_resets_per_commit(self):
        with TemporaryDirectory() as directory:
            self.assertFalse(confirm_silent_park(directory, 'a', True, 100))
            self.assertFalse(confirm_silent_park(directory, 'a', True, 100))
            self.assertFalse(confirm_silent_park(directory, 'a', True, 160))
            self.assertTrue(confirm_silent_park(directory, 'a', True, 220))
            self.assertFalse(confirm_silent_park(directory, 'b', True, 221))
            self.assertFalse(confirm_silent_park(directory, 'b', False, 400))
            self.assertFalse((Path(directory) / 'silent-park-episode.json').exists())
            self.assertFalse(confirm_silent_park(directory, 'b', True, 500))

    def test_recognized_open_closed_and_unobservable_engine_streams(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'stdout'
            path.write_text(json.dumps({'type': 'turn.started'}) + '\n')
            self.assertTrue(turn_open(path, 'codex'))
            with path.open('a') as stream:
                stream.write(json.dumps({'type': 'item.started', 'item': {
                    'id': 'command-1', 'type': 'command_execution'}}) + '\n')
            self.assertFalse(turn_open(path, 'codex'))
            with path.open('a') as stream:
                stream.write(json.dumps({'type': 'item.completed', 'item': {
                    'id': 'command-1', 'type': 'command_execution'}}) + '\n')
            self.assertTrue(turn_open(path, 'codex'))
            with path.open('a') as stream:
                stream.write(json.dumps({'type': 'turn.completed'}) + '\n')
            self.assertFalse(turn_open(path, 'codex'))
            path.write_text(json.dumps({'type': 'stream_event', 'event': {'type': 'message_start'}}) + '\n')
            self.assertTrue(turn_open(path, 'claude'))
            with path.open('a') as stream:
                stream.write(json.dumps({'type': 'stream_event', 'event': {'type': 'message_stop'}}) + '\n')
            self.assertFalse(turn_open(path, 'claude'))
            self.assertIsNone(turn_open(path, 'unknown-engine'))
            path.unlink(); path.symlink_to('/dev/null')
            self.assertIsNone(turn_open(path, 'claude'))
