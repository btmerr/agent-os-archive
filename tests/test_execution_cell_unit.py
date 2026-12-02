"""Hermetic fake-runtime unit lane for the Linux execution cell.

Proves agentos/runner/linux_cell.py's config assembly without any container
runtime: deterministic byte-identical OCI specifications, digest/identity
binding, closed mounts, resource-limit validation, the credential-free
environment, and the negative mismatch refusals. Every write stays under a
``tempfile.TemporaryDirectory``; the candidate tree is never touched.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from agentos.execution_contract import JobEnvelope
from agentos.runner import linux_cell
from agentos.runner.linux_cell import (
    CellRefusal, PreparedInputs, build_launch_specification,
    launch_specification_bytes,
)

IMAGE_DIGEST = "sha256:" + "4" * 64
BASE_SNAPSHOT = "1" * 40
ARTIFACT_BYTES = b"input-artifact-payload"
ARTIFACT_DIGEST = linux_cell.input_artifact_digest(ARTIFACT_BYTES)


def cell_envelope(**overrides: object) -> JobEnvelope:
    values: dict[str, object] = dict(
        tenant_id="tenant-1",
        workspace_id="workspace-1",
        repository_identity="repo:agent-os",
        base_snapshot=BASE_SNAPSHOT,
        approved_mission={
            "id": "mission-1",
            "revision_digest": "sha256:" + "2" * 64,
            "approval_digest": "sha256:" + "3" * 64,
            "platform_requirement": {
                "os": "linux", "architecture": "x86_64",
                "minimum_version": None, "capabilities": ["git"],
            },
        },
        run_id="run-1",
        job_id="job-1",
        attempt_id="attempt-1",
        engine_id="codex",
        role_id="implementer-v1",
        dispatch_placement={
            "kind": "machine", "target_id": "agent-os-workers",
            "region": "lax",
        },
        image_digest=IMAGE_DIGEST,
        network_profile={"network_enabled": False,
                         "allowed_destinations": []},
        deadline="2026-09-01T00:00:00Z",
        recovery_epoch=1,
        authority={"payload": {"writable_data": {
            "granted": ["agentos/runner/linux_cell.py"], "enforced": True,
            "rationale": "approved scope",
        }}},
        resource_limits={
            "cpu_millis": 60_000, "memory_bytes": 1_000_000_000,
            "disk_bytes": 2_000_000_000, "network_egress_bytes": 0,
        },
        prompt_digest="sha256:" + "5" * 64,
        input_artifact_digests=[ARTIFACT_DIGEST],
        idempotency_key="idem-1",
    )
    values.update(overrides)
    return JobEnvelope.create(**values)


def valid_limits() -> dict[str, int]:
    return {"cpu_millicores": 2_000, "memory_bytes": 2 * 1024**3,
            "pids_max": 256, "io_weight": 100}


PAYLOAD = ["/usr/bin/git", "status"]


class CellCase(unittest.TestCase):
    """Shared temp-root fixture: prepared host material for one launch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        for name in ("image", "repo", "workspace", "run", "scratch"):
            (self.root / name).mkdir()
        self.artifact = self.root / "artifact.bin"
        self.artifact.write_bytes(ARTIFACT_BYTES)
        self.envelope = cell_envelope()

    def inputs(self, **overrides: object) -> PreparedInputs:
        values: dict[str, object] = dict(
            image_root=self.root / "image",
            image_digest=IMAGE_DIGEST,
            repository_snapshot=self.root / "repo",
            repository_snapshot_digest=BASE_SNAPSHOT,
            workspace=self.root / "workspace",
            workspace_id="workspace-1",
            run_dir=self.root / "run",
            run_id="run-1",
            scratch=self.root / "scratch",
            input_artifacts={ARTIFACT_DIGEST: self.artifact},
            host_uid=501,
            host_gid=501,
        )
        values.update(overrides)
        return PreparedInputs(**values)

    def build(self, envelope=None, inputs=None, **kwargs) -> dict:
        kwargs.setdefault("payload_argv", PAYLOAD)
        kwargs.setdefault("limits", valid_limits())
        return build_launch_specification(
            envelope or self.envelope, inputs or self.inputs(), **kwargs)

    def refusal(self, code: str, envelope=None, inputs=None, **kwargs) -> None:
        with self.assertRaises(CellRefusal) as caught:
            self.build(envelope, inputs, **kwargs)
        self.assertEqual(caught.exception.code, code)


class DeterministicSpecTest(CellCase):
    def test_same_envelope_and_inputs_yield_byte_identical_specs(self):
        first = launch_specification_bytes(
            self.envelope, self.inputs(), payload_argv=PAYLOAD,
            limits=valid_limits())
        second = launch_specification_bytes(
            self.envelope, self.inputs(), payload_argv=PAYLOAD,
            limits=valid_limits())
        self.assertEqual(first, second)

    def test_annotations_bind_every_launch_identity(self):
        notes = self.build()["annotations"]
        self.assertEqual(notes["org.agentos.image-digest"], IMAGE_DIGEST)
        self.assertEqual(notes["org.agentos.repository-snapshot"],
                         BASE_SNAPSHOT)
        self.assertEqual(notes["org.agentos.workspace-id"], "workspace-1")
        self.assertEqual(notes["org.agentos.run-id"], "run-1")
        self.assertEqual(notes["org.agentos.job-envelope"],
                         self.envelope.identity)


class ClosedMountsTest(CellCase):
    def test_image_root_and_repository_snapshot_are_read_only(self):
        spec = self.build()
        self.assertTrue(spec["root"]["readonly"])
        repo = next(m for m in spec["mounts"]
                    if m["destination"] == linux_cell.REPO_MOUNT)
        self.assertIn("ro", repo["options"])
        self.assertEqual(repo["source"], str(self.root / "repo"))

    def test_only_dedicated_paths_are_writable(self):
        spec = self.build(empty_runtime_paths=("/provider-home", "/tmp"))
        writable = {m["destination"] for m in spec["mounts"]
                    if "rw" in m["options"] or (m["type"] == "tmpfs"
                        and "ro" not in m["options"]
                        and m["destination"] not in ("/dev", "/dev/shm"))}
        self.assertEqual(writable, {"/work", "/run/cell", "/scratch",
                                    "/provider-home", "/tmp"})

    def test_input_artifact_mounted_read_only_and_noexec(self):
        spec = self.build()
        mount = next(m for m in spec["mounts"]
                     if m["destination"].startswith("/inputs/"))
        self.assertEqual(mount["source"], str(self.artifact))
        for option in ("ro", "nosuid", "nodev", "noexec"):
            self.assertIn(option, mount["options"])

    def test_reserved_empty_runtime_path_refused(self):
        self.refusal("cell.empty_runtime_path.reserved:/repo/x",
                     empty_runtime_paths=("/repo/x",))

    def test_duplicate_empty_runtime_path_refused(self):
        self.refusal("cell.empty_runtime_path.duplicate:/tmp",
                     empty_runtime_paths=("/tmp", "/tmp"))


class ConfinementTest(CellCase):
    def test_payload_user_is_10001_with_no_supplementary_groups(self):
        process = self.build()["process"]
        self.assertEqual(process["user"],
                         {"uid": 10001, "gid": 10001, "additionalGids": []})
        self.assertTrue(process["noNewPrivileges"])
        self.assertEqual(process["cwd"], "/work")

    def test_every_capability_set_is_empty(self):
        capabilities = self.build()["process"]["capabilities"]
        self.assertEqual(set(capabilities), {"bounding", "effective",
                                             "inheritable", "permitted",
                                             "ambient"})
        for values in capabilities.values():
            self.assertEqual(values, [])

    def test_seccomp_is_default_deny_with_closed_allowlist(self):
        seccomp = self.build()["linux"]["seccomp"]
        self.assertEqual(seccomp["defaultAction"], "SCMP_ACT_ERRNO")
        allowed = set(seccomp["syscalls"][0]["names"])
        self.assertIn("execve", allowed)
        for dangerous in ("mount", "umount2", "pivot_root", "chroot",
                          "setns", "unshare", "ptrace", "bpf", "keyctl",
                          "init_module", "reboot", "setuid", "setgid",
                          "perf_event_open", "userfaultfd"):
            self.assertNotIn(dangerous, allowed)

    def test_all_six_namespaces_are_isolated(self):
        namespaces = {ns["type"] for ns in
                      self.build()["linux"]["namespaces"]}
        self.assertEqual(namespaces,
                         {"pid", "ipc", "uts", "mount", "user", "network"})

    def test_procfs_is_restricted(self):
        spec = self.build()
        proc = next(m for m in spec["mounts"] if m["destination"] == "/proc")
        self.assertIn("hidepid=2", proc["options"])
        self.assertIn("/proc/kcore", spec["linux"]["maskedPaths"])
        self.assertIn("/proc/sys", spec["linux"]["readonlyPaths"])

    def test_environment_is_fixed_and_credential_free(self):
        env = self.build()["process"]["env"]
        self.assertEqual(env, ["PATH=/usr/local/bin:/usr/bin:/bin",
                               "HOME=/provider-home", "TMPDIR=/scratch"])

    def test_credential_shaped_extra_env_refused(self):
        self.refusal("cell.env.credential_shaped:GITHUB_TOKEN",
                     extra_env={"GITHUB_TOKEN": "x"})

    def test_shell_payload_refused(self):
        self.refusal("cell.payload.shell_refused",
                     payload_argv=["/bin/sh", "-c", "id"])

    def test_relative_payload_executable_refused(self):
        self.refusal("cell.payload.relative_executable",
                     payload_argv=["git", "status"])


class BindingRefusalTest(CellCase):
    def test_changed_image_digest_refused(self):
        self.refusal("cell.image_digest_mismatch",
                     inputs=self.inputs(image_digest="sha256:" + "f" * 64))

    def test_changed_repository_snapshot_refused(self):
        self.refusal("cell.repository_snapshot_mismatch",
                     inputs=self.inputs(
                         repository_snapshot_digest="f" * 40))

    def test_workspace_identity_mismatch_refused(self):
        self.refusal("cell.workspace_identity_mismatch",
                     inputs=self.inputs(workspace_id="workspace-2"))

    def test_run_identity_mismatch_refused(self):
        self.refusal("cell.run_identity_mismatch",
                     inputs=self.inputs(run_id="run-2"))

    def test_non_linux_platform_refused(self):
        mission = dict(cell_envelope().approved_mission)
        mission.pop("identity")
        mission["platform_requirement"] = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": None, "capabilities": [],
        }
        self.refusal("cell.platform_not_linux",
                     envelope=cell_envelope(approved_mission=mission))

    def test_missing_input_artifact_refused(self):
        self.refusal(f"cell.input_artifact_missing:{ARTIFACT_DIGEST}",
                     inputs=self.inputs(input_artifacts={}))

    def test_extra_input_artifact_refused(self):
        extra_digest = linux_cell.input_artifact_digest(b"uninvited")
        extra_path = self.root / "extra.bin"
        extra_path.write_bytes(b"uninvited")
        self.refusal(f"cell.input_artifact_extra:{extra_digest}",
                     inputs=self.inputs(input_artifacts={
                         ARTIFACT_DIGEST: self.artifact,
                         extra_digest: extra_path}))

    def test_changed_input_artifact_refused(self):
        self.artifact.write_bytes(b"tampered-after-hashing")
        self.refusal(f"cell.input_artifact_changed:{ARTIFACT_DIGEST}")

    def test_symlink_escaped_mount_root_refused(self):
        link = self.root / "workspace-link"
        link.symlink_to(self.root / "workspace")
        self.refusal("cell.workspace.symlink_escape",
                     inputs=self.inputs(workspace=link))

    def test_relative_mount_root_refused(self):
        self.refusal("cell.workspace.unsafe_path",
                     inputs=self.inputs(workspace=Path("workspace")))

    def test_missing_mount_root_refused(self):
        self.refusal("cell.scratch.missing",
                     inputs=self.inputs(scratch=self.root / "absent"))

    def test_overlapping_mount_roots_refused(self):
        nested = self.root / "workspace" / "run"
        nested.mkdir()
        self.refusal("cell.mount_roots_overlap",
                     inputs=self.inputs(run_dir=nested))


class LimitsTest(CellCase):
    def test_valid_limits_map_to_finite_cgroup_resources(self):
        resources = self.build()["linux"]["resources"]
        self.assertEqual(resources["cpu"],
                         {"quota": 200_000, "period": 100_000})
        self.assertEqual(resources["memory"],
                         {"limit": 2 * 1024**3, "swap": 2 * 1024**3})
        self.assertEqual(resources["pids"], {"limit": 256})
        self.assertEqual(resources["blockIO"], {"weight": 100})

    def test_zero_limit_refused(self):
        self.refusal("cell.limits.invalid:pids_max",
                     limits={**valid_limits(), "pids_max": 0})

    def test_boolean_limit_refused(self):
        self.refusal("cell.limits.invalid:pids_max",
                     limits={**valid_limits(), "pids_max": True})

    def test_missing_limit_refused(self):
        limits = valid_limits()
        del limits["memory_bytes"]
        self.refusal("cell.limits.missing:memory_bytes", limits=limits)

    def test_unsupported_limit_refused(self):
        self.refusal("cell.limits.unsupported:gpu_count",
                     limits={**valid_limits(), "gpu_count": 1})

    def test_unbounded_limit_refused(self):
        self.refusal("cell.limits.unbounded:memory_bytes",
                     limits={**valid_limits(),
                             "memory_bytes": 65 * 1024**3})

    def test_io_weight_below_floor_refused(self):
        self.refusal("cell.limits.invalid:io_weight",
                     limits={**valid_limits(), "io_weight": 5})


class ContainmentTcpProbeTest(unittest.TestCase):
    def test_probe_connects_to_a_local_listener_and_does_not_treat_missing_tools_as_denial(self):
        script = (Path(__file__).parents[1] / "tools/fly-stage1/attack_checklist.sh").read_text()
        function = re.search(r"tcp_probe\(\) \{.*?^\}", script, re.M | re.S).group()
        with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
            root = Path(directory)
            # The fixture wrapper supplies only timeout dispatch; subprocess
            # supplies the actual wall bound. No full containment drill runs.
            (root / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (root / "timeout").chmod(0o700)
            (root / "bash").symlink_to(shutil.which("bash"))
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            command = function + f"\ntcp_probe 127.0.0.1 {listener.getsockname()[1]}"
            run = lambda: subprocess.run(["/bin/sh", "-c", command], env={"PATH": str(root)},
                                         capture_output=True, timeout=3)
            self.assertEqual(run().returncode, 0)
            (root / "bash").unlink()
            self.assertEqual(run().returncode, 125)


if __name__ == "__main__":
    unittest.main()
