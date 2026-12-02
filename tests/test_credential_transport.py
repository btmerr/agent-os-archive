"""One-run credential transport never persists values in launch metadata."""

import json
import os
import unittest

from agentos.runner import credentials


class CredentialTransportTest(unittest.TestCase):
    def test_declared_value_is_removed_and_manifest_contains_names_only(self):
        public, payload, manifest = credentials.split_environment({
            "PATH": "/usr/bin:/bin",
            "PROVIDER_TOKEN": "secret-value",
        }, ("PROVIDER_TOKEN",))
        self.assertEqual(public, {"PATH": "/usr/bin:/bin"})
        self.assertNotIn("secret-value", str(manifest))
        self.assertEqual(
            manifest["transported_environment_keys"], ["PROVIDER_TOKEN"])
        self.assertIn(b"secret-value", payload)

    def test_undeclared_credential_shaped_value_is_refused(self):
        with self.assertRaisesRegex(
                credentials.CredentialTransportError,
                "credentials.environment_undeclared"):
            credentials.split_environment({
                "PATH": "/usr/bin:/bin", "SURPRISE_API_KEY": "secret"}, ())

    def test_declared_value_in_argv_is_refused(self):
        with self.assertRaisesRegex(
                credentials.CredentialTransportError,
                "credentials.value_in_argv"):
            credentials.reject_values_in_argv(
                ["provider", "--token=secret-value"],
                {"PROVIDER_TOKEN": "secret-value"},
                ("PROVIDER_TOKEN",))

    def test_pipe_round_trip_requires_exact_declared_keys(self):
        _, payload, _ = credentials.split_environment(
            {"PROVIDER_TOKEN": "secret-value"}, ("PROVIDER_TOKEN",))
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, payload)
            os.close(write_fd)
            write_fd = -1
            self.assertEqual(
                credentials.read_pipe(read_fd, ("PROVIDER_TOKEN",)),
                {"PROVIDER_TOKEN": "secret-value"})
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)

    def test_pipe_rejects_key_substitution(self):
        payload = json.dumps({
            "schema": credentials.SCHEMA,
            "values": {"OTHER_TOKEN": "secret-value"},
        }).encode()
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, payload)
            os.close(write_fd)
            write_fd = -1
            with self.assertRaisesRegex(
                    credentials.CredentialTransportError,
                    "credentials.payload_keys_mismatch"):
                credentials.read_pipe(read_fd, ("PROVIDER_TOKEN",))
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)


if __name__ == "__main__":
    unittest.main()
