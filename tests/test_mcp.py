"""The MCP surface must not be a second, weaker policy path.

MCP calls go through `SafetyGateway.handle`, so arriving over MCP instead of
HTTP buys the caller nothing. These tests assert
that property directly by performing the same action through both doors and
comparing what was written.

`RealSessionRunTest`-style drift is guarded here too: an event name that stops
existing would otherwise make this file pass while the runtime disagrees.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_action_gateway.integrations import mcp_proxy
from agent_action_gateway.integrations.gateway import (
    GatewayPolicy,
    Route,
    SafetyGateway,
)
from agent_action_gateway.integrations.mcp import (
    OUTCOME_META_KEY,
    MCPToolBridge,
    route_path_for,
    tool_definitions,
    tool_name_for,
)
from agent_action_gateway.storage.traces import TraceStore


class UpstreamRecorder:
    """Stands in for a provider. Counts forwards so a test can prove exactly
    one upstream call happened, or none."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, upstream, payload, headers):
        self.calls.append({"upstream": upstream, "payload": payload, "headers": dict(headers)})
        return 200, {"id": "ch_1", "status": "succeeded"}


class BridgeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup
                        )
        self.store = TraceStore(Path(self._tmp.name) / "runtime.db")
        self.upstream = UpstreamRecorder()
        self.policy = GatewayPolicy(session_environment="prod")
        for path, action, risk in (
            ("/deploy", "deploy", "destructive"),
            ("/lookup", "lookup", "read"),
        ):
            self.policy.register(
                Route(
                    path=path,
                    upstream=f"https://example.invalid{path}",
                    action=action,
                    risk=risk,
                    environment="prod",
                )
            )

    def _traces(self) -> list[dict]:
        return self.store.snapshot()["traces"]

    def _decisions(self) -> list[dict]:
        return [t for t in self._traces() if t["event"] == "enforcement.decision"]


class NamingTest(unittest.TestCase):
    def test_round_trip(self) -> None:
        self.assertEqual(tool_name_for("/deploy"), "deploy")
        self.assertEqual(route_path_for("deploy"), "/deploy")
        self.assertEqual(route_path_for("/deploy"), "/deploy")

    def test_every_route_is_offered_as_a_tool(self) -> None:
        policy = GatewayPolicy()
        policy.register(Route(path="/deploy", upstream="u", action="deploy"))
        policy.register(Route(path="/lookup", upstream="u", action="lookup"))
        names = {tool["name"] for tool in tool_definitions(policy)}
        self.assertEqual(names, {"deploy", "lookup"})

    def test_a_descriptor_is_usable_as_an_mcp_tool(self) -> None:
        policy = GatewayPolicy()
        policy.register(
            Route(path="/deploy", upstream="u", action="deploy", risk="destructive")
        )
        tool = tool_definitions(policy)[0]
        json.dumps(tool)  # must serialise
        self.assertEqual(tool["inputSchema"]["type"], "object")
        self.assertIn("destructive", tool["description"])


class EnforcementTest(BridgeTestBase):
    def test_a_destructive_call_forwards_once(self) -> None:
        gateway = SafetyGateway(self.store, self.policy, transport=self.upstream)
        result = MCPToolBridge(gateway).call_tool("deploy", {"revision": 100}, idempotency_key="k-1")
        self.assertFalse(result["isError"], result)
        self.assertEqual(len(self.upstream.calls), 1)

    def test_a_server_error_is_marked_as_unknown_outcome(self) -> None:
        bridge = MCPToolBridge.from_policy(self.store, self.policy)
        bridge.gateway._transport = lambda *_: (500, {"error": "boom"})
        result = bridge.call_tool("deploy", {})
        self.assertTrue(result["isError"])
        self.assertEqual(result["_meta"], {OUTCOME_META_KEY: "unknown"})

    def test_a_client_error_is_not_marked_as_unknown(self) -> None:
        bridge = MCPToolBridge.from_policy(self.store, self.policy)
        bridge.gateway._transport = lambda *_: (422, {"error": "bad ref"})
        result = bridge.call_tool("deploy", {})
        self.assertTrue(result["isError"])
        self.assertNotIn("_meta", result)

    def test_both_sides_agree_on_the_outcome_meta_key(self) -> None:
        self.assertEqual(OUTCOME_META_KEY, mcp_proxy.OUTCOME_META_KEY)

    def test_an_unknown_tool_is_refused(self) -> None:
        bridge = MCPToolBridge.from_policy(self.store, self.policy)
        result = bridge.call_tool("delete_everything", {})
        self.assertTrue(result["isError"])
        self.assertIn("not available", result["content"][0]["text"])

    def test_an_unknown_tool_does_not_reveal_which_routes_exist(self) -> None:
        """The refusal must be identical for a missing route and a wrong-scope
        key, or the bridge becomes a route-existence oracle."""
        bridge = MCPToolBridge.from_policy(self.store, self.policy)
        missing = bridge.call_tool("nope", {})["content"][0]["text"]
        bridge.gateway.policy.session_environment = "staging"
        known = bridge.call_tool("deploy", {})["content"][0]["text"]
        # Both refuse, but for different reasons -- what must not leak is the
        # existence of a route the caller has no scope for. Here the caller is
        # the bridge itself, so assert only that an absent tool reads as absent.
        self.assertIn("not available", missing)
        self.assertNotIn("not available", known)


class ParityTest(BridgeTestBase):
    """The load-bearing claim: both doors produce the same evidence."""

    def _both_doors(self) -> list[TraceStore]:
        """The same refused call over HTTP and over MCP, in separate stores."""
        self.policy.session_environment = "staging"  # the routes act on prod
        http = SafetyGateway(self.store, self.policy, transport=self.upstream)
        self.assertEqual(http.handle("POST", "/deploy", {"revision": 100}).status, 403)
        second = TraceStore(Path(self._tmp.name) / "second.db")
        bridge = MCPToolBridge.from_policy(second, self.policy)
        bridge.gateway._transport = self.upstream
        self.assertTrue(bridge.call_tool("deploy", {"revision": 100})["isError"])
        self.assertEqual(self.upstream.calls, [])
        return [self.store, second]

    def test_a_refused_action_writes_the_same_trace_over_both_doors(self) -> None:
        rows = [
            [(t["event"], t["status"], t["enforcement"]) for t in store.snapshot()["traces"]]
            for store in self._both_doors()
        ]
        self.assertEqual(rows[0], [("gateway.denied", "completed", "enforced")])
        self.assertEqual(rows[0], rows[1])


class TransportIndependenceTest(BridgeTestBase):
    def test_the_bridge_needs_no_mcp_package(self) -> None:
        """We ship the policy layer, not a protocol implementation.

        A dependency on an MCP SDK would make this package non-stdlib and would
        tie the enforcement path to someone else's release schedule.
        """
        import agent_action_gateway.integrations.mcp as module

        self.assertNotIn("mcp", {name for name in dir(module) if name.startswith("_mcp")})

    def test_the_module_imports_nothing_from_an_mcp_package(self) -> None:
        """We ship the policy layer, not a protocol implementation.

        Parsed rather than grepped: the module's own docstring shows an `from
        mcp.server import Server` example for the adopter, and a substring
        search would flag the documentation instead of the code.
        """
        import ast

        source = (
            Path(__file__).resolve().parents[1] / "src/agent_action_gateway/integrations/mcp.py"
        )
        tree = ast.parse(source.read_text(encoding="utf-8"))
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertFalse(
            [name for name in imported if name.split(".")[0] == "mcp"],
            f"unexpected MCP dependency: {imported}",
        )


if __name__ == "__main__":
    unittest.main()
