"""Independent Brain transport failover tests."""

from pathlib import Path
from unittest import mock

from tests.factories import NativeGraphCase
from agentos.brain import OperatorBrain
from tests.support_brain import (
    ScriptedTransport, SequencedFailureTransport, Service, proposal)


class _BrainTransportCase(NativeGraphCase):
    def setUp(self):
        super().setUp()
        native = mock.patch("agentos.storage.runtime.selected_config", return_value=None)
        native.start(); self.addCleanup(native.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()


class BrainTransportHealthTest(_BrainTransportCase):
    """Regression proof for the 2026-08-18 transport self-healing incident:
    consecutive non-reasoning turn failures must page the owner and, unless
    pinned, fail over to a healthy alternate transport."""

    @staticmethod
    def _quota_failure(note):
        return ("oracle.turn_failed", {
            "exit": 1,
            "stderr": f"Error: quota exceeded ({note}). Resets in 5 minutes.",
        })

    def test_three_consecutive_quota_failures_raise_decision_and_degrade_status(self):
        transport = SequencedFailureTransport(failures=[
            self._quota_failure("probe 1"),
            self._quota_failure("probe 2"),
            self._quota_failure("probe 3"),
        ])
        service = Service(self.graph, {"codex": transport})
        brain = OperatorBrain(service, self.repo, transport="codex")
        brain.nudge("Watch the build")
        self.assertEqual(brain.standing_intent()["status"], "active")

        for _ in range(3):
            result = brain.step()
            self.assertEqual(result["status"], "retryable")

        transport_decisions = [
            node for node in self.graph.nodes_of_type("Decision")
            if node.payload.get("kind") == "operator_brain.transport_degraded"]
        self.assertEqual(len(transport_decisions), 1)
        decision = transport_decisions[0].payload
        self.assertEqual(decision["transport"], "codex")
        self.assertEqual(decision["error_class"], "quota_exhausted")
        self.assertIsNotNone(decision["reset_at"])
        self.assertEqual(decision["consecutive_failures"], 3)
        self.assertEqual(service.notifier.nodes[-1].id, transport_decisions[0].id)

        self.assertEqual(brain.standing_intent()["status"], "degraded")

        # A subsequent successful turn clears the overlay.
        transport.responses.append(proposal())
        result = brain.step()
        self.assertEqual(result["status"], "reported")
        self.assertEqual(brain.standing_intent()["status"], "active")

    def test_unpinned_healthy_alternate_triggers_immediate_failover(self):
        failing = SequencedFailureTransport(
            failures=[("oracle.turn_failed",
                       {"exit": 1, "stderr": "429 too many requests"})])
        alternate = ScriptedTransport(proposal())
        service = Service(self.graph, {"codex": failing, "claude": alternate})
        service._capabilities = {
            "claude": {"state": "available", "eligibility": {"planning": True}},
        }
        brain = OperatorBrain(service, self.repo, transport="codex")
        brain.nudge("Watch the build")

        result = brain.step()
        self.assertEqual(result["status"], "retryable")

        failover_events = [
            node for node in self.graph.nodes_of_type("Event")
            if node.payload.get("kind") == "brain.transport_failover"]
        self.assertEqual(len(failover_events), 1)
        payload = failover_events[0].payload
        self.assertEqual(payload["prior_transport"], "codex")
        self.assertEqual(payload["new_transport"], "claude")
        self.assertEqual(payload["reason"], "failover")
        self.assertEqual(payload["error_class"], "http_429")

        # Durable, not in-process: a freshly constructed instance sharing the
        # same graph also resolves to the alternate without ever having run.
        reconstructed = OperatorBrain(service, self.repo, transport="codex")
        self.assertEqual(reconstructed.active_transport_name(), "claude")

        next_result = brain.step()
        self.assertEqual(next_result["status"], "reported")
        self.assertEqual(brain.transport_name, "claude")
        self.assertEqual(len(alternate.calls), 1)

    def test_failover_drops_a_claude_model_id_for_another_vendor(self):
        failing = SequencedFailureTransport(
            failures=[("oracle.turn_failed",
                       {"exit": 1, "stderr": "429 too many requests"})],
            engine_id="claude")
        alternate = ScriptedTransport(proposal(), engine_id="codex")
        service = Service(self.graph, {"claude": failing, "codex": alternate})
        service._capabilities = {
            "codex": {"state": "available", "eligibility": {"planning": True}},
        }
        brain = OperatorBrain(service, self.repo, transport="claude",
                              model="claude-fable-5-1")
        brain.nudge("Watch the build")
        self.assertEqual(brain.step()["status"], "retryable")
        self.assertEqual(failing.calls[0]["model"], "claude-fable-5-1")

        self.assertEqual(brain.step()["status"], "reported")
        self.assertEqual(brain.transport_name, "codex")
        self.assertEqual(len(alternate.calls), 1)
        self.assertIsNone(alternate.calls[0]["model"])

    def test_pinned_transport_raises_attention_without_failover(self):
        transport = SequencedFailureTransport(failures=[
            self._quota_failure("p1"), self._quota_failure("p2"),
            self._quota_failure("p3"),
        ])
        alternate = ScriptedTransport(proposal())
        service = Service(self.graph, {"codex": transport, "claude": alternate})
        service._capabilities = {
            "claude": {"state": "available", "eligibility": {"planning": True}},
        }
        brain = OperatorBrain(service, self.repo, transport="codex")
        brain.nudge("Watch the build")

        with mock.patch("agentos.brain.policy_mod.get_bool", return_value=True):
            for _ in range(3):
                brain.step()

        self.assertEqual(brain.transport_name, "codex")
        self.assertEqual(
            [n for n in self.graph.nodes_of_type("Event")
             if n.payload.get("kind") == "brain.transport_failover"], [])
        transport_decisions = [
            node for node in self.graph.nodes_of_type("Decision")
            if node.payload.get("kind") == "operator_brain.transport_degraded"]
        self.assertEqual(len(transport_decisions), 1)
        self.assertEqual(alternate.calls, [])


class BrainFlyTransportTest(_BrainTransportCase):
    def remote_step(self, remote):
        from agentos.oracle.remote_turn import FlyOracleTransport
        brain = OperatorBrain(Service(self.graph, {"codex": remote}), self.repo, transport="codex")
        brain.nudge("Watch the build")
        with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"), \
                mock.patch("agentos.oracle.transport._run_streaming") as local:
            result = brain.step()
        local.assert_not_called()
        return result, brain

    def test_registered_remote_turn_runs_through_brain_without_local_cli(self):
        from agentos.oracle.transport import select_cli_transport
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        from tests.test_oracle_transport_schema_conformance import _codex_stream
        scripted = ScriptedTransport(proposal(message=None), engine_id="codex")
        def response(request):
            # Use the existing Brain reply fixture against the exact delivered prompt.
            turn = scripted.run_turn(prompt=request["prompt"], schema=__import__(
                "agentos.brain", fromlist=["BATCH_SCHEMA"]).BATCH_SCHEMA)
            return _codex_stream(turn.message)
        app = TurnMachines(response)
        host = RemoteHost.from_dict(fly_entry(self.repo, engines=["codex"], engine_slots={"codex": 1}))
        remote = select_cli_transport("codex", hosts=[host], state_root_path=Path(self.tmp.name),
            fly=app.transport(Path(self.tmp.name)))
        result, brain = self.remote_step(remote)
        self.assertEqual(result["status"], "reported", result)
        self.assertIsNotNone(app.request)
        self.assertEqual(brain.transport_name, "codex")

    def test_unavailable_worker_is_typed_and_brain_uses_existing_retry_path(self):
        from agentos.oracle.transport import select_cli_transport
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, fly_entry
        app = TurnMachines()
        fly = app.transport(Path(self.tmp.name))
        fly._http = lambda *args, **kwargs: (503, '{"error":"worker unavailable"}')
        host = RemoteHost.from_dict(fly_entry(self.repo, engines=["codex"], engine_slots={"codex": 1}))
        remote = select_cli_transport("codex", hosts=[host], state_root_path=Path(self.tmp.name), fly=fly)
        result, brain = self.remote_step(remote)
        self.assertEqual(result["status"], "retryable")
        self.assertIn("oracle.transport_unavailable", str(result))
        self.assertIsNone(app.request)
