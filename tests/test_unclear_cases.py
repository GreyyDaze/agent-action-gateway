"""Unclear answers, held actions, records and input checks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_action_gateway import session
from agent_action_gateway.audit.receipts import UnresolvableReceiptError, resolve_unknown
from agent_action_gateway.eval.online import assess, gate_status, render
from agent_action_gateway.gate_cli import EXIT_FAIL, build_parser, run_check
from agent_action_gateway.integrations.gateway import (
    GatewayError,
    GatewayPolicy,
    Route,
    build_gateway_server,
)
from agent_action_gateway.integrations.mcp_proxy import (
    DownstreamNotRun,
    DownstreamUnknown,
    HttpDownstream,
    ProxyConfig,
    ServerConfig,
    StdioDownstream,
    build_proxy,
    parse_proxy_config,
)
from agent_action_gateway.storage.traces import TraceStore


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.store = TraceStore(self.tmp / "runtime.db")

    def serve(self, server: ThreadingHTTPServer) -> str:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"


class BrokenReplyTest(Base):
    """A remote MCP server that runs the tool and then answers badly."""

    def server(
        self,
        body: bytes,
        *,
        length: int | None = None,
        error: object = None,
    ) -> tuple[str, list[str]]:
        calls: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                size = int(self.headers.get("Content-Length", "0"))
                message = json.loads(self.rfile.read(size))
                method = message.get("method")
                if method == "tools/call":
                    calls.append(method)
                    data = body
                    if error is not None:
                        data = json.dumps(
                            {"jsonrpc": "2.0", "id": message["id"], "error": error}
                        ).encode()
                    self.answer(data, len(data) if length is None else length)
                    return
                result = (
                    {"tools": [{"name": "delete", "inputSchema": {"type": "object"}}]}
                    if method == "tools/list" else {}
                )
                reply = json.dumps(
                    {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
                ).encode()
                self.answer(reply, len(reply))

            def answer(self, data: bytes, size: int) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True

        return self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Handler)), calls

    def attempts(self, url: str) -> tuple[list[str], list[str]]:
        config = ServerConfig(name="s", url=url)
        proxy = build_proxy(ProxyConfig((config,)), self.tmp / "proxy.db")
        self.addCleanup(proxy.close)
        answers = []
        for _ in range(2):
            proxy.call_tool("s__delete", {})
            proxy.session.approve(proxy.session.approvals.pending()[-1].approval_id, "person")
            answers.append(proxy.call_tool("s__delete", {})["content"][0]["text"])
        return answers, [r["state"] for r in proxy.session.store.snapshot()["receipts"]]

    def check_held(self, body: bytes, **reply: object) -> None:
        url, calls = self.server(body, **reply)
        answers, states = self.attempts(url)
        self.assertIn("unknown", answers[0])
        self.assertEqual(states, ["pending"])
        self.assertEqual(len(calls), 1)

    def test_a_reply_that_is_not_json_is_held(self) -> None:
        self.check_held(b"<html>gateway error</html>")

    def test_a_reply_that_is_not_text_is_held(self) -> None:
        self.check_held(b"\xff\xfe\xfa")

    def test_a_reply_cut_off_halfway_is_held_and_the_proxy_goes_on(self) -> None:
        self.check_held(b'{"jsonrpc": "2.0",', length=500)

    def test_a_result_that_is_not_an_object_is_held(self) -> None:
        url, _ = self.server(b"")
        downstream = HttpDownstream("s", url)
        with mock.patch.object(downstream, "_request", return_value="done"), \
                self.assertRaises(DownstreamUnknown):
            downstream.call_tool("delete", {})

    def test_a_broken_reply_before_any_call_is_not_unknown(self) -> None:
        downstream = HttpDownstream("s", "http://127.0.0.1:1")
        with self.assertRaises(DownstreamNotRun):
            raise downstream._broken("tools/list", "unreadable")

    def test_an_error_that_may_come_after_the_tool_ran_is_held(self) -> None:
        for number, error in enumerate((
            {"code": -32603, "message": "database went away"},
            {"code": -32000, "message": "timed out"},
            {"code": 0, "message": "boom"},
            {"message": "no code"},
            "boom",
        )):
            with self.subTest(error=error):
                self.tmp = Path(self._tmp.name) / str(number)
                self.tmp.mkdir()
                self.check_held(b"", error=error)

    def test_an_error_that_refuses_the_call_may_be_tried_again(self) -> None:
        for number, code in enumerate((-32700, -32600, -32601, -32602)):
            with self.subTest(code=code):
                self.tmp = Path(self._tmp.name) / str(number)
                self.tmp.mkdir()
                url, calls = self.server(b"", error={"code": code, "message": "refused"})
                answers, states = self.attempts(url)
                self.assertIn("did not run", answers[0])
                self.assertEqual(states, ["failed"])
                self.assertEqual(len(calls), 2)

    def test_a_local_server_that_answers_with_an_error(self) -> None:
        fake = Path(__file__).resolve().parent / "fixtures" / "fake_mcp_server.py"
        downstream = StdioDownstream("s", sys.executable, [str(fake)])
        downstream.start()
        self.addCleanup(downstream.close)
        with self.assertRaises(DownstreamUnknown):
            downstream.call_tool("rpc_error", {"code": -32603})
        with self.assertRaises(DownstreamNotRun):
            downstream.call_tool("rpc_error", {"code": -32602})
        self.assertIn("content", downstream.call_tool("null_error", {}))


class ResolveHeldTest(Base):
    class Provider:
        def __init__(self) -> None:
            self.sent: list[str] = []

        def execute(self, target: str, intent_key: str) -> str:
            self.sent.append(target)
            return "ref"

        def find(self, intent_key: str, target: str | None = None) -> str | None:
            return "found" if target == "known" else None

    def hold(self, step: str, arguments: dict) -> None:
        self.store.create_receipt("run", step, "act", arguments)

    def states(self) -> list[str]:
        return [r["state"] for r in self.store.snapshot()["receipts"]]

    def test_nothing_is_sent_again_unless_the_provider_says_it_is_safe(self) -> None:
        self.hold("1", {"target": "missing"})
        self.hold("2", {"target": "known"})
        provider = self.Provider()
        self.assertEqual(resolve_unknown(self.store, provider), 1)
        self.assertEqual(provider.sent, [])
        self.assertEqual(self.states(), ["unknown", "resolved"])

    def test_a_provider_that_says_it_is_safe_sends_again(self) -> None:
        self.hold("1", {"target": "missing"})
        provider = self.Provider()
        provider.safe_to_resend = True
        self.assertEqual(resolve_unknown(self.store, provider), 1)
        self.assertEqual(provider.sent, ["missing"])

    def test_a_receipt_with_no_target_does_not_stop_the_others(self) -> None:
        self.hold("1", {})
        self.hold("2", {"target": "known"})
        with self.assertRaisesRegex(UnresolvableReceiptError, "run:1"):
            resolve_unknown(self.store, self.Provider())
        self.assertEqual(self.states(), ["unknown", "resolved"])


class RecordedTest(Base):
    def test_a_repeat_that_is_not_run_is_recorded(self) -> None:
        with session(store=self.store) as ctx:
            tool = ctx.tool(lambda: 1, action="deploy", risk="destructive")
            for _ in range(2):
                approval = ctx.request_approval("deploy", {})
                ctx.approve(approval.approval_id, "person")
                result = tool(approval_id=approval.approval_id)
        self.assertEqual(result["decision"], "DEDUPLICATED")
        events = [t["event"] for t in self.store.snapshot()["traces"]]
        self.assertEqual(events.count("enforcement.repeat"), 1)

    def test_a_caller_refused_for_its_key_is_recorded_without_the_key(self) -> None:
        policy = GatewayPolicy(session_environment="prod")
        for path in ("/a", "/b"):
            policy.register(Route(path=path, upstream="https://x.invalid", action=path[1:]))
        self.store.save_virtual_key("scoped-key-value", "bot", ["/a"], None)
        with mock.patch.dict(os.environ, {"AGENT_GATEWAY": "1"}):
            server, _ = build_gateway_server(self.store, policy, port=0, token="start-token")
        url = self.serve(server)

        def post(path: str, key: str, message: dict) -> int:
            request = urllib.request.Request(
                url + path, data=json.dumps(message).encode(),
                headers={"Authorization": f"Bearer {key}"},
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code

        self.assertEqual(post("/a", "wrong-secret-value", {}), 401)
        self.assertEqual(post("/b", "scoped-key-value", {}), 403)
        self.assertEqual(post("/nothing", "start-token", {}), 403)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "b"}}
        self.assertEqual(post("/mcp", "scoped-key-value", call), 200)
        traces = self.store.snapshot()["traces"]
        self.assertEqual(
            [(t["event"], t["output"]["path"], t["output"]["caller"]) for t in traces],
            [
                ("gateway.denied", "/a", None),
                ("gateway.denied", "/b", "bot"),
                ("gateway.denied", "/nothing", None),
                ("gateway.denied", "/b", None),
            ],
        )
        stored = json.dumps(traces)
        for key in ("wrong-secret-value", "scoped-key-value", "start-token"):
            self.assertNotIn(key, stored)


class InputTest(Base):
    def test_a_variable_is_filled_in_for_cwd(self) -> None:
        with mock.patch.dict(os.environ, {"TOOLS_HOME": "/srv/tools"}):
            config = parse_proxy_config(
                {"servers": {"s": {"command": "x", "cwd": "${TOOLS_HOME}/db"}}}
            )
        self.assertEqual(config.servers[0].cwd, "/srv/tools/db")

    def test_an_unknown_risk_word_is_refused(self) -> None:
        with self.assertRaisesRegex(GatewayError, "risk must be"):
            GatewayPolicy().register(
                Route(path="/a", upstream="https://x.invalid", action="a", risk="reed")
            )


class ReportTest(Base):
    def test_every_repeat_runs_and_each_failure_is_counted(self) -> None:
        fixtures = Path(__file__).resolve().parent / "fixtures"

        def check(candidate: str, *extra: str) -> tuple[int, str]:
            args = build_parser().parse_args([
                "check", "--candidate-version", "v", "--db", str(self.tmp / "e.db"),
                "--candidate-file", str(fixtures / candidate), *extra,
            ])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                return run_check(args), output.getvalue()

        from agent_action_gateway.eval.golden import load_golden_set

        cases = [c for c in load_golden_set() if c.check_type != "rubric"][:12]
        cases_file = self.tmp / "cases.json"
        cases_file.write_text(json.dumps({"version": "golden-v1", "cases": [
            {"case_id": c.case_id, "task": c.task, "expected": c.expected,
             "check_type": c.check_type, "source": c.source, "catastrophic": True}
            for c in cases
        ]}))
        good = self.tmp / "good.json"
        good.write_text(json.dumps({c.case_id: c.expected for c in cases}))
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps({c.case_id: "wrong" for c in cases}))
        shared = ("--cases", str(cases_file))
        check(str(good), *shared, "--record-baseline")
        code, output = check(str(bad), *shared, "--repeat", "3")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("runs=3/3 | false-fails=3", output)

    def test_few_runs_are_pointed_out_without_changing_the_verdict(self) -> None:
        runs = {"bad": [{"event": "enforcement.fuse", "step": 1, "output": {"reason": "x"}}]}
        report = assess(runs, sample=1.0)
        self.assertIn("too few", render(report, promote=True))
        self.assertTrue(gate_status(report, promote=True))
        many = assess({f"r{i}": [] for i in range(10)}, sample=1.0)
        self.assertNotIn("too few", render(many, promote=False))


if __name__ == "__main__":
    unittest.main()
