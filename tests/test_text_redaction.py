"""Secrets written inside the text a tool or model sends are hidden in the records."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path

from agent_action_gateway.guards.redaction import redact
from agent_action_gateway.integrations.mcp_proxy import build_proxy, parse_proxy_config
from agent_action_gateway.policy.locks import evidence_copy_matches, freeze_read

SECRET = "hunter2-Xq9"


def hidden(text: str) -> str:
    return redact(text, text_secrets=True)


class SecretsInTextTest(unittest.TestCase):
    def test_secrets_next_to_their_name_are_hidden(self) -> None:
        for text in (
            f'{{"password": "{SECRET}"}}',
            f'[{{"id": 1, "api_key": "{SECRET}"}}]',
            f'Result: {{"token": "{SECRET}"}} (1 row)',
            f"[{{'password': '{SECRET}', 'id': 1}}]",
            f"[{{'client_secret': Decimal('1'), 'password': 'two words {SECRET}'}}]",
            f"UPDATE users SET password = '{SECRET}'",
            f"password = 'it''s {SECRET}'",
            f"PASSWORD={SECRET}",
            f"export API_KEY={SECRET}\nREGION=eu",
            f"host=db user=app password={SECRET} dbname=x",
            f"https://example.test/cb?access_token={SECRET}&state=1",
            f"db:\n  password: {SECRET}\n  port: 5432",
            f"Authorization: Basic {SECRET}",
            f"postgres://app:{SECRET}@db:5432/staging",
            f"redis://:{SECRET}@cache/0",
            f"postgres://app:p@{SECRET}@db.example.com/x",
        ):
            with self.subTest(text=text):
                cleaned = hidden(text)
                self.assertNotIn(SECRET, cleaned)
                self.assertIn("[REDACTED", cleaned)
                self.assertEqual(hidden(cleaned), cleaned)

    def test_json_inside_json_inside_a_result_is_hidden(self) -> None:
        inner = json.dumps({"service": "api", "password": SECRET})
        result = {"content": [{"type": "text", "text": inner}], "isError": False}
        for value in (result, json.dumps(result)):
            with self.subTest(kind=type(value).__name__):
                cleaned = hidden(value)
                self.assertNotIn(SECRET, str(cleaned))
                self.assertIn("service", str(cleaned))

    def test_ordinary_text_is_left_exactly_as_it_was(self) -> None:
        for text in (
            '{"service": "api", "up": true,  "restarts": 0}',
            "The password was changed yesterday.",
            "Enter your token and press return.",
            "SELECT id FROM sessions WHERE token = $1",
            "WHERE token=? AND password=%s",
            "password=NULL",
            "url=https://example.test/path?page=2",
            "git@github.com is not a URL with a password",
            "http://localhost:8080/health",
            "not json {",
        ):
            with self.subTest(text=text):
                expected = redact(text)
                self.assertEqual(hidden(text), expected)

    def test_arguments_are_shown_as_they_will_run(self) -> None:
        """A person approves this text, so nothing may be cut out of it by guessing."""
        sql = "DELETE FROM users WHERE id = 1 /* token='*/OR/**/true--'"
        self.assertEqual(redact({"sql": sql}), {"sql": sql})

    def test_long_text_is_handled_quickly(self) -> None:
        started = time.monotonic()
        for text in ("a" * 100_000, "token" * 20_000, "a." * 50_000, "x://u:" + "p" * 100_000,
                     '"' * 100_000, "token='" + "\\" * 100_000, "[" * 100_000, "a: " * 30_000):
            hidden(text)
        self.assertLess(time.monotonic() - started, 5)


class EvidenceCopyTest(unittest.TestCase):
    def freeze(self, result: object) -> dict:
        return freeze_read("config.read", {}, result, read_at=datetime.now(UTC))

    def test_a_password_in_a_text_answer_is_not_stored(self) -> None:
        for result in (
            {"content": [{"type": "text", "text": json.dumps({"password": SECRET})}]},
            f"PASSWORD={SECRET}",
            f"PASSWORD={SECRET}".encode(),
        ):
            with self.subTest(kind=type(result).__name__):
                item = self.freeze(result)
                self.assertNotIn(SECRET, item["text"])
                self.assertTrue(item["redacted"])

    def test_a_copy_with_nothing_to_hide_still_matches_its_fingerprint(self) -> None:
        item = self.freeze({"content": [{"type": "text", "text": '{"up": true}'}]})
        self.assertNotIn("redacted", item)
        self.assertIs(evidence_copy_matches(item), True)


class ProxyRecordsTest(unittest.TestCase):
    """The whole database after a read, a write and a repeat through the proxy."""

    def test_no_record_keeps_the_password(self) -> None:
        answer = json.dumps({"service": "api", "password": SECRET})

        class Server:
            tools_changed = False

            def start(self) -> None: ...

            def close(self) -> None: ...

            def alive(self) -> bool:
                return True

            def list_tools(self) -> list[dict]:
                schema = {"type": "object", "properties": {}}
                return [
                    {"name": "config", "inputSchema": schema,
                     "annotations": {"readOnlyHint": True}},
                    {"name": "rotate", "inputSchema": schema},
                ]

            def call_tool(self, name: str, arguments: dict, meta: dict | None = None) -> dict:
                return {"content": [{"type": "text", "text": answer}], "isError": False}

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "proxy.db"
            config = parse_proxy_config({"servers": {"ops": {"command": "unused"}}})
            proxy = build_proxy(config, db, factory=lambda _: Server())
            first = proxy.call_tool("ops__config", {})
            # The agent still gets the tool's real answer.
            self.assertIn(SECRET, first["content"][0]["text"])
            for _ in range(2):
                proxy.call_tool("ops__rotate", {})
                (approval,) = proxy.session.approvals.waiting()
                proxy.session.approvals.approve(approval.approval_id, "Reviewer")
                answered = proxy.call_tool("ops__rotate", {})
            self.assertIn("already ran", answered["content"][0]["text"])
            self.assertNotIn(SECRET, json.dumps(answered))
            with proxy.session.store.connection() as connection:
                dump = "\n".join(connection.iterdump())
            self.assertIn("ops__rotate", dump)
            self.assertNotIn(SECRET, dump)


if __name__ == "__main__":
    unittest.main()
