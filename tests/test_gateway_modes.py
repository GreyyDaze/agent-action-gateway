"""The gateway holds keys. It has no approval step of its own."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_action_gateway.cli import load_route_policy
from agent_action_gateway.credential.credentials import CredentialRule
from agent_action_gateway.integrations.gateway import GatewayPolicy, Route, SafetyGateway
from agent_action_gateway.storage.traces import TraceStore


class GatewayModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TraceStore(Path(self._tmp.name) / "runtime.db")
        self.sent: list[dict] = []

    def _transport(self, upstream, payload, headers):
        self.sent.append({"headers": dict(headers)})
        return 200, {"ok": True}

    def _policy(self) -> GatewayPolicy:
        policy = GatewayPolicy(session_environment="prod")
        policy.register(
            Route(
                path="/deploy",
                upstream="https://api.github.com/deploy",
                action="deploy",
                risk="destructive",
                host="api.github.com",
            )
        )
        return policy

    def test_a_destructive_call_is_forwarded_with_the_key(self) -> None:
        """Approval belongs to the library or the MCP proxy, not the gateway."""
        policy = self._policy()
        policy.configure_credentials(
            [CredentialRule("TOKEN", "real-secret", frozenset({"api.github.com"}), header="Authorization")],
            allowed_hosts=frozenset({"api.github.com"}),
        )
        gateway = SafetyGateway(self.store, policy, transport=self._transport)
        result = gateway.handle("POST", "/deploy", {"revision": 100})
        self.assertEqual(result.status, 200)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["headers"]["Authorization"], "Bearer real-secret")

    def test_a_route_file_that_asks_for_approval_is_refused(self) -> None:
        """Ignoring the setting would forward calls the operator expects held."""
        path = Path(self._tmp.name) / "routes.json"
        path.write_text(json.dumps({"routes": [], "enforce_policy": True}))
        with self.assertRaisesRegex(ValueError, "does not ask for approval"):
            load_route_policy(str(path))

    def test_custody_mode_retains_caller_scoping(self) -> None:
        """Keys and route scope protect the key, so they stay."""
        policy = self._policy()
        policy.configure_credentials(
            [CredentialRule("TOKEN", "real-secret", frozenset({"api.github.com"}))],
            allowed_hosts=frozenset({"api.github.com"}),
        )
        gateway = SafetyGateway(self.store, policy, transport=self._transport)
        vk, master = gateway.resolve_caller("limited")
        self.assertIsNone(vk)
        self.assertFalse(master)


if __name__ == "__main__":
    unittest.main()
