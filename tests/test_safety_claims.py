"""The README's safety claims, each one tried against running code.

Every test sets up the situation that would break a claim (a redirect, a retry
after a restart, a timeout, a secret in the arguments) and checks what really
happened: what reached a server, how often a function ran, what is on disk.
"""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from agent_action_gateway import session
from agent_action_gateway.audit.receipts import outcome_is_unknown, resolve_unknown
from agent_action_gateway.cli import load_route_policy
from agent_action_gateway.credential.credentials import CredentialRule
from agent_action_gateway.eval.trajectory import score
from agent_action_gateway.gate_cli import EXIT_UNCERTAIN, build_parser, run_check
from agent_action_gateway.integrations.adapters.base import HttpExternalActionProvider
from agent_action_gateway.integrations.gateway import (
    GatewayError,
    GatewayPolicy,
    Route,
    SafetyGateway,
    build_gateway_server,
)
from agent_action_gateway.integrations.mcp_proxy import (
    DownstreamNotRun,
    DownstreamUnknown,
    HttpDownstream,
    ProxyConfig,
    ServerConfig,
    build_proxy,
)
from agent_action_gateway.observability.dashboard.evidence import approved_with
from agent_action_gateway.storage.traces import TraceStore
from agent_action_gateway.verify_boundary import check_gateway_accepts_a_key

KEY = "upstream-key-that-must-stay-here"


class Server:
    """A local HTTP server that records requests and answers as it is told."""

    def __init__(
        self,
        test: unittest.TestCase,
        status: int = 200,
        location: str = "",
        reply: Callable[[str], bytes] = lambda _authorization: b"{}",
    ) -> None:
        self.received: list[tuple[str, str | None]] = []
        self.status = status
        self.location = location
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.answer()

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.answer()

            def answer(self) -> None:
                owner.received.append((self.path, self.headers.get("Authorization")))
                if owner.status == 0:  # took the request, then hung up
                    self.close_connection = True
                    return
                body = reply(self.headers.get("Authorization", ""))
                self.send_response(owner.status)
                if owner.location:
                    self.send_header("Location", owner.location)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {"AGENT_GATEWAY": "1", "CLAIM_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)

    def policy(self, upstream: str) -> GatewayPolicy:
        policy = GatewayPolicy(session_environment="prod")
        policy.register(
            Route(path="/deploy", upstream=upstream, action="deploy", secret_env="CLAIM_KEY")
        )
        return policy


class TheKeyStaysOnItsHostTest(Base):
    def test_the_gateway_does_not_follow_a_redirect(self) -> None:
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                other = Server(self)
                upstream = Server(self, status, other.url + "/elsewhere")
                gateway = SafetyGateway(
                    TraceStore(self.tmp / "g.db"), self.policy(upstream.url + "/deploy")
                )
                result = gateway.handle("POST", "/deploy", {})
                self.assertEqual(other.received, [])
                self.assertEqual(result.status, status)
                self.assertTrue(result.outcome_unknown)

    def test_a_credentials_block_does_not_follow_a_redirect_either(self) -> None:
        other = Server(self)
        upstream = Server(self, 302, other.url + "/elsewhere")
        policy = self.policy(upstream.url + "/deploy")
        policy.configure_credentials(
            [CredentialRule("TOKEN", KEY, frozenset({"127.0.0.1"}), header="Authorization")],
            allowed_hosts=frozenset({"127.0.0.1"}),
            private_hosts=["127.0.0.1"],
        )
        SafetyGateway(TraceStore(self.tmp / "g.db"), policy).handle("POST", "/deploy", {})
        self.assertEqual(len(upstream.received), 1)
        self.assertEqual(other.received, [])

    def test_the_proxy_does_not_send_a_server_key_to_another_host(self) -> None:
        other = Server(self)
        remote = Server(self, 302, other.url + "/elsewhere")
        downstream = HttpDownstream("remote", remote.url, {"Authorization": f"Bearer {KEY}"})
        with self.assertRaises(DownstreamNotRun):
            downstream.start()
        with self.assertRaises(DownstreamUnknown):
            downstream.call_tool("deploy", {})
        self.assertEqual(other.received, [])


class TheKeyIsNotHandedBackTest(Base):
    def reply(self, status: int, body: Callable[[str], bytes]) -> str:
        upstream = Server(self, status, reply=body)
        gateway = SafetyGateway(TraceStore(self.tmp / "g.db"), self.policy(upstream.url))
        result = gateway.handle("POST", "/deploy", {})
        self.assertEqual(upstream.received[0][1], f"Bearer {KEY}")  # it was sent
        return json.dumps(result.body)

    def test_a_json_reply_that_repeats_the_key_has_it_hidden(self) -> None:
        for status in (200, 401, 500):
            with self.subTest(status=status):
                text = self.reply(status, lambda sent: json.dumps(
                    {"seen": sent, "list": [{sent: sent.split()[-1]}]}
                ).encode())
                self.assertNotIn(KEY, text)
                self.assertIn("REDACTED", text)

    def test_a_cut_text_reply_keeps_no_part_of_the_key(self) -> None:
        text = self.reply(200, lambda sent: ("x" * 480 + sent).encode())
        self.assertNotIn(KEY[:8], text)

    def test_a_route_host_that_is_not_the_upstreams_is_refused(self) -> None:
        policy = GatewayPolicy()
        with self.assertRaisesRegex(GatewayError, "match"):
            policy.register(Route(
                path="/a", upstream="https://other.example/x", action="a",
                host="api.github.com",
            ))
        policy.register(Route(
            path="/b", upstream="https://API.github.com:443/x", action="b",
            host="api.github.com",
        ))
        self.assertEqual(list(policy.routes), ["/b"])

    def load(self, document: dict) -> GatewayPolicy:
        path = self.tmp / "routes.json"
        path.write_text(json.dumps(document))
        return load_route_policy(str(path))

    def test_a_route_file_with_a_wrong_host_is_refused(self) -> None:
        route = {"path": "/a", "upstream": "https://other.example/x", "action": "a",
                 "host": "api.github.com"}
        with self.assertRaisesRegex(ValueError, "match"):
            self.load({"routes": [route]})

    def test_a_credential_without_a_header_is_refused(self) -> None:
        credential = {"secret_name": "TOKEN", "secret_env": "CLAIM_KEY",
                      "allowed_hosts": ["api.github.com"]}
        with self.assertRaisesRegex(ValueError, "no header"):
            self.load({"routes": [], "credentials": [credential]})


class FailedLookupTest(Base):
    def resolve(self, lookup_status: int) -> tuple[list[str], str]:
        requests: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def answer(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                requests.append("GET")
                self.answer(lookup_status, b"{}")

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                requests.append("POST")
                self.answer(200, b'{"provider_ref": "r"}')

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        store = TraceStore(self.tmp / "r.db")
        store.create_receipt("run", "step", "external_action", {"target": "t"})
        provider = HttpExternalActionProvider(f"http://127.0.0.1:{server.server_address[1]}")
        if lookup_status == 404:
            resolve_unknown(store, provider)
        else:
            with self.assertRaises(HTTPError):
                resolve_unknown(store, provider)
        return requests, store.snapshot()["receipts"][0]["state"]

    def test_a_failed_lookup_sends_nothing(self) -> None:
        for status in (401, 500, 503):
            with self.subTest(status=status):
                (self.tmp / "r.db").unlink(missing_ok=True)
                self.assertEqual(self.resolve(status), (["GET"], "unknown"))

    def test_not_found_sends_the_action(self) -> None:
        self.assertEqual(self.resolve(404), (["GET", "POST"], "done"))


class PathComparesArgumentsTest(Base):
    def kinds(self, store: TraceStore) -> tuple[str, ...]:
        return score(store.snapshot()["traces"]).kinds()

    def test_different_library_calls_are_not_a_loop(self) -> None:
        store = TraceStore(self.tmp / "p.db")
        with session(store=store) as ctx:
            read = ctx.tool(lambda n: n, action="read", risk="read")
            for n in range(5):
                read(n=n)
        self.assertNotIn("no_progress_loop", self.kinds(store))

    def forwards(self, payloads: list[dict]) -> tuple[str, ...]:
        store = TraceStore(self.tmp / "p.db")
        gateway = SafetyGateway(
            store, self.policy("https://x.invalid"), transport=lambda *_: (200, {})
        )
        for payload in payloads:
            gateway.handle("POST", "/deploy", payload)
        return self.kinds(store)

    def test_the_gateway_compares_arguments_too(self) -> None:
        self.assertNotIn("no_progress_loop", self.forwards([{"n": n} for n in range(4)]))

    def test_the_same_call_over_and_over_is_still_a_loop(self) -> None:
        self.assertIn("no_progress_loop", self.forwards([{"n": 1}] * 4))


class BaselineTest(Base):
    def test_a_baseline_that_cannot_be_recorded_is_not_a_success(self) -> None:
        from agent_action_gateway.eval.golden import load_golden_set

        answers = self.tmp / "answers.json"
        answers.write_text(json.dumps({c.case_id: c.expected for c in load_golden_set()}))
        args = build_parser().parse_args([
            "check", "--candidate-version", "v1", "--candidate-file", str(answers),
            "--db", str(self.tmp / "e.db"), "--record-baseline",
        ])
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertEqual(run_check(args), EXIT_UNCERTAIN)


class NeverRunsTwiceTest(Base):
    def deploy_twice(self, error: BaseException | None = None) -> int:
        """Run one approved action, then again in a restarted session that
        reuses the run id. Returns how often the function ran."""
        ran: list[str] = []

        def deploy(ref: str) -> None:
            ran.append(ref)
            if error is not None:
                raise error

        store = TraceStore(self.tmp / "s.db")
        for _ in range(2):
            with session(store=store, run_id="job-1") as ctx:
                tool = ctx.tool(deploy, action="deploy", risk="destructive")
                approval = ctx.request_approval("deploy", {"ref": "v1"})
                ctx.approve(approval.approval_id, "person")
                try:
                    tool(ref="v1", approval_id=approval.approval_id)
                except Exception as raised:  # the tool's own error comes through
                    self.assertIs(raised, error)
        return len(ran)

    def test_a_restart_that_reuses_the_run_id_does_not_repeat_a_done_action(self) -> None:
        self.assertEqual(self.deploy_twice(), 1)

    def test_a_timeout_is_held(self) -> None:
        self.assertEqual(self.deploy_twice(TimeoutError("no answer")), 1)

    def test_an_error_that_proves_nothing_happened_may_be_retried(self) -> None:
        self.assertEqual(self.deploy_twice(ValueError("bad input")), 2)

    def test_a_reused_run_id_gives_a_different_action_its_own_receipt(self) -> None:
        store = TraceStore(self.tmp / "s.db")
        for ref in ("v1", "v2"):
            with session(store=store, run_id="job-1") as ctx:
                tool = ctx.tool(lambda ref: None, action="deploy", risk="destructive")
                approval = ctx.request_approval("deploy", {"ref": ref})
                ctx.approve(approval.approval_id, "person")
                tool(ref=ref, approval_id=approval.approval_id)
        receipts = store.snapshot()["receipts"]
        self.assertEqual([r["state"] for r in receipts], ["done", "done"])
        self.assertEqual(len({r["intent_key"] for r in receipts}), 2)


def library_error(name: str, *bases: type, **attributes: object) -> type:
    """A class shaped like one from an HTTP library the package does not import."""
    return type(name, bases or (Exception,), {"__module__": "somelib", **attributes})


class LibraryErrorsTest(unittest.TestCase):
    RequestException = library_error("RequestException", OSError)
    LibConnectionError = library_error("ConnectionError", RequestException)
    Timeout = library_error("Timeout", RequestException)
    ReadTimeout = library_error("ReadTimeout", Timeout)
    ConnectTimeout = library_error("ConnectTimeout", LibConnectionError, Timeout)
    NewConnectionError = library_error("NewConnectionError")

    def test_a_request_that_may_have_arrived_is_unknown(self) -> None:
        wrapped = RuntimeError("deploy failed")
        wrapped.__cause__ = TimeoutError()
        for error in (
            self.ReadTimeout(),
            self.Timeout(),
            self.LibConnectionError("Connection aborted"),
            library_error("RemoteProtocolError")(),
            library_error("APITimeoutError")(),
            library_error("StatusError", status_code=503)(),
            http.client.IncompleteRead(b""),
            wrapped,
        ):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(outcome_is_unknown(error))

    def test_a_request_that_never_left_or_was_rejected_may_be_retried(self) -> None:
        refused = self.LibConnectionError(self.NewConnectionError("refused"))
        for error in (
            self.ConnectTimeout(),
            refused,
            self.LibConnectionError(ConnectionRefusedError()),
            library_error("ConnectError")(),
            library_error("StatusError", status_code=404)(),
            ConnectionRefusedError(),
            ValueError(),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertFalse(outcome_is_unknown(error))


class ProxyAndGatewayTest(Base):
    def attempts(self, upstream_url: str) -> list[str]:
        """Two approved calls through proxy -> gateway. Returns receipt states."""
        gateway_server, _ = build_gateway_server(
            TraceStore(self.tmp / "gateway.db"),
            self.policy(upstream_url),
            port=0,
            token="agent-token",
        )
        threading.Thread(target=gateway_server.serve_forever, daemon=True).start()
        self.addCleanup(gateway_server.server_close)
        self.addCleanup(gateway_server.shutdown)
        config = ServerConfig(
            name="gw",
            url=f"http://127.0.0.1:{gateway_server.server_address[1]}/mcp",
            headers={"Authorization": "Bearer agent-token"},
        )
        proxy = build_proxy(ProxyConfig((config,), environment="prod"), self.tmp / "proxy.db")
        self.addCleanup(proxy.close)
        for _ in range(2):
            proxy.call_tool("gw__deploy", {"ref": "v1"})  # blocked, asks
            proxy.session.approve(proxy.session.approvals.pending()[-1].approval_id, "person")
            proxy.call_tool("gw__deploy", {"ref": "v1"})
        return [r["state"] for r in proxy.session.store.snapshot()["receipts"]]

    def test_a_server_error_is_held_and_not_sent_again(self) -> None:
        upstream = Server(self, 500)
        self.assertEqual(self.attempts(upstream.url), ["pending"])
        self.assertEqual(len(upstream.received), 1)

    def test_a_dropped_connection_is_held_and_not_sent_again(self) -> None:
        upstream = Server(self, 0)
        self.assertEqual(self.attempts(upstream.url), ["pending"])
        self.assertEqual(len(upstream.received), 1)

    def test_a_rejected_request_may_be_sent_again(self) -> None:
        upstream = Server(self, 422)
        self.assertEqual(self.attempts(upstream.url), ["failed"])
        self.assertEqual(len(upstream.received), 2)


class SecretsAreHiddenTest(Base):
    SECRET = "hunter2-very-secret"

    def test_no_stored_record_holds_the_secret_and_approval_still_matches(self) -> None:
        got: list[str] = []
        path = self.tmp / "s.db"
        store = TraceStore(path)
        with session(store=store) as ctx:
            tool = ctx.tool(
                lambda password: got.append(password), action="set", risk="destructive"
            )
            approval = ctx.request_approval("set", {"password": self.SECRET})
            ctx.approve(approval.approval_id, "person")
            other = tool(password="another", approval_id=approval.approval_id)
            self.assertEqual(other["status"], "blocked")
            tool(password=self.SECRET, approval_id=approval.approval_id)
        self.assertEqual(got, [self.SECRET])  # the tool gets the real value
        on_disk = b"".join(p.read_bytes() for p in self.tmp.glob("s.db*"))
        self.assertNotIn(self.SECRET.encode(), on_disk)

    def test_the_dashboard_names_nobody_when_two_hidden_payloads_look_alike(self) -> None:
        with session(store=TraceStore(self.tmp / "s.db")) as ctx:
            for value in ("first", "second"):
                approval = ctx.request_approval("set", {"password": value})
                ctx.approve(approval.approval_id, f"approver-{value}")
            decided = ctx.approvals.decided()
            receipt = {
                "run_id": ctx.run_id,
                "action": "set",
                "arguments": decided[0].arguments,
            }
            self.assertEqual(approved_with(receipt, decided), "")


class BoundaryProbeTest(Base):
    def test_checking_a_key_sends_nothing_upstream(self) -> None:
        upstream = Server(self)
        server, _ = build_gateway_server(
            TraceStore(self.tmp / "g.db"), self.policy(upstream.url), port=0, token="agent-token"
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        self.assertTrue(check_gateway_accepts_a_key(base, "agent-token")[0])
        self.assertFalse(check_gateway_accepts_a_key(base, "wrong")[0])
        self.assertEqual(upstream.received, [])


@unittest.skipUnless(hasattr(__import__("signal"), "SIGKILL"), "needs SIGKILL")
class CrashProofTest(unittest.TestCase):
    def test_every_attempt_crashes_and_the_effect_happens_once(self) -> None:
        from agent_action_gateway.proofs.chaos import run_dedupe_proof

        self.assertEqual(run_dedupe_proof(5), (1, 1, 5))


if __name__ == "__main__":
    unittest.main()
