"""Native authentication and replay through the existing HTTP handler fixture.

tests.test_principals.AgentPrincipalAPITest already builds its handler on
native storage (CredentialAdmin, PostgresPrincipalStore, RequestReplay via
http_authority). These checks reuse that fixture's own workspace and
credentials, add two native-only cases, and refuse any SQLite credential
fallback in the server.
"""

import unittest
from unittest.mock import patch

from agentos.storage.bearer import PostgresPrincipalStore
from tests.test_principals import AgentPrincipalAPITest


def http_checks(_database=None, _admin=None):
    class NativeAuth(AgentPrincipalAPITest):
        def test_empty_registry_does_not_enroll_token_file_or_environment(self):
            with patch.object(PostgresPrincipalStore, "configured", return_value=False), \
                    patch.dict("os.environ", {"AGENTOS_AGENT_TOKEN": self.legacy_token}):
                status, result = self._request("/api/agent/v1/roles", token=self.legacy_token)
            self.assertEqual((status, result["error"]), (503, "agent_api_disabled"))

        def test_rotation_and_revocation_precede_response_replay(self):
            body = {"text": "native request", "repo_root": str(self.repo), "actor": "spoofed"}
            route = "/api/agent/v1/backlog"
            self.service.queue_idea.side_effect = lambda text, repo_root, actor, tags=None: {"created_by": actor}
            first = self._request(route, token=self.named_token, method="POST", body=body, key="rotate-replay")
            _, replacement = self.store.rotate("automation")
            denied = self._request(route, token=self.named_token, method="POST", body=body, key="rotate-replay")
            self.assertEqual(denied[0], 401)
            self.assertEqual(first, self._request(route, token=replacement, method="POST", body=body, key="rotate-replay"))
            self.store.revoke("automation")
            self.assertEqual(403, self._request(route, token=replacement, method="POST", body=body, key="rotate-replay")[0])
            self.assertEqual(1, self.service.queue_idea.call_count)

    with patch("agentos.server.PrincipalStore", side_effect=AssertionError("SQLite credential fallback")):
        suite = unittest.TestSuite(NativeAuth(name) for name in (
            "test_http_replay_uses_authenticated_principal_not_body_actor",
            "test_unknown_expired_revoked_and_read_only_errors_are_stable",
            "test_empty_registry_does_not_enroll_token_file_or_environment",
            "test_rotation_and_revocation_precede_response_replay"))
        result = unittest.TextTestRunner().run(suite)
    assert result.wasSuccessful()
