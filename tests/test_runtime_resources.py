"""High Assurance runtime resource-plan validation and application."""

import resource
import unittest
from unittest import mock

from agentos.runner import resources


class RuntimeResourcesTest(unittest.TestCase):
    def test_profile_limits_bind_the_approved_duration(self):
        with mock.patch.object(resources, "host_supported", return_value=True):
            observed = resources.requested_limits({
                "cpu_seconds_max": 60,
                "max_processes": 64,
                "max_open_files": 1024,
            }, timeout_seconds=90)
        self.assertEqual(observed, {
            "schema": resources.SCHEMA,
            "hard_deadline_seconds": 90.0,
            "cpu_seconds": 60,
            "max_processes": 64,
            "max_open_files": 1024,
            "memory_bytes": None,
        })

    def test_applied_plan_adds_process_baseline_and_clamps_inherited_limits(self):
        requested = {
            "schema": resources.SCHEMA,
            "hard_deadline_seconds": 30.0,
            "cpu_seconds": 20,
            "max_processes": 64,
            "max_open_files": 1024,
            "memory_bytes": None,
        }
        inherited = {
            resource.RLIMIT_CPU: (resource.RLIM_INFINITY, 21),
            resource.RLIMIT_NPROC: (resource.RLIM_INFINITY, 100),
            resource.RLIMIT_NOFILE: (resource.RLIM_INFINITY, 512),
        }
        with mock.patch.object(resources, "host_supported", return_value=True), \
                mock.patch.object(resources, "_uid_process_count", return_value=50), \
                mock.patch.object(
                    resources.resource, "getrlimit",
                    side_effect=lambda kind: inherited[kind]):
            applied = resources.applied_limits(requested)
        self.assertEqual(applied["cpu_soft_seconds"], 20)
        self.assertEqual(applied["cpu_hard_seconds"], 21)
        self.assertEqual(applied["process_ceiling"], 100)
        self.assertEqual(applied["process_allowance"], 64)
        self.assertEqual(applied["open_files"], 512)

    def test_application_sets_every_supported_limit(self):
        applied = {
            "schema": resources.SCHEMA,
            "hard_deadline_seconds": 30.0,
            "cpu_soft_seconds": 20,
            "cpu_hard_seconds": 21,
            "process_ceiling": 100,
            "process_allowance": 64,
            "open_files": 512,
            "memory_bytes": None,
        }
        with mock.patch.object(resources.resource, "setrlimit") as setter:
            resources.preexec(applied)()
        self.assertEqual(setter.call_args_list, [
            mock.call(resource.RLIMIT_CPU, (20, 21)),
            mock.call(resource.RLIMIT_NPROC, (100, 100)),
            mock.call(resource.RLIMIT_NOFILE, (512, 512)),
        ])

    def test_invalid_or_memory_claiming_plans_fail_closed(self):
        invalid = {
            "schema": resources.SCHEMA,
            "hard_deadline_seconds": 30.0,
            "cpu_seconds": 20,
            "max_processes": 64,
            "max_open_files": 1024,
            "memory_bytes": 1024,
        }
        with self.assertRaises(resources.ResourceLimitError):
            resources.validate(invalid)


if __name__ == "__main__":
    unittest.main()
