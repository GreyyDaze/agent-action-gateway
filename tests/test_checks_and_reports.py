"""Limits, approvals, records and reports behave as the docs describe them."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_action_gateway import FuseLimits, session
from agent_action_gateway.eval.golden import load_golden_set
from agent_action_gateway.eval.online import assess
from agent_action_gateway.eval.trajectory import score
from agent_action_gateway.gate_cli import EXIT_USAGE, build_parser, run_check
from agent_action_gateway.integrations.mcp_proxy import MCPProxy, parse_proxy_config
from agent_action_gateway.observability.dashboard import build_server
from agent_action_gateway.policy.locks import ApprovalStore
from agent_action_gateway.storage.traces import TraceStore


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.store = TraceStore(self.tmp / "runtime.db")


class TimeLimitTest(Base):
    def run_slow_agent(self) -> str:
        with session(store=self.store, limits=FuseLimits(max_wall_seconds=0.05)) as ctx:
            return ctx.run(lambda task: time.sleep(0.2), "task")["status"]

    def test_a_run_over_time_in_another_thread_is_reported_blocked(self) -> None:
        statuses: list[str] = []
        worker = threading.Thread(target=lambda: statuses.append(self.run_slow_agent()))
        worker.start()
        worker.join()
        self.assertEqual(statuses, ["blocked"])

    def test_an_agent_that_swallows_the_interrupt_is_still_blocked(self) -> None:
        def stubborn(task: str) -> str:
            with contextlib.suppress(Exception):
                time.sleep(0.2)
            return "done"

        with session(store=self.store, limits=FuseLimits(max_wall_seconds=0.05)) as ctx:
            self.assertEqual(ctx.run(stubborn, "task")["status"], "blocked")

    def test_using_every_step_is_not_going_over_time(self) -> None:
        with session(store=self.store, limits=FuseLimits(max_steps=1)) as ctx:
            read = ctx.tool(lambda: 1, action="read", risk="read")
            result = ctx.run(lambda task: read()["decision"], "task")
        self.assertEqual(result["status"], "completed")


class ApprovalOnAReadTest(Base):
    def test_a_read_that_requires_approval_waits_for_one(self) -> None:
        ran: list[str] = []
        with session(store=self.store) as ctx:
            read = ctx.tool(
                lambda who: ran.append(who), action="payroll.read", risk="read",
                requires_approval=True,
            )
            refused = read(who="a")
            self.assertEqual((refused["status"], refused["needs_approval"]), ("blocked", True))
            approval = ctx.request_approval("payroll.read", {"who": "a"})
            ctx.approve(approval.approval_id, "person")
            self.assertEqual(read(who="a", approval_id=approval.approval_id)["status"], "allowed")
            self.assertEqual(read(who="a", approval_id=approval.approval_id)["status"], "blocked")
        self.assertEqual(ran, ["a"])


class RefusalRecordTest(Base):
    def blocked_write(self) -> list[dict]:
        with session(store=self.store, run_id="r") as ctx:
            ctx.tool(lambda: 1, action="note.write", risk="write")()
        return self.store.snapshot()["traces"]

    def test_a_refusal_records_the_action_the_risk_and_the_reason(self) -> None:
        record = next(t for t in self.blocked_write() if t["event"] == "enforcement.approval")
        output = record["output"]
        self.assertEqual((output["action"], output["risk"]), ("note.write", "write"))
        self.assertIn("approval", output["reason"])

    def test_a_blocked_action_counts_as_attempted(self) -> None:
        result = score(self.blocked_write(), expected_actions=["note.write"])
        self.assertEqual(result.kinds(), ("unapproved_destructive",))


class ChangedRuleTest(Base):
    def test_the_client_is_told_when_only_a_rule_changes(self) -> None:
        class Server:
            name = "s"
            tools_changed = False

            def list_tools(self) -> list[dict]:
                return [{"name": "q", "inputSchema": {"type": "object"}}]

        base = {"servers": {"s": {"command": "x"}}}
        config = parse_proxy_config(base)
        with session(store=self.store) as ctx:
            proxy = MCPProxy({"s": Server()}, ctx, configs={"s": config.servers[0]})
            for change in (
                {"rules": [{"match": "s__q", "risk": "read"}]},
                {"rules": [{"match": "s__q", "argument": "sql", "check": "sql"}]},
                {"require": [{"match": "s__q", "arguments": ["id"]}]},
            ):
                with self.subTest(change=change):
                    new = parse_proxy_config({**base, **change})
                    self.assertTrue(proxy.reload(new))
                    self.assertFalse(proxy.reload(new))


class ApprovalHistoryTest(Base):
    def test_older_approvals_can_all_be_shown(self) -> None:
        approvals = ApprovalStore(self.store)
        for number in range(53):
            item = approvals.request(
                f"act-{number:02d}", {}, datetime.now(UTC) + timedelta(minutes=5)
            )
            approvals.approve(item.approval_id, "person")
        server, _ = build_server(str(self.tmp / "runtime.db"), "127.0.0.1", 0, "token")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def page(query: str) -> str:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/{query}",
                headers={"Authorization": "Bearer token"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.read().decode()

        first = page("?view=history")
        self.assertNotIn("act-02", first)
        self.assertIn("act-03", first)
        self.assertIn("Show all", first)
        everything = page("?view=history&history=all")
        self.assertIn("act-00", everything)
        self.assertNotIn("Show all", everything)


class GateInputTest(Base):
    def test_bad_input_is_a_usage_error_not_a_failed_gate(self) -> None:
        good = self.tmp / "answers.json"
        good.write_text(json.dumps({c.case_id: c.expected for c in load_golden_set()}))
        partial = self.tmp / "partial.json"
        partial.write_text("{}")
        broken = self.tmp / "broken.json"
        broken.write_text("{")
        for extra in (
            ["--cases", str(partial), "--candidate-file", str(good)],
            ["--cases", str(self.tmp), "--candidate-file", str(good)],
            ["--candidate-file", str(partial)],
            ["--candidate-file", str(broken)],
            ["--candidate-file", str(self.tmp / "missing.json")],
            ["--candidate-file", str(good), "--repeat", "0"],
        ):
            with self.subTest(extra=extra):
                args = build_parser().parse_args([
                    "check", "--candidate-version", "v1",
                    "--db", str(self.tmp / "e.db"), *extra,
                ])
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(run_check(args), EXIT_USAGE)


class DisagreementTest(unittest.TestCase):
    runs = {
        "clean": [],
        "faulted": [{"event": "enforcement.fuse", "step": 1, "output": {"reason": "limit"}}],
    }

    def test_both_kinds_of_disagreement_are_listed(self) -> None:
        report = assess(self.runs, sample=1.0, blocked_run_ids=["clean"])
        self.assertEqual(sorted(report.disagreements), ["clean", "faulted"])

    def test_agreement_is_not_listed(self) -> None:
        report = assess(self.runs, sample=1.0, blocked_run_ids=["faulted"])
        self.assertEqual(report.disagreements, [])

    def test_without_marks_there_is_nothing_to_disagree_with(self) -> None:
        self.assertEqual(assess(self.runs, sample=1.0).disagreements, [])


if __name__ == "__main__":
    unittest.main()
