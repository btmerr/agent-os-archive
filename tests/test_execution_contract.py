import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from agentos.execution_contract import (
    CandidateBundle, ExecutionReceipt, JobEnvelope, LaunchIntent,
    ObligationContract, ObligationStatus, ProtocolError,
    approved_mission_identity, build_active_obligation_block,
    canonical_json_bytes, decode_record, domain_digest,
    execution_obligation_contract, inject_active_obligation_block,
    manifest_for_checkout,
    reconstruct_candidate, render_active_obligation_block,
)
from agentos.ids import content_digest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "execution_contract"


def git(root, *args, text=True):
    result = subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        text=text)
    return result.stdout.strip() if text else result.stdout


def commit(root, subject):
    git(root, "add", "-A")
    git(root, "-c", "user.name=fixture", "-c", "user.email=f@example.test",
        "commit", "-qm", subject)
    return git(root, "rev-parse", "HEAD")


def sample_job(**changes):
    values = {
        "tenant_id": "tenant-1", "workspace_id": "workspace-1",
        "repository_identity": "repo:agent-os", "base_snapshot": "1" * 40,
        "approved_mission": {
            "id": "mission-1",
            "revision_digest": "sha256:" + "2" * 64,
            "approval_digest": "sha256:" + "3" * 64,
            "platform_requirement": {
                "os": "linux", "architecture": "arm64", "minimum_version": None,
                "capabilities": ["git", "python3"],
            },
        },
        "run_id": "run-1", "job_id": "job-1", "attempt_id": "attempt-1",
        "engine_id": "codex", "role_id": "implementer-v1",
        "dispatch_placement": {"kind": "local", "target_id": "host-1",
                               "region": None},
        "image_digest": "sha256:" + "4" * 64,
        "network_profile": {"network_enabled": False,
                            "allowed_destinations": []},
        "deadline": "2026-09-01T00:00:00Z", "recovery_epoch": 2,
        "authority": {"payload": {
            "writable_data": {"granted": ["agentos/execution_contract.py"],
                              "enforced": True, "rationale": "approved scope"},
            "credentials_identity": {"granted": "worker identity only",
                                     "enforced": False,
                                     "rationale": "no credential values"},
        }},
        "resource_limits": {"cpu_millis": 60_000, "memory_bytes": 1_000_000_000,
                            "disk_bytes": 2_000_000_000,
                            "network_egress_bytes": 0},
        "prompt_digest": "sha256:" + "5" * 64,
        "input_artifact_digests": ["sha256:" + "6" * 64],
        "idempotency_key": "mission-1:attempt-1",
    }
    values.update(changes)
    return JobEnvelope.create(**values)


def sample_candidate(kind="local"):
    values = {
        "repository_identity": "repo:agent-os", "base_commit": "1" * 40,
        "head_commit": "7" * 40, "tree_identity": "8" * 40,
        "manifest": [{"path": "agentos/result.py", "mode": "100644",
                      "content_digest": "sha256:" + "9" * 64,
                      "symlink_target": None}],
        "commit_subject": "Define execution contract",
    }
    if kind == "local":
        return CandidateBundle.create_local(artifact_bytes=b"fixture bundle v1", **values)
    return CandidateBundle.create_ssh(
        base_commit=values.pop("base_commit"), branch="agentos/mission-1",
        head_commit=values.pop("head_commit"), **values)


def sample_records(candidate_kind="local"):
    job = sample_job()
    launch = LaunchIntent.create(
        job_envelope=job, resource_class="standard", creation_status="pending",
        created_at="2026-08-27T18:00:00Z")
    candidate = sample_candidate(candidate_kind)
    receipt = ExecutionReceipt.create(
        job_envelope=job, launch_intent=launch, candidate_bundle=candidate,
        fencing_value=42,
        observed_limits={"cpu_millis": 12_000, "memory_peak_bytes": 500_000_000,
                         "disk_peak_bytes": 400_000_000,
                         "network_egress_bytes": 0, "wall_time_ms": 14_000},
        observed_cost={"currency": "USD", "amount_micros": 120_000},
        terminal_result={"kind": "succeeded", "reason": None},
        cancellation_fence=None,
        cleanup_status={"status": "complete", "detail_digest": None},
        finished_at="2026-08-27T18:00:14Z")
    return job, launch, candidate, receipt


class FixtureConformanceTest(unittest.TestCase):
    def test_checked_in_fixtures_have_stable_canonical_bytes_and_identities(self):
        for name in ("local_v1.json", "ssh_v1.json"):
            raw = (FIXTURES / name).read_bytes()
            fixture = json.loads(raw)
            self.assertEqual(raw, canonical_json_bytes(fixture), name)
            records = [decode_record(fixture[key]) for key in (
                "job_envelope", "launch_intent", "candidate_bundle",
                "execution_receipt")]
            for original, record in zip((fixture[key] for key in (
                    "job_envelope", "launch_intent", "candidate_bundle",
                    "execution_receipt")), records):
                self.assertEqual(canonical_json_bytes(original), record.canonical_bytes())
                self.assertEqual(original["identity"], record.identity)
            job, launch, candidate, receipt = records
            launch.verify_job(job)
            receipt.verify_links(job, launch, candidate)

    def test_fixture_content_matches_constructors(self):
        for name, kind in (("local_v1.json", "local"), ("ssh_v1.json", "ssh")):
            fixture = json.loads((FIXTURES / name).read_bytes())
            expected = sample_records(kind)
            self.assertEqual(fixture, dict(zip((
                "job_envelope", "launch_intent", "candidate_bundle",
                "execution_receipt"), (record.to_dict() for record in expected))))


class StrictSchemaTest(unittest.TestCase):
    def setUp(self):
        self.job, self.launch, self.candidate, self.receipt = sample_records()

    def changed(self, record, path, value, *, resign=False):
        payload = record.to_dict()
        cursor = payload
        for key in path[:-1]:
            cursor = cursor[key]
        cursor[path[-1]] = value
        if resign:
            body = dict(payload)
            body.pop("identity")
            payload["identity"] = domain_digest(record.DOMAIN, body)
        return payload

    def test_tampering_with_each_record_is_rejected(self):
        cases = (
            (self.job, ("dispatch_placement", "target_id"), "host-2"),
            (self.launch, ("resource_class",), "large"),
            (self.candidate, ("head_commit",), "a" * 40),
            (self.receipt, ("fencing_value",), 43),
        )
        for record, path, value in cases:
            with self.subTest(record=record.SCHEMA):
                with self.assertRaisesRegex(ProtocolError, "identity_mismatch"):
                    record.from_dict(self.changed(record, path, value))

    def test_unknown_fields_are_rejected_at_every_protocol_owned_level(self):
        cases = (
            (self.job, (), "program_binding"),
            (self.job, ("dispatch_placement",), "zone"),
            (self.job, ("approved_mission", "platform_requirement"), "gpu_model"),
            (self.launch, ("target_placement",), "hostname"),
            (self.candidate, ("manifest", 0), "owner"),
            (self.candidate, ("handoff",), "transfer_url"),
            (self.receipt, ("terminal_result",), "verification_verdict"),
            (self.receipt, ("cleanup_status",), "raw_log"),
        )
        for record, path, field in cases:
            payload = record.to_dict()
            cursor = payload
            for key in path:
                cursor = cursor[key]
            cursor[field] = "unsupported"
            body = dict(payload)
            body.pop("identity")
            payload["identity"] = domain_digest(record.DOMAIN, body)
            with self.subTest(record=record.SCHEMA, field=field):
                with self.assertRaisesRegex(ProtocolError, "unknown_field"):
                    record.from_dict(payload)

    def test_unsupported_versions_missing_fields_and_bad_identities_are_rejected(self):
        payload = self.job.to_dict()
        payload["schema_version"] = "job-envelope.v2"
        with self.assertRaisesRegex(ProtocolError, "unsupported_schema_version"):
            decode_record(payload)
        payload = self.job.to_dict()
        del payload["deadline"]
        with self.assertRaisesRegex(ProtocolError, "missing_field:deadline"):
            JobEnvelope.from_dict(payload)
        payload = self.job.to_dict()
        payload["identity"] = "sha256:not-a-digest"
        with self.assertRaisesRegex(ProtocolError, "invalid_digest"):
            JobEnvelope.from_dict(payload)

    def test_manifest_duplicates_traversal_and_changed_entries_are_rejected(self):
        payload = self.changed(self.candidate, ("manifest",), [
            self.candidate.manifest[0], self.candidate.manifest[0]], resign=True)
        with self.assertRaisesRegex(ProtocolError, "duplicate_manifest_path"):
            CandidateBundle.from_dict(payload)
        entry = dict(self.candidate.manifest[0], path="../escape")
        payload = self.changed(self.candidate, ("manifest",), [entry], resign=True)
        with self.assertRaisesRegex(ProtocolError, "unsafe_path"):
            CandidateBundle.from_dict(payload)
        entry = dict(self.candidate.manifest[0], mode="100755")
        changed = CandidateBundle.from_dict(
            self.changed(self.candidate, ("manifest",), [entry], resign=True))
        self.assertNotEqual(changed.identity, self.candidate.identity)

    def test_ssh_handoff_cannot_disagree_or_grow_a_transfer_shape(self):
        candidate = sample_candidate("ssh")
        payload = self.changed(candidate, ("handoff", "head_commit"), "b" * 40,
                               resign=True)
        with self.assertRaisesRegex(ProtocolError, "git_identity_disagreement"):
            CandidateBundle.from_dict(payload)
        payload = candidate.to_dict()
        payload["handoff"]["artifact_digest"] = "sha256:" + "0" * 64
        body = dict(payload)
        body.pop("identity")
        payload["identity"] = domain_digest(candidate.DOMAIN, body)
        with self.assertRaisesRegex(ProtocolError, "unknown_field"):
            CandidateBundle.from_dict(payload)

    def test_changed_linked_identity_is_rejected(self):
        changed_job = sample_job(dispatch_placement={
            "kind": "local", "target_id": "host-2", "region": None})
        with self.assertRaisesRegex(ProtocolError, "job_identity_disagreement"):
            self.launch.verify_job(changed_job)
        with self.assertRaisesRegex(ProtocolError, "linked_identity_disagreement"):
            self.receipt.verify_links(self.job, self.launch, sample_candidate("ssh"))

    def test_no_sensitive_or_unbounded_payload_fields(self):
        rendered = self.job.canonical_json()
        for forbidden in ('"secret"', '"environment"', '"prompt"', '"raw_logs"'):
            self.assertNotIn(forbidden, rendered)
        authority = {"payload": {"secret": "value"}}
        with self.assertRaisesRegex(ProtocolError, "forbidden_field:secret"):
            sample_job(authority=authority)
        with self.assertRaisesRegex(ProtocolError, "invalid_commit_subject"):
            CandidateBundle.create_local(
                artifact_bytes=b"x", repository_identity="repo:r",
                base_commit="1" * 40, head_commit="2" * 40,
                tree_identity="3" * 40, manifest=[],
                commit_subject="x\nforged subject")
        with self.assertRaisesRegex(ProtocolError, "invalid_text"):
            CandidateBundle.create_local(
                artifact_bytes=b"x", repository_identity="repo:r",
                base_commit="1" * 40, head_commit="2" * 40,
                tree_identity="3" * 40, manifest=[],
                commit_subject="x" * 241)


class BindingSemanticsTest(unittest.TestCase):
    def test_dispatch_changes_only_the_full_envelope_identity(self):
        first = sample_job()
        second = sample_job(dispatch_placement={
            "kind": "ssh", "target_id": "studio", "region": "local"})
        self.assertEqual(first.approved_mission["identity"],
                         second.approved_mission["identity"])
        self.assertEqual(first.authority["digest"], second.authority["digest"])
        self.assertNotEqual(first.identity, second.identity)

    def test_platform_change_cannot_preserve_approved_mission_identity(self):
        first = sample_job()
        mission = dict(first.approved_mission)
        mission["platform_requirement"] = dict(
            mission["platform_requirement"], architecture="x86_64")
        with self.assertRaisesRegex(ProtocolError, "approved_mission.identity_mismatch"):
            sample_job(approved_mission=mission)
        mission.pop("identity")
        second = sample_job(approved_mission=mission)
        self.assertNotEqual(first.approved_mission["identity"],
                            second.approved_mission["identity"])
        self.assertEqual(second.approved_mission["identity"],
                         approved_mission_identity(second.approved_mission))

    def test_launch_is_a_deterministic_record_without_a_mutation_api(self):
        job = sample_job()
        values = {"job_envelope": job, "resource_class": "standard",
                  "creation_status": "pending", "created_at": "2026-08-27T18:00:00Z"}
        self.assertEqual(LaunchIntent.create(**values).identity,
                         LaunchIntent.create(**values).identity)
        self.assertFalse(hasattr(LaunchIntent, "launch"))

    def test_expiries_are_never_candidate_or_verification_results(self):
        job, launch, _, _ = sample_records()
        common = {
            "job_envelope": job, "launch_intent": launch,
            "fencing_value": 1,
            "observed_limits": {"cpu_millis": 0, "memory_peak_bytes": 0,
                                "disk_peak_bytes": 0, "network_egress_bytes": 0,
                                "wall_time_ms": 1},
            "observed_cost": {"currency": "USD", "amount_micros": 0},
            "cancellation_fence": 1,
            "cleanup_status": {"status": "complete", "detail_digest": None},
            "finished_at": "2026-08-27T18:00:01Z", "output_identities": [],
        }
        for reason in ("deadline_expired", "lease_expired", "transport_expired"):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ProtocolError,
                                            "expiry_is_not_infrastructure"):
                    ExecutionReceipt.create(
                        **common,
                        terminal_result={"kind": "candidate_failed", "reason": reason})
                receipt = ExecutionReceipt.create(
                    **common,
                    terminal_result={"kind": "infrastructure_failed", "reason": reason})
                receipt.verify_links(job, launch, None)


class CandidateReconstructionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def make_worker(self, path):
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        (path / "base.txt").write_text("base\n", encoding="utf-8")
        base = commit(path, "base snapshot")
        git(path, "checkout", "-qb", "agentos/mission-1")
        executable = path / "run.sh"
        executable.write_text("#!/bin/sh\necho candidate\n", encoding="utf-8")
        executable.chmod(0o755)
        (path / "link-to-base").symlink_to("base.txt")
        head = commit(path, "Exact candidate")
        return base, head

    def candidate_values(self, worker, base, head):
        return {
            "repository_identity": "repo:fixture", "base_commit": base,
            "head_commit": head, "tree_identity": git(worker, "rev-parse", "HEAD^{tree}"),
            "manifest": manifest_for_checkout(worker),
            "commit_subject": "Exact candidate",
        }

    def assert_exact_checkout(self, destination, candidate):
        self.assertEqual(git(destination, "rev-parse", "HEAD"), candidate.head_commit)
        self.assertEqual(git(destination, "rev-parse", "HEAD^{tree}"),
                         candidate.tree_identity)
        self.assertEqual(manifest_for_checkout(destination), candidate.manifest)
        modes = {item["path"]: item["mode"] for item in candidate.manifest}
        self.assertEqual(modes["run.sh"], "100755")
        self.assertEqual(modes["link-to-base"], "120000")
        self.assertEqual((destination / "link-to-base").readlink().as_posix(), "base.txt")

    def test_local_bundle_reconstructs_after_worker_is_deleted(self):
        worker = self.root / "worker"
        base, head = self.make_worker(worker)
        bundle_path = self.root / "candidate.bundle"
        git(worker, "bundle", "create", str(bundle_path), "--all")
        artifact = bundle_path.read_bytes()
        candidate = CandidateBundle.create_local(
            artifact_bytes=artifact, **self.candidate_values(worker, base, head))
        bundle_path.unlink()
        shutil.rmtree(worker)
        destination = reconstruct_candidate(
            candidate, self.root / "restored-local", artifact_bytes=artifact)
        self.assert_exact_checkout(destination, candidate)
        with self.assertRaisesRegex(ProtocolError, "artifact_identity_mismatch"):
            candidate.verify_artifact(artifact + b"tamper")

    def test_ssh_exact_head_reconstructs_after_worker_is_deleted(self):
        worker = self.root / "worker"
        base, head = self.make_worker(worker)
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        git(worker, "remote", "add", "origin", str(bare))
        git(worker, "push", "-q", "origin", "main", "agentos/mission-1")
        candidate = CandidateBundle.create_ssh(
            base_commit=base, branch="agentos/mission-1", head_commit=head,
            **{key: value for key, value in self.candidate_values(worker, base, head).items()
               if key not in ("base_commit", "head_commit")})
        shutil.rmtree(worker)
        destination = reconstruct_candidate(
            candidate, self.root / "restored-ssh", exact_head_repository=bare)
        self.assert_exact_checkout(destination, candidate)


def _dig(ch):
    return "sha256:" + ch * 64


def obligation(ident, *, mechanically_testable=True, ch="1", scopes=None):
    return {
        "id": ident,
        "digest": _dig(ch),
        "statement": f"Obligation {ident}",
        "mechanically_testable": mechanically_testable,
        "scopes": list(scopes or ["scope-1"]),
    }


def sample_contract(**changes):
    values = {
        "mission_scope": "scope-1",
        "goal_digest": _dig("a"),
        "dependency_digest": _dig("d"),
        "obligations": [
            obligation("obl-mech", ch="1"),
            obligation("obl-model", mechanically_testable=False, ch="2"),
        ],
    }
    values.update(changes)
    return ObligationContract.create(**values)


HEAD = "1" * 40
BASE = "2" * 40


def bound(status, *, obligation_digest=_dig("1"), status_value="satisfied",
          mechanical=True, evidence="ev-1", head=HEAD, base=BASE,
          goal=_dig("a"), dependency=_dig("d")):
    return ObligationStatus.create(
        obligation_digest=obligation_digest, status=status_value,
        mechanical=mechanical, candidate_head=head, base_commit=base,
        goal_digest=goal, dependency_digest=dependency,
        evidence_id=evidence)


def build(contract, statuses=(), **overrides):
    params = {"scope": None, "candidate_head": HEAD, "base_commit": BASE,
              "goal_digest": _dig("a"), "dependency_digest": _dig("d")}
    params.update(overrides)
    return build_active_obligation_block(contract, statuses, **params)


class ActiveObligationBlockTest(unittest.TestCase):
    def test_fresh_block_projects_only_active_for_scope(self):
        contract = sample_contract(obligations=[
            obligation("obl-mech", ch="1", scopes=["scope-1"]),
            obligation("obl-other", ch="3", scopes=["scope-2"]),
        ])
        block = build(contract)
        self.assertEqual([entry["id"] for entry in block["obligations"]],
                         ["obl-mech"])

    def test_block_is_deterministic_and_digest_bound(self):
        contract = sample_contract()
        first = build(contract)
        second = build(contract)
        self.assertEqual(first, second)
        self.assertEqual(first["identity"],
                         domain_digest("agentos.active-obligation-block.v1",
                                       {key: value for key, value in first.items()
                                        if key != "identity"}))

    def test_unknown_without_evidence(self):
        block = build(sample_contract())
        for entry in block["obligations"]:
            self.assertEqual(entry["status"], "unknown")
            self.assertIsNone(entry["candidate_head"])
            self.assertIsNone(entry["evidence_id"])

    def test_retained_satisfaction_names_head_and_evidence(self):
        contract = sample_contract()
        block = build(contract, [bound("s", evidence="ev-1")])
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "satisfied")
        self.assertEqual(entry["candidate_head"], HEAD)
        self.assertEqual(entry["evidence_id"], "ev-1")

    def test_restart_or_provider_switch_keeps_still_valid_evidence(self):
        contract = sample_contract()
        status = bound("s", evidence="ev-1")
        original = build(contract, [status], candidate_head=HEAD)
        rerun = build(contract, [status], candidate_head=HEAD)
        self.assertEqual(original, rerun)

    def test_candidate_head_move_invalidates_prior_status(self):
        contract = sample_contract()
        block = build(contract, [bound("s", head=HEAD)],
                      candidate_head="9" * 40)
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "unknown")

    def test_base_commit_move_invalidates(self):
        contract = sample_contract()
        block = build(contract, [bound("s", base=BASE)], base_commit="8" * 40)
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "unknown")

    def test_goal_digest_move_invalidates(self):
        contract = sample_contract()
        block = build(contract, [bound("s", goal=_dig("a"))],
                      goal_digest=_dig("z"))
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "unknown")

    def test_dependency_digest_move_invalidates(self):
        contract = sample_contract()
        block = build(contract, [bound("s", dependency=_dig("d"))],
                      dependency_digest=_dig("z"))
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "unknown")

    def test_obligation_digest_move_removes_prior_status(self):
        contract = sample_contract()
        status = bound("s", obligation_digest=_dig("1"))
        revised = sample_contract(obligations=[
            obligation("obl-mech", ch="9"),
            obligation("obl-model", mechanically_testable=False, ch="2"),
        ])
        block = build(revised, [status])
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "unknown")

    def test_model_assertion_leaves_mechanical_obligation_unknown(self):
        contract = sample_contract()
        block = build(contract, [bound("s", mechanical=False)])
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "unknown")

    def test_model_assertion_may_satisfy_non_mechanical_obligation(self):
        contract = sample_contract()
        block = build(contract, [
            bound("m", obligation_digest=_dig("2"), mechanical=False,
                  evidence="ev-model")])
        entry = next(e for e in block["obligations"] if e["id"] == "obl-model")
        self.assertEqual(entry["status"], "satisfied")
        self.assertEqual(entry["evidence_id"], "ev-model")

    def test_violation_retained_with_head_and_evidence(self):
        contract = sample_contract()
        block = build(contract, [bound("v", status_value="violated",
                                       evidence="ev-2")])
        entry = next(e for e in block["obligations"] if e["id"] == "obl-mech")
        self.assertEqual(entry["status"], "violated")
        self.assertEqual(entry["candidate_head"], HEAD)
        self.assertEqual(entry["evidence_id"], "ev-2")

    def test_recording_status_adds_no_completion_or_cancellation(self):
        status = bound("s")
        for key in ("completion", "cancelled", "terminal", "run_state", "finish"):
            self.assertNotIn(key, status.to_dict())
        self.assertEqual(
            ObligationStatus.FIELDS,
            {"schema_version", "identity", "obligation_digest", "status",
             "mechanical", "candidate_head", "base_commit", "goal_digest",
             "dependency_digest", "evidence_id"})

    def test_status_requires_evidence_for_terminal_and_none_for_unknown(self):
        with self.assertRaisesRegex(ProtocolError, "missing_evidence"):
            ObligationStatus.create(
                obligation_digest=_dig("1"), status="satisfied", mechanical=True,
                candidate_head=HEAD, base_commit=BASE, goal_digest=_dig("a"),
                dependency_digest=_dig("d"), evidence_id=None)
        with self.assertRaisesRegex(ProtocolError, "unknown_with_evidence"):
            ObligationStatus.create(
                obligation_digest=_dig("1"), status="unknown", mechanical=False,
                candidate_head=HEAD, base_commit=BASE, goal_digest=_dig("a"),
                dependency_digest=_dig("d"), evidence_id="ev-1")

    def test_excess_obligations_rejected(self):
        many = [obligation(f"obl-{index}", ch=str(index % 9) * 64)
                for index in range(257)]
        with self.assertRaisesRegex(ProtocolError, "invalid_obligations"):
            sample_contract(obligations=many)

    def test_duplicate_obligation_id_rejected(self):
        with self.assertRaisesRegex(ProtocolError, "duplicate_obligation_id"):
            sample_contract(obligations=[
                obligation("obl-mech", ch="1"),
                obligation("obl-mech", ch="3")])

    def test_render_and_inject_are_deterministic(self):
        contract = sample_contract()
        block = build(contract, [bound("s")])
        rendered = render_active_obligation_block(block)
        self.assertEqual(rendered, render_active_obligation_block(block))
        self.assertIn("obl-mech: satisfied", rendered)
        self.assertIn("evidence ev-1", rendered)
        injected = inject_active_obligation_block("ROLE PRESET", block)
        self.assertTrue(injected.startswith("ROLE PRESET\n\nACTIVE OBLIGATION"))
        self.assertEqual(inject_active_obligation_block(None, block),
                         rendered)
        reinjected = inject_active_obligation_block(injected, block)
        self.assertEqual(reinjected.count("ACTIVE OBLIGATION BLOCK"), 1)
        self.assertEqual(reinjected, injected)

    def test_approved_mission_contract_is_projected_without_second_authority(self):
        def item(ident, scope, enforcement, text):
            return {
                "id": ident, "source_text": text,
                "source_digest": content_digest(text),
                "source_class": "criterion", "scope": scope,
                "enforcement_class": enforcement,
                "required_evidence_shape": "command_result",
                "status": "unobserved", "structured_reference": ident,
                "override_rationale": None,
            }

        obligations = [
            item("obligation:execute", "outcome", "verification", "Ship it"),
            item("obligation:verify", "verification", "verification", "Run it"),
        ]
        bound_contract = {
            "version": "mission-obligations.v1", "obligations": obligations}
        approved = {**bound_contract, "digest": content_digest(bound_contract)}
        projected = execution_obligation_contract(
            approved, goal_digest=_dig("a"), dependency_digest=_dig("d"))
        self.assertEqual(["obligation:execute"], [
            entry["id"] for entry in projected.obligations])
        first_digest = projected.obligations[0]["digest"]

        revised = json.loads(json.dumps(approved))
        revised["obligations"][0]["required_evidence_shape"] = "scope_observation"
        revised_bound = {"version": revised["version"],
                         "obligations": revised["obligations"]}
        revised["digest"] = content_digest(revised_bound)
        moved = execution_obligation_contract(
            revised, goal_digest=_dig("a"), dependency_digest=_dig("d"))
        self.assertNotEqual(first_digest, moved.obligations[0]["digest"])

    def test_records_round_trip_through_decode(self):
        contract = sample_contract()
        status = bound("s")
        self.assertEqual(decode_record(contract.to_dict()).to_dict(),
                         contract.to_dict())
        self.assertEqual(decode_record(status.to_dict()).to_dict(),
                         status.to_dict())


if __name__ == "__main__":
    unittest.main()
