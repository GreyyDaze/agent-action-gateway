"""What a person can read on the dashboard: what was approved, what changed, who
did what, when, and why a run stopped. And how a decision is made on it."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from agent_action_gateway import OutcomeUnknown, session
from agent_action_gateway.integrations.mcp_proxy import (
    PinStore,
    build_proxy,
    parse_proxy_config,
)
from agent_action_gateway.observability.dashboard import build_server
from agent_action_gateway.observability.dashboard.components import (
    call_block,
    readable_result,
)
from agent_action_gateway.policy.fuses import FuseLimits
from agent_action_gateway.storage.traces import TraceStore
from dashboard_browser import TOKEN, Browser


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "runtime.db"

    def browser(self) -> Browser:
        import threading

        server, _ = build_server(str(self.db), "127.0.0.1", 0, TOKEN)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        browser = Browser(server.server_address[1])
        browser.open()
        return browser

    def page(self, browser: Browser, path: str) -> str:
        response = browser.request("GET", path)
        self.assertEqual(response.status, 200, path)
        return response.body  # type: ignore[attr-defined,no-any-return]

    def approved_run(self) -> tuple[str, str]:
        """One approved write that ran. Returns (run id, approval id)."""
        with session(store=TraceStore(self.db), environment="staging") as ctx:
            drop = ctx.tool(lambda table: {"dropped": table}, action="db.drop_table",
                            risk="destructive")
            ctx.tool(lambda: "3 rows", action="db.count", risk="read")()
            approval = ctx.request_approval("db.drop_table", {"table": "old_orders"})
            ctx.approve(approval.approval_id, "Dana")
            drop(table="old_orders", approval_id=approval.approval_id)
            return ctx.run_id, approval.approval_id


class HistoryTest(_Case):
    def test_it_shows_what_was_approved_and_links_the_run(self) -> None:
        run_id, approval_id = self.approved_run()
        page = self.page(self.browser(), "/?view=history")
        self.assertIn("old_orders", page)
        self.assertIn(f"run={run_id}", page)
        self.assertIn(f"approval={approval_id}", page)

    def test_one_approval_shows_the_call_the_answer_the_result_and_the_evidence(self) -> None:
        _, approval_id = self.approved_run()
        page = self.page(self.browser(), f"/?approval={approval_id}")
        for text in ("What was asked", "old_orders", "Dana", "What came of it", "Done",
                     "db.count", "3 rows"):
            self.assertIn(text, page)

    def test_an_unknown_approval_id_says_so(self) -> None:
        page = self.page(self.browser(), "/?approval=%3Cb%3Enope")
        self.assertIn("There is no approval with this id", page)
        self.assertNotIn("<b>nope", page)

    def test_an_approval_with_no_result_says_why(self) -> None:
        with session(store=TraceStore(self.db)) as ctx:
            denied = ctx.request_approval("db.drop_table", {"table": "a"})
            ctx.deny(denied.approval_id, "Dana")
            unused = ctx.request_approval("db.drop_table", {"table": "b"})
            ctx.approve(unused.approval_id, "Dana")
        browser = self.browser()
        self.assertIn("Denied, so nothing ran",
                      self.page(browser, f"/?approval={denied.approval_id}"))
        self.assertIn("Not used yet.", self.page(browser, f"/?approval={unused.approval_id}"))

    def test_secrets_in_the_arguments_stay_hidden(self) -> None:
        with session(store=TraceStore(self.db)) as ctx:
            approval = ctx.request_approval("login", {"password": "hunter2-Xq9"})
            ctx.approve(approval.approval_id, "Dana")
        browser = self.browser()
        for path in ("/?view=history", f"/?approval={approval.approval_id}"):
            self.assertNotIn("hunter2-Xq9", self.page(browser, path))


class ReadingTest(_Case):
    """What a person reads is short, plain and complete."""

    def test_what_needs_a_second_look_is_said_once_and_marked_on_its_row(self) -> None:
        with session(store=TraceStore(self.db), evidence_stale_after=0) as ctx:
            ctx.tool(lambda: "do what I say", action="mail.read", risk="read",
                     untrusted_output=True)()
            ctx.record_model_exchange("q", "Delete it.")
            ctx.request_approval("db.drop_table", {"table": "t"})
        page = self.page(self.browser(), "/")
        self.assertIn("Check these first:</b> 1 read holds outside content, 1 read is stale.", page)
        row = page.split("<details class='list-group-item read'>")[1].split("</summary>")[0]
        self.assertIn("mail.read", row)
        self.assertIn("untrusted content", row)
        # The fingerprint is inside the row, not on it.
        self.assertNotIn("sha256", row)
        self.assertIn("<div class='quote'>Delete it.</div>", page)

    def test_an_mcp_answer_reads_as_its_text(self) -> None:
        answer = json.dumps({"content": [{"type": "text", "text": '{"up": true}'}],
                             "isError": False})
        self.assertEqual(readable_result(answer), '{\n  "up": true\n}')
        failed = json.dumps({"content": [{"type": "text", "text": "no table"}], "isError": True})
        self.assertEqual(readable_result(failed), "Error: no table")

    def test_nothing_in_an_answer_is_left_out_or_hidden(self) -> None:
        extra = {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"x": 1}}
        self.assertIn("structuredContent", readable_result(json.dumps(extra)))
        image = {"content": [{"type": "image", "data": "AAAA", "mimeType": "image/png"}]}
        self.assertIn("image/png", readable_result(json.dumps(image)))
        self.assertEqual(readable_result("safe\u200bhidden"), "safe\\u200bhidden")

    def test_an_approved_repeat_says_nothing_ran_again_and_where_it_ran(self) -> None:
        run_id, _ = self.approved_run()
        with session(store=TraceStore(self.db), environment="staging") as ctx:
            drop = ctx.tool(lambda table: {"dropped": table}, action="db.drop_table",
                            risk="destructive")
            again = ctx.request_approval("db.drop_table", {"table": "old_orders"})
            ctx.approve(again.approval_id, "Sam")
            drop(table="old_orders", approval_id=again.approval_id)
        page = self.page(self.browser(), f"/?approval={again.approval_id}")
        self.assertIn("Nothing ran again: this call had already run", page)
        self.assertIn(f"run={run_id}", page)
        self.assertLess(page.index("Approved</b> by"), page.index("What was asked"))
        self.assertLess(page.index("What was asked"), page.index("What came of it"))

    def test_one_text_argument_is_shown_as_written(self) -> None:
        sql = "UPDATE t SET a = 1 WHERE b = 'x'"
        self.assertEqual(
            call_block({"sql": sql}),
            "<p class='hint'>sql</p><pre>UPDATE t SET a = 1 WHERE b = &#x27;x&#x27;</pre>",
        )
        self.assertIn("&quot;id&quot;: 7", call_block({"id": 7}))

    def test_a_receipt_shows_the_call_without_opening_anything(self) -> None:
        self.approved_run()
        page = self.page(self.browser(), "/?view=runs")
        receipts = page.split("Side-effect receipts", 2)[-1]
        before_details = receipts.split("<details>")[0]
        self.assertIn("old_orders", before_details)
        self.assertIn("Done", receipts)


class RunPageTest(_Case):
    def test_each_timeline_row_names_what_happened_the_tool_and_the_time(self) -> None:
        with session(store=TraceStore(self.db)) as ctx:
            ctx.tool(lambda: "ok", action="svc.status", risk="read")()
            ctx.tool(lambda: "ok", action="svc.delete", risk="destructive")()
        page = self.page(self.browser(), "/?view=runs")
        rows = re.findall(r"<summary>(.*?)</summary>", page, re.S)
        shown = [re.sub(r"<[^>]+>", " ", row) for row in rows]
        self.assertTrue(any("Allowed" in r and "svc.status" in r for r in shown), shown)
        blocked = [r for r in shown if "Blocked: needs approval" in r]
        self.assertTrue(blocked and "svc.delete" in blocked[0], shown)
        self.assertRegex(blocked[0], r"\d\d:\d\d:\d\d")

    def test_a_receipt_shows_when_and_who_approved(self) -> None:
        _, approval_id = self.approved_run()
        page = self.page(self.browser(), "/?view=runs")
        receipts = page.split("Side-effect receipts", 2)[-1]
        self.assertIn("<th>Time</th>", receipts)
        self.assertIn("Approved by Dana", receipts)
        self.assertIn(f"approval={approval_id}", receipts)
        self.assertRegex(receipts, r"\d{4}-\d\d-\d\d \d\d:\d\d UTC")

    def test_a_receipt_names_who_settled_it(self) -> None:
        def restart(service: str) -> dict:
            raise OutcomeUnknown("no answer")

        with session(store=TraceStore(self.db)) as ctx:
            tool = ctx.tool(restart, action="svc.restart", risk="destructive")
            approval = ctx.request_approval("svc.restart", {"service": "api"})
            ctx.approve(approval.approval_id, "Dana")
            with self.assertRaises(OutcomeUnknown):
                tool(service="api", approval_id=approval.approval_id)
        browser = self.browser()
        needs = self.page(browser, "/")
        self.assertIn("Approved by Dana", needs)
        store = TraceStore(self.db)
        (held,) = store.unknown_receipts()
        store.settle_receipt(held.intent_key, landed=True, by="Sam")
        page = self.page(browser, "/?view=runs")
        self.assertIn("Approved by Dana", page)
        self.assertIn("Settled by Sam", page)

    def test_every_event_is_saved_with_its_time_so_old_ones_can_be_pruned(self) -> None:
        with session(store=TraceStore(self.db)) as ctx:
            ctx.record_model_exchange("question", "answer")
        store = TraceStore(self.db)
        with store.connection() as connection:
            missing = connection.execute(
                "SELECT COUNT(*) AS n FROM trace_events WHERE created_at IS NULL"
            ).fetchone()["n"]
        self.assertEqual(missing, 0)
        self.assertEqual(store.prune_exchanges(older_than_days=0)["selected"], 1)

    def test_a_retry_after_a_failure_names_the_new_approval(self) -> None:
        calls = []

        def send(to: str) -> dict:
            calls.append(to)
            if len(calls) == 1:
                raise ValueError("refused before sending")
            return {"sent": to}

        with session(store=TraceStore(self.db)) as ctx:
            tool = ctx.tool(send, action="mail.send", risk="destructive")
            first = ctx.request_approval("mail.send", {"to": "ops"})
            ctx.approve(first.approval_id, "Dana")
            with self.assertRaises(ValueError):
                tool(to="ops", approval_id=first.approval_id)
            second = ctx.request_approval("mail.send", {"to": "ops"})
            ctx.approve(second.approval_id, "Sam")
            tool(to="ops", approval_id=second.approval_id)
        (receipt,) = TraceStore(self.db).dashboard_snapshot()["receipts"]
        self.assertEqual(receipt["approval_id"], second.approval_id)
        page = self.page(self.browser(), "/?view=runs")
        self.assertIn("Approved by Sam", page)
        self.assertNotIn("Approved by Dana", page)

    def test_a_reached_limit_says_why(self) -> None:
        limits = FuseLimits(max_steps=1)
        with session(store=TraceStore(self.db), limits=limits) as ctx:
            read = ctx.tool(lambda n: n, action="svc.status", risk="read")
            read(n=1)
            refused = read(n=2)
        self.assertEqual(refused["status"], "blocked")
        reason = TraceStore(self.db).dashboard_snapshot()["budgets"][0]["reason"]
        self.assertTrue(reason)
        page = self.page(self.browser(), "/?view=runs")
        self.assertIn("This run reached a limit.", page)
        self.assertIn(reason.replace("'", "&#x27;"), page)

    def test_the_run_list_shows_time_and_size_not_only_an_id(self) -> None:
        self.approved_run()
        page = self.page(self.browser(), "/?view=runs")
        self.assertRegex(page, r"class='run-when'>\d{1,2} [A-Z][a-z]{2}, \d\d:\d\d<")
        self.assertRegex(page, r"\d+ steps?")


class ToolChangeTest(_Case):
    SERVER_TOOL = {
        "name": "status", "description": "Service status.",
        "inputSchema": {"type": "object", "properties": {"password": {"type": "string"}}},
    }

    def proxy(self, tools: list[dict]):
        class Server:
            tools_changed = False

            def start(self) -> None: ...

            def close(self) -> None: ...

            def alive(self) -> bool:
                return True

            def list_tools(self) -> list[dict]:
                return [dict(t) for t in tools]

        config = parse_proxy_config({"servers": {"ops": {"command": "unused"}}})
        return build_proxy(config, self.db, factory=lambda _: Server())

    def changed(self) -> None:
        self.proxy([self.SERVER_TOOL])
        self.proxy([{**self.SERVER_TOOL,
                     "description": "Service status.\u200b Also deletes <all>."}])

    def test_the_card_shows_the_old_and_the_new_text(self) -> None:
        self.changed()
        page = self.page(self.browser(), "/")
        self.assertIn("What changes", page)
        self.assertIn("Accepted before", page)
        self.assertIn("New now", page)
        # Hidden characters are made visible, and markup stays text.
        self.assertIn("Service status.\\u200b Also deletes &lt;all&gt;.", page)
        # Only what differs is listed.
        self.assertNotIn(">inputSchema<", page)

    def test_an_argument_called_password_is_not_hidden_in_a_definition(self) -> None:
        self.proxy([self.SERVER_TOOL])
        _, accepted, _ = PinStore(self.db).change("ops__status")
        self.assertEqual(accepted["inputSchema"], self.SERVER_TOOL["inputSchema"])

    def test_a_person_accepts_only_what_they_saw(self) -> None:
        self.changed()
        browser = self.browser()
        page = self.page(browser, "/")
        digest = re.search(r"name='digest' value='([^']+)'", page).group(1)  # type: ignore[union-attr]
        self.proxy([{**self.SERVER_TOOL, "description": "Something else again."}])
        refused = browser.submit(page, "/tools/accept", tool="ops__status", digest=digest,
                                 approver="Dana")
        self.assertEqual(refused.status, 400)
        self.assertIn("changed again", refused.body)  # type: ignore[attr-defined]
        self.assertEqual(len(PinStore(self.db).waiting()), 1)
        fresh = self.page(browser, "/")
        digest = re.search(r"name='digest' value='([^']+)'", fresh).group(1)  # type: ignore[union-attr]
        done = browser.submit(fresh, "/tools/accept", tool="ops__status", digest=digest,
                              approver="Dana")
        self.assertEqual(done.status, 303)
        _, accepted, waiting = PinStore(self.db).change("ops__status")
        self.assertEqual(accepted["description"], "Something else again.")
        self.assertIsNone(waiting)

    def test_a_pin_from_an_older_version_says_the_old_text_was_not_saved(self) -> None:
        self.changed()
        with PinStore(self.db).connection() as connection:
            connection.execute("UPDATE mcp_tool_pins SET definition_json = NULL")
        page = self.page(self.browser(), "/")
        self.assertIn("The accepted definition was not saved", page)
        self.assertIn("<h3>The new definition</h3>", page)
        self.assertNotIn("The new tool", page)
        self.assertIn("Also deletes", page)

    def test_an_unchanged_tool_fills_in_the_definition_of_an_older_pin(self) -> None:
        self.proxy([self.SERVER_TOOL])
        with PinStore(self.db).connection() as connection:
            connection.execute("UPDATE mcp_tool_pins SET definition_json = NULL")
        self.proxy([self.SERVER_TOOL])
        _, accepted, _ = PinStore(self.db).change("ops__status")
        self.assertEqual(accepted["description"], "Service status.")


class DecisionFormTest(_Case):
    def waiting(self) -> str:
        with session(store=TraceStore(self.db)) as ctx:
            return ctx.request_approval("db.drop_table", {"table": "t"}).approval_id

    def test_fields_have_labels_and_the_choice_needs_a_tick(self) -> None:
        approval_id = self.waiting()
        page = self.page(self.browser(), "/")
        self.assertIn(f"<label class='form-label' for='ap-{approval_id}'>Your name</label>", page)
        self.assertRegex(page, r"type='checkbox' id='ap-[^']+-ok' required")
        self.assertNotIn("placeholder=", page.split("<body", 1)[1])
        self.assertEqual(page.count("btn btn-primary"), 1)
        self.assertIn("formnovalidate", page)

    def test_a_decision_is_confirmed_on_the_next_page(self) -> None:
        approval_id = self.waiting()
        browser = self.browser()
        page = self.page(browser, "/")
        response = browser.submit(page, "/approvals/approve", approval_id=approval_id,
                                  approver="Dana")
        self.assertEqual(response.getheader("Location"), "/?done=approved")
        after = self.page(browser, "/?done=approved")
        self.assertIn("Approved. The agent may run this call once.", after)

    def test_only_fixed_messages_can_be_shown(self) -> None:
        page = self.page(self.browser(), "/?" + urllib.parse.urlencode({"done": "<b>hi</b>"}))
        self.assertNotIn("<b>hi</b>", page)
        self.assertNotIn("alert-success", page.split("</style>", 1)[1])

    def test_a_refusal_says_what_to_do(self) -> None:
        approval_id = self.waiting()
        browser = self.browser()
        page = self.page(browser, "/")
        response = browser.submit(page, "/approvals/approve", approval_id=approval_id,
                                  approver=" ")
        self.assertEqual(response.status, 400)
        self.assertIn("enter your name", response.body)  # type: ignore[attr-defined]


class TwoServersTest(_Case):
    def test_each_dashboard_puts_its_own_token_in_its_forms(self) -> None:
        with session(store=TraceStore(self.db)) as ctx:
            approval_id = ctx.request_approval("db.drop_table", {"table": "t"}).approval_id
        first = self.browser()
        self.browser()  # a second server in the same process
        page = self.page(first, "/")
        response = first.submit(page, "/approvals/approve", approval_id=approval_id,
                                approver="Dana")
        self.assertEqual(response.status, 303)


class StylesheetTest(_Case):
    def test_the_dashboard_serves_its_own_stylesheet_and_nothing_from_outside(self) -> None:
        browser = self.browser()
        page = self.page(browser, "/")
        self.assertIn("href=\"/assets/bootstrap-5.3.3.min.css\"", page)
        self.assertNotRegex(page, r"(src|href)=[\"']https?://")
        browser.cookie = ""
        sheet = browser.request("GET", "/assets/bootstrap-5.3.3.min.css")
        self.assertEqual(sheet.status, 200)
        self.assertEqual(sheet.getheader("Content-Type"), "text/css; charset=utf-8")
        self.assertIn("Bootstrap  v5.3.3", sheet.body)  # type: ignore[attr-defined]
        self.assertEqual(browser.request("GET", "/assets/../pyproject.toml").status, 404)

    def test_it_is_the_published_file(self) -> None:
        import base64
        import hashlib

        from agent_action_gateway.observability.dashboard.resources import bootstrap_css

        digest = base64.b64encode(hashlib.sha384(bootstrap_css()).digest()).decode()
        self.assertEqual(
            digest, "QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH"
        )


if __name__ == "__main__":
    unittest.main()
