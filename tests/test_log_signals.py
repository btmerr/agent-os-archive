"""The core watches its own process output and signals errors that need a fix.

Hermetic: a disposable state root, the legacy graph fixture, synthesized log
lines shaped like the 2026-11-06 core log (kernel OOM kills, PostgreSQL
timeouts and lost open transactions, Python tracebacks), and one local child
process for the stdout copy. Nothing pages a real channel or touches a live
service.
"""
from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos import core_supervisor as core
from agentos import log_signals as ls
from agentos.system_health import OPERATOR_ATTENTION, answered, cards, page_condition
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import wait_until
from tests.test_infra_watchdog import wd


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


T0 = 1_800_000_000.0
MISSION = "01M7DN63VNPW91F5VF0KR4RPRP"
# Shaped like the 2026-11-14 core log: the driver's failed advance and the Brain's projection check.
ADVANCE_FAILED = ('{"driver_advance_failed": "%s", "code": null, "exception": "%s", "at": "connection.py:300", '
                  '"path": ["server.py:3619:_advance_one", "service.py:8915:poll"]}')
VERIFY_FAILED = "storage.brain_projection_mismatch project=85779d31-e9da-4952-9f7b-51600576be4f reason=verify_failed"
JOBS_STATEMENT = ("WITH active_jobs AS MATERIALIZED (SELECT j.workspace_id,j.project_id,j.id FROM job_current j "
                  "WHERE j.workspace_id=$1 AND j.project_id=$2 AND (j.status IN ('queued','running')")
JOBS_FAMILY = "WITH active_jobs AS MATERIALIZED (SELECT j.workspace_id,j.project_id,j.id FROM j"
HEADS_STATEMENT = "SELECT position   FROM journal_heads\t WHERE workspace_id='ws-1' AND n > 42 FOR UPDATE"
HEADS_FAMILY = "SELECT position FROM journal_heads WHERE workspace_id=? AND n > ? FOR UPDATE"


def pg(pid, kind, text, at="18:50:54.089"):
    return f"2026-11-14 {at} UTC [{pid}] {kind}:  {text}"


def timed_out(pid, statement):
    """One statement timeout as PostgreSQL logs it: the ERROR line, then the STATEMENT line."""
    return [pg(pid, "ERROR", "canceling statement due to statement timeout"), pg(pid, "STATEMENT", statement)]
TOKEN = "ghp_" + "Q" * 36
BEARER = "Bearer abcdefghijklmnop0123456789ZYXWVU"
FLY = "FlyV1 fm2_lJPECAAAAAAAAMSQxBBa3k9x0yMaVq+Wd4o1vRZ8"

TRACEBACK = [
    "Traceback (most recent call last):",
    '  File "/opt/agentos/agentos/brain_plane.py", line 412, in run_role',
    "    turn = self._turn(role)",
    '  File "/opt/agentos/agentos/brain_plane.py", line 120, in tick',
    "    roles = status['roles']",
    "            ~~~~~~^^^^^^^^^",
    "KeyError: 'roles'",
]
FIXTURES = {
    "startup_failure": [
        "supervisor: child worker failed (consecutive failure 3)",
        '2026-11-06 09:40:01.120 UTC [77] FATAL:  lock file "postmaster.pid" already exists',
    ],
    "oom_kill": [
        "[812345.004211] Out of memory: Killed process 48211 (python3) total-vm:9123456kB, "
        "anon-rss:7340032kB, file-rss:0kB, shmem-rss:0kB, UID:1000 pgtables:15000kB oom_score_adj:0",
        "Memory cgroup out of memory: Killed process 991 (python3)",
    ],
    "auth_refusal_rate": [
        'brain: POST /api/agent/v1/attention refused: {"error": "identity_required"}',
        "urllib.error.HTTPError: HTTP Error 403: Forbidden",
        '2026-11-06 09:41:00.001 UTC [88] FATAL:  password authentication failed for user "agentos"',
    ],
    "db_timeout_rate": [
        "2026-11-06 09:41:12.004 UTC [5121] ERROR:  canceling statement due to statement timeout",
        "2026-11-06 09:41:12.511 UTC [5130] LOG:  unexpected EOF on client connection with an open transaction",
        "2026-11-06 09:41:13.000 UTC [5131] FATAL:  terminating connection due to idle-in-transaction timeout",
        "2026-11-06 09:41:14.000 UTC [5132] ERROR:  canceling statement due to lock timeout",
        "2026-11-06 09:41:15.000 UTC [5133] ERROR:  deadlock detected",
    ],
    "memory_growth_rate": [
        "MemoryError",
        "OSError: [Errno 12] Cannot allocate memory",
        "2026-11-06 09:42:00.000 UTC [5140] ERROR:  out of memory",
    ],
    "write_path_timeout": [ADVANCE_FAILED % (MISSION, name) for name in
                           ("QueryCanceled", "OperationalError", "LockNotAvailable", "SerializationFailure")],
    "projection_verify_failing": [VERIFY_FAILED],
}
ORDINARY = [
    '{"child": "worker", "code": 0, "event": "supervisor.child_exited"}',
    "2026-11-06 09:40:00.000 UTC [64] LOG:  checkpoint starting: time",
    "2026-11-06T09:40:00+0000 ok=27/27 runway=1/3/5 age=0s",
    '{"reason": "core_auto_release_disabled", "status": "skipped"}',
    "WARNING:agentos.system_health:system health sweep degraded for deploy_gate_red: OperationalError: "
    "connection refused",
    '{"readonly_login": "skipped"}',
    "INFO agentos.worker: driver tick finished, 2 builds active",
    ADVANCE_FAILED.replace('"code": null', '"code": "storage.delivery_repository_held"') % (MISSION, "StorageError"),
    "storage.brain_projection_mismatch project=85779d31 reason=stale_cursor",
    pg(5121, "STATEMENT", "SELECT 1"),
    "",
]


class FakeKernel:
    def __init__(self):
        self.pending = []

    def read(self):
        lines, self.pending = self.pending, []
        return lines

    def status(self):
        return {"oom_counter": "vmstat", "kernel_log": "unreadable"}

    def close(self):
        pass


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class MonitorCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        # All state lives in a disposable child of the harness scratch root.
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "core").mkdir()
        self.clock = Clock()
        self.kernel = FakeKernel()
        self.out = io.BytesIO()
        self.monitor = ls.LogMonitor(self.root / "core", clock=self.clock, out=self.out, kernel=self.kernel)

    def feed(self, source, lines, *, step=0.0):
        hits = []
        for line in lines:
            hits.append(self.monitor.feed(source, line))
            self.clock.now += step
        return hits

    def state(self):
        self.monitor.flush(self.clock.now)
        return ls.read_state(self.root)


class NativeMonitorCase(MonitorCase, NativeGraphCase):
    """The monitor beside a graph on the disposable PostgreSQL fixture."""


class RingTest(MonitorCase):
    def test_ten_megabytes_of_lines_stay_inside_the_bound_and_keep_the_newest(self):
        line = "x" * 95
        total = 0
        count = 0
        while total < 10 * 1024 * 1024:
            self.monitor.feed("serve", f"{count:08d} {line}")
            total += 105
            count += 1
        ring = self.monitor.ring
        self.assertLessEqual(len(ring.lines), ls.RING_LINES)
        self.assertLessEqual(ring.chars, ls.RING_CHARS)
        self.assertEqual(ring.lines[-1][1], f"{count - 1:08d} {line}")
        self.assertNotEqual(ring.lines[0][1], f"{0:08d} {line}")
        self.assertEqual(self.monitor.lines_seen, count)
        small = ls.Ring(max_lines=10 ** 6, max_chars=50_000)
        for index in range(100_000):
            small.append("worker", f"{index:06d}" + "y" * 94)
        self.assertLessEqual(small.chars, 50_000)
        self.assertEqual(small.lines[-1][1][:6], "099999")
        self.assertEqual(len(small.lines), 500)
        long_line = "z" * (ls.LINE_CHARS * 3)
        small.append("worker", long_line)
        self.assertEqual(len(small.lines[-1][1]), ls.LINE_CHARS)

    def test_a_real_child_is_copied_to_stdout_unchanged_and_classified(self):
        script = ("import sys\n"
                  "print('worker ready', flush=True)\n"
                  "for _ in range(2):\n"
                  "    try:\n"
                  "        {}['roles']\n"
                  "    except KeyError:\n"
                  "        import traceback; traceback.print_exc(); sys.stderr.flush()\n"
                  "print('worker done', flush=True)\n")
        process = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        thread = self.monitor.attach("worker", process)
        self.assertEqual(process.wait(timeout=30), 0)
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        copied = self.out.getvalue().decode()
        self.assertIn("worker ready\n", copied)
        self.assertIn("worker done\n", copied)
        self.assertEqual(copied.count("Traceback (most recent call last):"), 2)
        signal = self.monitor.signals["traceback"]
        self.assertEqual(signal["count"], 2)
        self.assertEqual(signal["sources"], {"worker": 2})
        self.assertIn("KeyError at <string>:5 in <module>", " ".join(signal["signatures"]))
        self.assertEqual(signal["sample"][0], "Traceback (most recent call last):")
        self.assertEqual(signal["sample"][-1], "KeyError: 'roles'")

    def test_a_classifier_fault_never_stops_the_copy(self):
        stream = io.BytesIO(b"one\ntwo\nthree\n")
        with mock.patch.object(self.monitor, "feed", side_effect=RuntimeError("fixture fault")):
            self.monitor._drain("serve", stream)
        self.assertEqual(self.out.getvalue(), b"one\ntwo\nthree\n")
        self.assertEqual(self.monitor.faults, 3)
        self.assertIsNone(self.monitor.attach("serve", object()))


class ClassifierTest(MonitorCase):
    def test_each_fixture_line_maps_to_its_class_and_ordinary_lines_to_none(self):
        self.assertEqual(sorted([*FIXTURES, "traceback"]), sorted(ls.RULES))
        for name, lines in FIXTURES.items():
            for line in lines:
                self.assertEqual(ls.classify(line), name, line)
        for line in ORDINARY:
            self.assertIsNone(ls.classify(line), line)
            self.assertIsNone(self.monitor.feed("serve", line), line)

    def test_a_traceback_maps_by_exception_type_and_innermost_frame(self):
        hits = self.feed("serve", TRACEBACK)
        self.assertEqual(hits, [None] * 6 + ["traceback"])
        window = self.monitor._windows[("traceback", "KeyError at agentos/brain_plane.py:120 in tick")]
        self.assertEqual(len(window), 1)
        # A line from another thread inside the block neither ends nor breaks it.
        interleaved = TRACEBACK[:3] + ["2026-11-06 09:40:00 INFO other thread"] + TRACEBACK[3:]
        self.assertEqual(self.feed("serve", interleaved)[-1], "traceback")
        self.assertEqual(len(window), 2)
        # A statement timeout inside a traceback is neither a traceback nor counted twice:
        # db_timeout_rate counts PostgreSQL's own line for it.
        timeout = TRACEBACK[:2] + ["psycopg.errors.QueryCanceled: canceling statement due to statement timeout"]
        self.assertEqual(self.feed("worker", timeout), [None, None, None])
        self.assertNotIn(("db_timeout_rate", "db_timeout_rate"), self.monitor._windows)
        shutdown = TRACEBACK[:2] + ["KeyboardInterrupt"]
        self.assertEqual(self.feed("deploy", shutdown), [None, None, None])

    def test_client_noise_and_release_gate_output_never_count(self):
        # 2026-11-07: 34 of 58 paged tracebacks were clients hanging up or sending
        # malformed requests, and the release gate printed its proofs' tracebacks.
        hung_up = ["Traceback (most recent call last):",
                   '  File "/usr/local/lib/python3.14/socketserver.py", line 845, in write',
                   "BrokenPipeError: [Errno 32] Broken pipe"]
        malformed = ["Traceback (most recent call last):",
                     '  File "/usr/local/lib/python3.14/http/server.py", line 346, in parse_request',
                     "ValueError: invalid literal for int() with base 10: 'x'"]
        for _ in range(3):
            self.assertIsNone(self.feed("serve", hung_up)[-1])
            self.assertIsNone(self.feed("serve", malformed)[-1])
            self.assertIsNone(self.feed("deploy", TRACEBACK)[-1])
        self.assertFalse([key for key in self.monitor._windows if key[0] == "traceback"])
        # The same exception from Agent OS's own code still counts.
        ours = hung_up[:1] + ['  File "/opt/agentos/agentos/server.py", line 10, in write'] + hung_up[2:]
        self.assertEqual(self.feed("serve", ours)[-1], "traceback")


class TracebackNoiseTest(MonitorCase):
    """Replays tracebacks shaped like the 2026-11-14 core log, where log_signal.traceback was red
    in 705 of 857 watchdog lines: merge-gate test output and database waits."""

    @staticmethod
    def traceback(frames, ending):
        lines = ["Traceback (most recent call last):"]
        for path, line, function in frames:
            lines += [f'  File "{path}", line {line}, in {function}', "    call()"]
        return lines + [ending]

    def test_gate_test_output_and_database_waits_are_not_traceback_signals(self):
        gate = [
            self.traceback([("/data/agentos/deploy-candidates/0c66c58bf2cc-iujv2vxc/agentos/storage/"
                             "planning_worker.py", 125, "_run_claimed")], "KeyError: 'job'"),
            self.traceback([("/candidate/tests/test_decision_packet.py", 866, "test_remember_shows_node_offer"),
                            ("/candidate/agentos/decision_packet.py", 40, "remember")],
                           "AssertionError: 1 != 2"),
            self.traceback([("/usr/lib/python3.13/unittest/case.py", 606, "_callTestMethod"),
                            ("/opt/agentos/agentos/brain_plane.py", 120, "tick")], "KeyError: 'roles'"),
            self.traceback([("/opt/agentos/agentos/brain_plane.py", 120, "tick"),
                            ("/usr/lib/python3.13/unittest/mock.py", 1241, "_execute_mock_call")],
                           "RuntimeError: fixture"),
        ]
        waits = [self.traceback([("/opt/agentos/agentos/storage/metrics_cursor.py", 53, "execute"),
                                 ("/usr/local/lib/python3.14/site-packages/psycopg/connection.py", 300, "execute")],
                                f"psycopg.errors.{name}: {text}")
                 for name, text in (("QueryCanceled", "canceling statement due to statement timeout"),
                                    ("LockNotAvailable", "canceling statement due to lock timeout"),
                                    ("SerializationFailure", "could not serialize access due to concurrent update"),
                                    ("DeadlockDetected", "deadlock detected"))]
        for _ in range(3):
            for lines in gate + waits:
                self.assertIsNone(self.feed("serve", lines)[-1], lines[-1])
        self.assertEqual(self.state()["signals"], {})
        self.assertFalse([key for key in self.monitor._windows if key[0] == "traceback"])
        # A pool wait has no PostgreSQL line, so its ending line counts as a database timeout.
        pool = self.traceback([("/usr/local/lib/python3.14/site-packages/psycopg_pool/pool.py", 218, "getconn")],
                              "psycopg_pool.PoolTimeout: couldn't get a connection after 5.00 sec")
        self.assertEqual(self.feed("serve", pool)[-1], "db_timeout_rate")
        self.assertEqual(ls.classify("psycopg_pool.PoolTimeout: couldn't get a connection after 5.00 sec"),
                         "db_timeout_rate")
        # The core's own defect still pages.
        self.assertEqual(self.feed("serve", TRACEBACK * 2)[-1], "traceback")
        self.assertIn("traceback", self.state()["signals"])


class ThresholdTest(MonitorCase):
    REFUSAL = 'agent client: POST /api/agent/v1/missions -> 403 {"error": "identity_required"}'

    def test_nineteen_refusals_inside_five_minutes_give_no_signal_and_twenty_give_one(self):
        self.feed("serve", [self.REFUSAL] * 19, step=10)
        self.assertEqual(self.state()["signals"], {})
        self.feed("serve", [self.REFUSAL])
        signals = self.state()["signals"]
        self.assertEqual(list(signals), ["auth_refusal_rate"])
        self.assertEqual(signals["auth_refusal_rate"]["count"], 20)
        self.assertEqual(signals["auth_refusal_rate"]["first_at"], T0)
        self.assertEqual(signals["auth_refusal_rate"]["last_at"], T0 + 190)

    def test_twenty_refusals_spread_past_the_window_give_no_signal(self):
        self.feed("serve", [self.REFUSAL] * 20, step=16)  # 304 s from first to last
        self.assertEqual(self.state()["signals"], {})

    def test_one_off_noise_never_fires_and_a_flood_or_any_oom_kill_does(self):
        self.feed("serve", TRACEBACK)
        self.feed("worker", FIXTURES["db_timeout_rate"] * 1)
        self.feed("supervisor", ["supervisor: child deploy failed (consecutive failure 1)"] * 2, step=60)
        self.assertEqual(self.state()["signals"], {})
        other = [line.replace("line 120, in tick", "line 99, in other") for line in TRACEBACK]
        self.feed("serve", other)
        self.assertEqual(self.state()["signals"], {}, "two different tracebacks are not a repeat")
        self.clock.now += 300  # inside every window: 3 failures in 10 min, the same traceback in an hour
        self.feed("serve", TRACEBACK)
        self.feed("kernel", FIXTURES["oom_kill"][:1])
        self.feed("supervisor", ["supervisor: child deploy failed (consecutive failure 3)"])
        self.feed("postgres", FIXTURES["db_timeout_rate"] * 2)
        self.assertEqual(sorted(self.state()["signals"]),
                         ["db_timeout_rate", "oom_kill", "startup_failure", "traceback"])


class EventTest(NativeMonitorCase):
    def test_a_bearer_token_never_reaches_the_file_or_the_event_and_samples_stay_bounded(self):
        lines = [f"{line} Authorization: {BEARER} token={TOKEN} url=postgresql://agentos:hunter2secret@db/x {FLY}"
                 for line in FIXTURES["db_timeout_rate"]] * 6
        self.feed("postgres", lines)
        secret = TRACEBACK[:-1] + [f"KeyError: 'session {BEARER}'"]
        self.feed("serve", secret * 2)
        self.monitor.flush(self.clock.now)
        text = (self.root / "core" / ls.STATE_FILE).read_text()
        self.assertEqual(os.stat(self.root / "core" / ls.STATE_FILE).st_mode & 0o777, 0o600)
        graph = self.graph
        first = ls.retain_signals(graph, self.root)
        self.assertEqual(first["status"], "recorded")
        self.assertEqual(len(first["events"]), 2)
        self.assertEqual(ls.retain_signals(graph, self.root), {"status": "unchanged", "events": []})
        events = graph.events_with_kind_prefix(kind_prefix=ls.EVENT_KIND, creator=ls.CREATOR)
        self.assertEqual(len(events), 2)
        recorded = json.dumps([event.payload for event in events])
        for blob in (text, recorded):
            for secret_text in ("abcdefghijklmnop0123456789ZYXWVU", TOKEN, "hunter2secret",
                                "fm2_lJPECAAAAAAAAMSQxBBa3k9x0yMaVq"):
                self.assertNotIn(secret_text, blob)
        for event in events:
            self.assertEqual(event.payload["kind"], "process.log_signal")
            self.assertLessEqual(len(event.payload["sample"]), ls.SAMPLE_LINES)
            self.assertTrue(event.payload["sample"])
            self.assertTrue(all(len(line) <= ls.SAMPLE_CHARS for line in event.payload["sample"]))
        by_class = {event.payload["class"]: event.payload for event in events}
        self.assertIn("canceling statement due to statement timeout", by_class["db_timeout_rate"]["sample"][0])
        self.assertEqual(by_class["traceback"]["sample"][-1], "KeyError: 'session Bearer [REDACTED]'")


class CardTest(NativeMonitorCase):
    """One card per class per hour through system_health's existing card path."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.sent, self.cleared = [], []
        self.pager = wd.Pager(str(self.root / "infra-watchdog"), None, now_fn=self.clock,
                              send=self.send, recover=self.recover)

    def send(self, condition, message, priority="high"):
        body = wd.Pager.attention_body(condition, message, priority)
        page_condition(self.service, condition, episode=self.pager._read(condition)[2],
                       **{key: body.get(key) for key in ("message", "title", "source", "recovery_action",
                                                         "no_action_reason")})
        self.sent.append((condition, priority))
        return True

    def recover(self, condition):
        page_condition(self.service, condition, cleared=True)
        self.cleared.append(condition)
        return True

    def tick(self):
        self.monitor.flush(self.clock.now)
        findings, _ = ls.watchdog_findings(self.root, self.clock.now, supervised=True)
        wd.page_findings(self.pager, findings)
        return findings

    def open_cards(self):
        return [card for card in cards(self.graph, OPERATOR_ATTENTION) if not answered(self.graph, card)]

    def test_two_tracebacks_within_an_hour_give_one_card_and_one_after_the_hour_refreshes_it(self):
        self.feed("serve", TRACEBACK)
        self.assertIsNone(self.tick()["log_signal.traceback"], "one traceback is noise")
        self.clock.now += 60
        self.feed("serve", TRACEBACK)
        findings = self.tick()
        message = findings["log_signal.traceback"]
        for part in ("traceback: 2 lines", "2027-01-15T08:00:00Z", "2027-01-15T08:01:00Z",
                     "KeyError at agentos/brain_plane.py:120 in tick x2", "sample: KeyError: 'roles'"):
            self.assertIn(part, message)
        self.clock.now += 1800
        self.feed("serve", TRACEBACK)
        self.tick()
        self.assertEqual(self.sent, [("log_signal.traceback", "high")])
        (card,) = self.open_cards()
        self.assertEqual(card.payload["kind"], OPERATOR_ATTENTION)
        self.assertIn("[log_signal.traceback] traceback: 2 lines", card.payload["why_now"])
        self.assertIn("the log monitor only pages", card.payload["no_action_reason"])
        self.clock.now += 1900  # past the hour since the first page, still firing
        self.feed("serve", TRACEBACK)
        self.tick()
        self.assertEqual(self.sent, [("log_signal.traceback", "high"), ("log_signal.traceback", "urgent")])
        self.assertEqual([c.id for c in self.open_cards()], [card.id], "the refresh reaches the same card")
        self.clock.now += ls.QUIET_SECONDS
        self.assertIsNone(self.tick()["log_signal.traceback"])
        self.assertIn("log_signal.traceback", self.cleared)
        self.assertEqual(self.open_cards(), [], "a quiet hour withdraws the card")
        self.feed("serve", TRACEBACK * 2)
        self.tick()
        self.assertEqual(len(self.open_cards()), 1)
        self.assertNotEqual(self.open_cards()[0].id, card.id, "a new episode is a new card")

    def test_an_oom_kill_pages_on_the_next_tick_and_the_card_never_holds_an_approval(self):
        self.kernel.pending = FIXTURES["oom_kill"][:1]
        self.monitor.tick(self.clock.now)
        self.tick()
        self.assertEqual(self.sent, [("log_signal.oom_kill", "high")])
        (card,) = self.open_cards()
        self.assertIn("Killed process 48211 (python3)", card.payload["why_now"])
        from agentos.brain_progress import NON_BLOCKING_CARD_KINDS
        from agentos.delivery_cards import NOTICE_KINDS
        self.assertIn(card.payload["kind"], NON_BLOCKING_CARD_KINDS)
        self.assertIn(card.payload["kind"], NOTICE_KINDS)


class WatchdogTest(MonitorCase):
    def test_off_core_nothing_applies_and_a_silent_monitor_pages(self):
        self.assertEqual(ls.watchdog_findings(self.root, T0), ({}, {"applies": False}))
        findings, context = ls.watchdog_findings(self.root, T0, supervised=True)
        self.assertEqual(list(findings), [ls.MONITOR_SILENT])
        self.assertIn("absent", findings[ls.MONITOR_SILENT])
        self.monitor.flush(T0)
        findings, context = ls.watchdog_findings(self.root, T0 + 30, supervised=True)
        self.assertIsNone(findings[ls.MONITOR_SILENT])
        self.assertEqual(sorted(findings), sorted([ls.MONITOR_SILENT] + [f"log_signal.{n}" for n in ls.RULES]))
        self.assertEqual(context["age_seconds"], 30)
        findings, _ = ls.watchdog_findings(self.root, T0 + ls.STALE_SECONDS + 1, supervised=True)
        self.assertEqual(list(findings), [ls.MONITOR_SILENT], "a stale file neither pages nor clears classes")
        self.assertIn("last written 301 s ago", findings[ls.MONITOR_SILENT])

    def test_only_the_supervisors_own_watchdog_child_applies(self):
        ready = self.root / "core" / "watchdog-ready.json"
        ready.write_text(json.dumps({"pid": os.getpid() + 1}))
        self.assertFalse(ls._supervised(self.root))
        ready.write_text(json.dumps({"pid": os.getpid()}))
        self.assertTrue(ls._supervised(self.root))
        self.assertIn(ls.MONITOR_SILENT, ls.watchdog_findings(self.root, T0)[0])

    def test_log_conditions_repage_hourly_and_others_keep_their_rules(self):
        pager = mock.Mock()
        wd.page_findings(pager, {"log_signal.oom_kill": "oom_kill: 1 lines", "low_disk": "low",
                                 "verification_overrun.m1": "over", "undeployed_selfheal": "x",
                                 "log_signal.traceback": None})
        self.assertEqual(pager.page.call_args_list, [
            mock.call("log_signal.oom_kill", "oom_kill: 1 lines", dedupe=ls.REPAGE_SECONDS),
            mock.call("low_disk", "low"),
            mock.call("verification_overrun.m1", "over", once=True),
            mock.call("undeployed_selfheal", "x", once=True, priority="default")])
        pager.clear.assert_called_once_with("log_signal.traceback")
        self.assertIn("only pages", wd.recovery_for("log_signal.oom_kill")[1])
        self.assertIsNone(wd.recovery_for("log_signal.oom_kill")[0])


class KernelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vmstat = self.root / "vmstat"

    def counter(self, value):
        self.vmstat.write_text(f"nr_free_pages 1000\noom_kill {value}\nnr_zone_active_anon 5\n")

    def test_the_counter_alone_reports_each_new_kill_once(self):
        self.counter(5)
        kernel = ls.KernelSource(str(self.vmstat), str(self.root / "no-kmsg"))
        self.assertEqual(kernel.status(), {"oom_counter": "vmstat", "kernel_log": "unreadable"})
        self.assertEqual(kernel.read(), [])
        self.counter(7)
        lines = kernel.read()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(ls.classify(line) == "oom_kill" for line in lines))
        self.assertEqual(kernel.read(), [])

    def test_a_readable_kernel_log_names_the_process_and_is_not_counted_twice(self):
        self.counter(3)
        fifo = self.root / "kmsg"
        os.mkfifo(fifo)
        kernel = ls.KernelSource(str(self.vmstat), str(fifo))
        self.addCleanup(kernel.close)
        writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)
        self.assertEqual(kernel.status()["kernel_log"], "readable")
        self.counter(4)
        os.write(writer, b"3,812,812345004211,-;Out of memory: Killed process 48211 (python3) total-vm:9123456kB\n"
                         b" SUBSYSTEM=memory\n6,813,812345004300,-;oom_reaper: reaped process 48211 (python3)\n")
        self.assertEqual(kernel.read(), ["Out of memory: Killed process 48211 (python3) total-vm:9123456kB"])
        self.assertEqual(kernel.read(), [])
        self.counter(5)
        self.assertEqual(len(kernel.read()), 1)

    def test_no_counter_and_no_log_reads_nothing(self):
        kernel = ls.KernelSource(str(self.root / "absent"), str(self.root / "absent-kmsg"))
        self.assertEqual(kernel.status(), {"oom_counter": "unavailable", "kernel_log": "unreadable"})
        self.assertEqual(kernel.read(), [])


class SupervisorWiringTest(MonitorCase):
    def setUp(self):
        super().setUp()
        self.plan = core.make_plan(self.root / "state")
        core.validate_plan(self.plan)
        self.spawns = []

    def spawn(self, argv, **kwargs):
        process = mock.Mock(pid=100 + len(self.spawns), stdout=None)
        process.poll.return_value = None
        self.spawns.append(kwargs)
        return process

    def supervisor(self, monitor, **options):
        return core.Supervisor(self.plan, popen=self.spawn, probe=lambda *args: False, clock=self.clock,
                               sleep=lambda delay: setattr(self.clock, "now", self.clock.now + delay),
                               terminate=lambda process: None, record=lambda *a, **k: None,
                               log_monitor=monitor, **options)

    def test_children_are_piped_to_the_monitor_and_failures_feed_it(self):
        supervisor = self.supervisor(self.monitor, max_failures=3, backoff_cap=2)
        child = core.Child(**{**self.plan["children"][2], "timeout": 1.0})
        supervisor._spawn(child)
        self.assertEqual(self.spawns[0]["stdout"], subprocess.PIPE)
        self.assertEqual(self.spawns[0]["stderr"], subprocess.STDOUT)
        self.assertFalse(supervisor._restart(child))
        self.assertTrue(supervisor.stop.is_set(), "an essential child gave up")
        signal = self.state()["signals"]["startup_failure"]
        self.assertEqual(signal["count"], 3)
        self.assertEqual(signal["sample"][-1], "supervisor: child worker failed (consecutive failure 3)")

    def test_without_a_monitor_output_stays_inherited(self):
        supervisor = self.supervisor(None)
        supervisor._spawn(core.Child(**self.plan["children"][2]))
        self.assertNotIn("stdout", self.spawns[0])


class AuthorityTest(NativeMonitorCase):
    def test_the_monitor_only_pages(self):
        from agentos.monitor_registry import MONITORS
        (monitor,) = [row for row in MONITORS if row.id == "log_signals"]
        self.assertEqual(monitor.authority, "page")
        self.assertFalse(monitor.unbounded_authority)
        tree = ast.parse(Path(ls.__file__).read_text(encoding="utf-8"))
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        # ``incidents`` is the DB-free incident spool (an append-only local file).
        self.assertEqual(imported - {"__future__", "collections", "dataclasses", "json", "os", "pathlib", "re",
                                     "sys", "threading", "time", "flight_recorder", "incidents"}, set())
        called = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        self.assertFalse(called & {"kill", "killpg", "terminate", "send_signal", "Popen", "system", "run",
                                   "answer_decision", "put_edge"})
        guards = {name: mock.Mock(side_effect=AssertionError(name)) for name in ("kill", "killpg")}
        with mock.patch.multiple(os, **guards), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Popen")), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("run")):
            self.feed("kernel", FIXTURES["oom_kill"])
            self.feed("serve", TRACEBACK * 3)
            self.monitor.flush(self.clock.now)
            ls.watchdog_findings(self.root, self.clock.now, supervised=True)
            self.assertEqual(ls.retain_signals(self.graph, self.root)["status"], "recorded")
        for guard in guards.values():
            guard.assert_not_called()


class StatementFamilyTest(MonitorCase):
    def findings(self):
        self.monitor.flush(self.clock.now)
        return ls.watchdog_findings(self.root, self.clock.now, supervised=True)[0]

    def test_a_family_collapses_whitespace_literals_and_placeholders(self):
        self.assertEqual(ls.statement_family(JOBS_STATEMENT), JOBS_FAMILY)
        self.assertEqual(ls.statement_family(HEADS_STATEMENT), HEADS_FAMILY)
        self.assertEqual(ls.statement_family("SELECT 'it''s', $12, 3.5 FROM t1"), "SELECT ?, ?, ? FROM t1")
        self.assertEqual(len(ls.statement_family("SELECT " + "x," * 200)), ls.FAMILY_CHARS)

    def test_each_timeout_pairs_with_the_next_statement_of_its_own_backend(self):
        lines = [pg(10773, "ERROR", "canceling statement due to statement timeout"),
                 pg(10900, "ERROR", "canceling statement due to statement timeout"),
                 pg(10773, "CONTEXT", 'while locking tuple (0,59) in relation "journal_heads"'),
                 pg(10900, "STATEMENT", HEADS_STATEMENT),
                 "INFO agentos.worker: driver tick finished, 2 builds active",
                 pg(10773, "STATEMENT", JOBS_STATEMENT),
                 pg(10773, "STATEMENT", JOBS_STATEMENT)]  # no timeout is waiting for this one
        self.assertEqual(self.feed("postgres", lines),
                         ["db_timeout_rate", "db_timeout_rate", None, None, None, None, None])
        families = self.state()["statement_timeouts"]
        self.assertEqual(families["window_seconds"], 600)
        self.assertEqual([(row["family"], row["count"]) for row in families["families"]],
                         [(HEADS_FAMILY, 1), (JOBS_FAMILY, 1)])
        # A STATEMENT line long after its timeout belongs to some other error.
        self.feed("postgres", timed_out(5, JOBS_STATEMENT)[:1])
        self.clock.now += ls.PENDING_SECONDS + 1
        self.feed("postgres", timed_out(5, JOBS_STATEMENT)[1:])
        self.assertEqual(self.state()["statement_timeouts"]["families"][0]["count"], 1)

    def test_the_top_five_families_of_the_last_ten_minutes_reach_the_file_and_the_message(self):
        statements = [f"SELECT * FROM table_{name} WHERE id=$1" for name in "abcdefg"]
        for index, statement in enumerate(statements):
            for _ in range(index + 1):
                self.feed("postgres", timed_out(100 + index, statement))
        self.clock.now += 1
        for _ in range(8):
            self.feed("postgres", timed_out(7, JOBS_STATEMENT))  # 8 at T0+1; table_g has 7
        rows = self.state()["statement_timeouts"]["families"]
        self.assertEqual([(row["family"], row["count"]) for row in rows],
                         [(JOBS_FAMILY, 8)] + [(f"SELECT * FROM table_{n} WHERE id=?", 7 - i) for i, n in
                                               enumerate("gfed")])
        message = self.findings()["log_signal.db_timeout_rate"]
        self.assertTrue(message.startswith(
            f'db_timeout_rate: top statement timeout family in the last 600 s: "{JOBS_FAMILY}" x8; 36 lines'),
            message)
        # Ten minutes later the old timeouts have aged out of the family counts.
        self.clock.now += ls.FAMILY_WINDOW
        self.feed("postgres", timed_out(9, HEADS_STATEMENT))
        rows = self.state()["statement_timeouts"]["families"]
        self.assertEqual([(row["family"], row["count"]) for row in rows], [(HEADS_FAMILY, 1)])
        self.assertEqual(list(self.monitor._families), [HEADS_FAMILY])

    def test_families_and_pending_timeouts_stay_bounded(self):
        for index in range(ls.FAMILY_KEYS + 20):
            self.feed("postgres", timed_out(index, f"SELECT * FROM t_{'x' * index} WHERE a=$1"))
        for index in range(ls.PENDING_KEYS + 20):
            self.feed("postgres", [pg(90000 + index, "ERROR", "canceling statement due to statement timeout")])
        for _ in range(ls.FAMILY_HITS + 10):
            self.feed("postgres", timed_out(1, JOBS_STATEMENT))
        self.assertEqual(len(self.monitor._families), ls.FAMILY_KEYS)
        self.assertLessEqual(len(self.monitor._pending), ls.PENDING_KEYS)
        self.assertEqual(len(self.monitor._families[JOBS_FAMILY]["hits"]), ls.FAMILY_HITS)
        self.assertEqual(len(self.state()["statement_timeouts"]["families"]), ls.TOP_FAMILIES)


class WritePathTest(MonitorCase):
    def findings(self):
        self.monitor.flush(self.clock.now)
        return ls.watchdog_findings(self.root, self.clock.now, supervised=True)[0]

    def test_one_cancelled_driver_advance_pages_and_names_the_mission(self):
        self.assertEqual(self.feed("worker", [ADVANCE_FAILED % (MISSION, "QueryCanceled")]), ["write_path_timeout"])
        message = self.findings()["log_signal.write_path_timeout"]
        self.assertIn("write_path_timeout: a write on the driver or remedy path failed on a database timeout", message)
        self.assertIn(f"QueryCanceled in mission {MISSION} x1", message)
        self.assertIn("fires at 1 in 600 s", message)
        pager = mock.Mock()
        wd.page_findings(pager, {"log_signal.write_path_timeout": message})
        pager.page.assert_called_once_with("log_signal.write_path_timeout", message, dedupe=ls.REPAGE_SECONDS)

    def test_a_storage_error_is_not_a_write_path_timeout(self):
        line = ADVANCE_FAILED % (MISSION, "StorageError")
        self.assertEqual(self.feed("worker", [line]), [None])
        self.assertIsNone(self.findings()["log_signal.write_path_timeout"])

    def test_a_remedy_traceback_ending_in_query_canceled_is_a_write_path_timeout(self):
        remedy = ["Traceback (most recent call last):",
                  '  File "/opt/agentos/agentos/corrective_replan.py", line 88, in apply',
                  "    store.record(plan)",
                  '  File "/usr/local/lib/python3.14/site-packages/psycopg/connection.py", line 300, in execute',
                  "    raise ex.with_traceback(None)",
                  "psycopg.errors.QueryCanceled: canceling statement due to statement timeout"]
        self.assertEqual(self.feed("serve", remedy)[-1], "write_path_timeout")
        self.assertIn("QueryCanceled in a corrective_replan traceback at psycopg/connection.py:300 x1",
                      self.findings()["log_signal.write_path_timeout"])
        # The same timeout outside the remedy path is a database wait that db_timeout_rate counts.
        other = [line.replace("corrective_replan.py", "brain_plane.py") for line in remedy]
        self.assertIsNone(self.feed("serve", other)[-1])
        # A gate's test of the remedy path is test output, not a page.
        tested = [line.replace("/opt/agentos/", "/candidate/") for line in remedy]
        self.assertIsNone(self.feed("serve", tested)[-1])
        block = [line.replace("corrective_replan.py", "block_remedy.py") for line in remedy]
        self.assertEqual(self.feed("serve", block)[-1], "write_path_timeout")


class ProjectionVerifyTest(MonitorCase):
    def test_three_verify_failures_in_ten_minutes_signal_and_two_or_a_spread_do_not(self):
        self.feed("brain", [VERIFY_FAILED] * 3, step=301)  # 602 s from first to last
        self.assertEqual(self.state()["signals"], {})
        self.feed("brain", [VERIFY_FAILED] * 2)  # T0+602, T0+903, T0+903: three inside 600 s
        self.monitor.flush(self.clock.now)
        message = ls.watchdog_findings(self.root, self.clock.now, supervised=True)[0][
            "log_signal.projection_verify_failing"]
        self.assertTrue(message.startswith(
            "projection_verify_failing: 3 projection verify failures; the Brain is on history reads; "
            "memory will grow; 3 lines"), message)
        self.assertIn("top: project 85779d31 x3", message)


class IncidentTest(MonitorCase):
    def setUp(self):
        super().setUp()
        self.recorded = []
        spool = mock.Mock(record=lambda state_root, **fields: self.recorded.append((state_root, fields)))
        patcher = mock.patch.dict(sys.modules, {"agentos.incidents": spool})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_each_family_is_recorded_once_per_ten_minutes_and_each_write_path_failure_once(self):
        for _ in range(3):
            self.feed("postgres", timed_out(1, JOBS_STATEMENT))
        self.feed("postgres", timed_out(2, HEADS_STATEMENT))
        self.feed("worker", [ADVANCE_FAILED % (MISSION, "QueryCanceled")])
        self.clock.now += ls.FAMILY_WINDOW
        self.feed("postgres", timed_out(1, JOBS_STATEMENT))
        self.assertEqual({root for root, _ in self.recorded}, {self.root})
        self.assertEqual([(f["component"], f["cause"]) for _, f in self.recorded], [
            ("db_timeout", f"statement_timeout:{JOBS_FAMILY}"), ("db_timeout", f"statement_timeout:{HEADS_FAMILY}"),
            ("driver_advance", "QueryCanceled"), ("db_timeout", f"statement_timeout:{JOBS_FAMILY}")])
        self.assertEqual(self.recorded[2][1]["mission_id"], MISSION)

    def test_a_missing_or_failing_spool_never_stops_the_signal(self):
        for spool in (None, mock.Mock(record=mock.Mock(side_effect=OSError("disk full")))):
            with mock.patch.dict(sys.modules, {"agentos.incidents": spool}):
                self.assertEqual(self.feed("worker", [ADVANCE_FAILED % (MISSION, "QueryCanceled")]),
                                 ["write_path_timeout"])
                self.assertEqual(self.feed("postgres", timed_out(3, JOBS_STATEMENT)), ["db_timeout_rate", None])
        self.assertEqual(self.monitor.faults, 0)
        self.assertEqual(self.recorded, [])


class MonitorThreadTest(MonitorCase):
    def test_the_loop_survives_a_fault_and_stop_writes_a_final_state(self):
        self.kernel.read = mock.Mock(side_effect=[RuntimeError("fixture"), []] + [[]] * 100)
        with mock.patch.object(ls, "POLL_SECONDS", 0.01):
            self.monitor.start()
            wait_until(lambda: self.kernel.read.call_count >= 3,
                       describe="the monitor loop read the kernel source three times")
            self.monitor.stop()
        self.assertGreaterEqual(self.monitor.faults, 1)
        self.assertFalse(self.monitor._thread.is_alive())
        self.assertEqual(ls.read_state(self.root)["schema"], ls.SCHEMA)


if __name__ == "__main__":
    unittest.main()
