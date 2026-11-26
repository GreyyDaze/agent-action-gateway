"""The tool definitions the MCP proxy has accepted, and those waiting for a person.

The proxy pins each tool's definition the first time it sees a server. This
store keeps the fingerprint that decides whether a tool may be shown, and the
definition text so a person can compare before and after.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from agent_action_gateway.guards.redaction import redact
from agent_action_gateway.storage.base import Store


def definition_hash(definition: Mapping[str, Any]) -> str:
    """A fingerprint of everything a server says about one tool."""
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _kept_definition(value: Any) -> Any:
    """A tool's definition as stored for a person to compare.

    Field names are kept: a schema property called `password` describes an
    argument and holds no secret. Recognised secrets inside the text are hidden.
    """
    if isinstance(value, Mapping):
        return {str(k): _kept_definition(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_kept_definition(item) for item in value]
    return redact(value)


def _definition_json(definition: Mapping[str, Any] | None) -> str | None:
    if definition is None:
        return None
    return json.dumps(_kept_definition(definition), sort_keys=True, default=str)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class PinStore(Store):
    """The definition each tool had when a person (or first use) accepted it."""

    store_name = "mcp_tool_pins"

    def _migrations(self) -> Any:
        yield 1, [
            """
            CREATE TABLE IF NOT EXISTS mcp_tool_pins (
                tool TEXT PRIMARY KEY,
                server TEXT NOT NULL,
                definition_hash TEXT,
                pending_hash TEXT,
                updated_at TEXT NOT NULL,
                accepted_by TEXT
            );
            """
        ]
        # v2: the definitions themselves, so a person can see what changed.
        # NULL for rows written before.
        columns = self._columns("mcp_tool_pins")
        yield 2, [
            f"ALTER TABLE mcp_tool_pins ADD COLUMN {name} TEXT"
            for name in ("definition_json", "pending_json")
            if name not in columns
        ]

    def pinned(self, tool: str) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT definition_hash FROM mcp_tool_pins WHERE tool = ?", (tool,)
            ).fetchone()
        return None if row is None else row["definition_hash"]

    def server_has_pins(self, server: str) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT 1 AS one FROM mcp_tool_pins "
                "WHERE server = ? AND definition_hash IS NOT NULL LIMIT 1",
                (server,),
            ).fetchone()
        return row is not None

    def pin(
        self, tool: str, server: str, digest: str, by: str,
        definition: Mapping[str, Any] | None = None,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO mcp_tool_pins (tool, server, definition_hash, pending_hash, "
                "updated_at, accepted_by, definition_json) VALUES (?, ?, ?, NULL, ?, ?, ?) "
                "ON CONFLICT(tool) DO UPDATE SET definition_hash = excluded.definition_hash, "
                "pending_hash = NULL, updated_at = excluded.updated_at, "
                "accepted_by = excluded.accepted_by, "
                "definition_json = excluded.definition_json, pending_json = NULL",
                (tool, server, digest, _now(), by, _definition_json(definition)),
            )

    def remember(self, tool: str, digest: str, definition: Mapping[str, Any]) -> None:
        """Keep the accepted definition for a pin that was made without it."""
        with self.connection() as connection:
            connection.execute(
                "UPDATE mcp_tool_pins SET definition_json = ? "
                "WHERE tool = ? AND definition_hash = ? AND definition_json IS NULL",
                (_definition_json(definition), tool, digest),
            )

    def hold(
        self, tool: str, server: str, digest: str,
        definition: Mapping[str, Any] | None = None,
    ) -> None:
        """Record that this tool's current definition is waiting for a person."""
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO mcp_tool_pins (tool, server, definition_hash, pending_hash, "
                "updated_at, pending_json) VALUES (?, ?, NULL, ?, ?, ?) "
                "ON CONFLICT(tool) DO UPDATE SET pending_hash = excluded.pending_hash, "
                "updated_at = excluded.updated_at, pending_json = excluded.pending_json",
                (tool, server, digest, _now(), _definition_json(definition)),
            )

    def change(self, tool: str) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        """(waiting fingerprint, accepted definition, waiting definition) of one tool.

        A definition is None when there is none or it was never stored.
        """
        with self.connection() as connection:
            row = connection.execute(
                "SELECT pending_hash, definition_json, pending_json FROM mcp_tool_pins "
                "WHERE tool = ?",
                (tool,),
            ).fetchone()
        if row is None:
            return "", None, None
        before, after = (
            json.loads(row[name]) if row[name] else None
            for name in ("definition_json", "pending_json")
        )
        return row["pending_hash"] or "", before, after

    def waiting(self) -> list[tuple[str, str]]:
        """(tool, why) for each tool waiting for a person."""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT tool, definition_hash FROM mcp_tool_pins "
                "WHERE pending_hash IS NOT NULL ORDER BY tool"
            ).fetchall()
        return [
            (row["tool"], "new tool" if row["definition_hash"] is None else "definition changed")
            for row in rows
        ]

    def accept(self, who: str, tool: str | None = None, expect: str | None = None) -> list[str]:
        """Accept what is waiting (one tool, or all). Returns the tools accepted.

        With `expect`, a tool is accepted only if the waiting definition still has
        that fingerprint: what a person saw is what they accept.
        """
        names = [t for t, _ in self.waiting() if tool is None or t == tool]
        accepted = []
        with self.connection() as connection:
            for name in names:
                cursor = connection.execute(
                    "UPDATE mcp_tool_pins SET definition_hash = pending_hash, "
                    "definition_json = pending_json, pending_hash = NULL, "
                    "pending_json = NULL, updated_at = ?, accepted_by = ? "
                    "WHERE tool = ? AND pending_hash = COALESCE(?, pending_hash)",
                    (_now(), who, name, expect),
                )
                if cursor.rowcount:
                    accepted.append(name)
        return accepted
