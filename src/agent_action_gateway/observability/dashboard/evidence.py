"""What an approval carries for the person: the reads and the agent's claim."""

from __future__ import annotations

import json
from collections.abc import Mapping
from html import escape
from typing import Any

from agent_action_gateway.observability.dashboard.components import (
    badge,
    call_line,
    icon_svg,
    readable_result,
    visible_text,
    when_text,
)
from agent_action_gateway.policy.locks import Approval, evidence_copy_matches


def _size(n: Any) -> str:
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        return ""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _ago(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        return ""
    if seconds < 60:
        return f"{int(seconds)} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    return f"{seconds / 3600:.1f} h"


def _read_row(item: Mapping[str, Any]) -> tuple[str, set[str]]:
    """One read as a row: the call and its flags; open it for the result."""
    action, _, given = str(item.get("label") or "")[:300].partition(" ")
    try:
        arguments = json.loads(given)
    except ValueError:
        arguments = {"arguments": given}
    digest = str(item.get("sha256") or "")
    matches = evidence_copy_matches(item)
    flags: set[str] = set()
    badges = []
    if matches is False and not item.get("redacted"):
        flags.add("changed")
        badges.append(badge("copy changed since approval", "bad"))
    if item.get("untrusted"):
        flags.add("untrusted")
        badges.append(badge("untrusted content", "bad"))
    if item.get("stale"):
        flags.add("stale")
        badges.append(badge("stale: check it again", "wait"))

    copy = item.get("text")
    if isinstance(copy, str):
        result = f"<pre>{escape(readable_result(copy))}</pre>"
    else:
        why = ("copies over 256 KB in total are left out" if item.get("copy_left_out")
               else "it is too large or not text")
        result = f"<p class='meta'>No copy was kept: {why}.</p>"
    seconds = item.get("age_seconds")
    age = _ago(seconds)
    proof = [
        "frozen copy" if isinstance(copy, str) else "fingerprint only",
        _size(item.get("size")),
        f"<span class='mono' title='sha256 {escape(digest)}'>sha256 {escape(digest[:12])}</span>",
        f"read {age} before the request" if age else "",
        "secrets hidden in the copy" if item.get("redacted") else "",
        "copy matches the fingerprint" if matches else "",
    ]
    when = ""
    if age and isinstance(seconds, (int, float)):
        when = "just before" if seconds < 60 else f"{age} before"
    return (
        "<details class='list-group-item read'>"
        f"<summary>{icon_svg('chevron', 15)}"
        f"<span class='read-name'><code>{escape(action)}</code>"
        f"<span class='read-args'>{call_line(arguments if isinstance(arguments, dict) else {})}"
        "</span></span>"
        f"<span class='flags'>{' '.join(badges)}</span>"
        f"<span class='when'>{escape(when)}</span></summary>"
        f"{result}<div class='tech'>{' · '.join(p for p in proof if p)}</div></details>"
    ), flags


def _reads_html(reads: Any) -> str:
    """The read results the gateway collected for an approval.

    What needs a second look is said once at the top and marked on its row. The
    fingerprint and size are inside each row. Everything is escaped, and nothing
    here is made clickable.
    """
    if not isinstance(reads, list):
        return ""
    rows, flagged = [], []
    for item in reads[:10]:
        if not isinstance(item, dict) or not item.get("label") or not item.get("sha256"):
            continue
        row, flags = _read_row(item)
        rows.append(row)
        flagged.append(flags)
    if not rows:
        return ""
    notes = []
    for flag, one, many in (
        ("changed", "copy changed since the approval", "copies changed since the approval"),
        ("untrusted", "read holds outside content", "reads hold outside content"),
        ("stale", "read is stale", "reads are stale"),
    ):
        count = sum(flag in flags for flags in flagged)
        if count:
            notes.append(f"{count} {one if count == 1 else many}")
    warning = ""
    if notes:
        warning = (
            "<div class='alert alert-warning' role='note'><b>Check these first:</b> "
            f"{', '.join(notes)}.</div>"
        )
    return (
        "<h3>Collected by the gateway: what the agent read</h3>"
        "<p class='hint'>Taken from the tools, not written by the agent. Open a row to see "
        "the result.</p>"
        f"{warning}<div class='list-group reads'>{''.join(rows)}</div>"
    )


def _claim_html(claim: Any) -> str:
    """The agent's own words, marked as a claim and kept apart from the reads."""
    if not isinstance(claim, dict) or not isinstance(claim.get("text"), str) or not claim["text"]:
        return ""
    cut = " · cut to 4,000 characters" if claim.get("cut") else ""
    text = escape(visible_text(claim["text"]))
    if len(claim["text"]) <= 400:
        said = f"<div class='quote'>{text}</div>"
    else:
        said = (
            "<details><summary class='meta'><u>show the agent's last message</u></summary>"
            f"<pre>{text}</pre></details>"
        )
    return (
        "<h3>Agent's claim</h3>"
        f"<p class='hint'>model text, not evidence: check it against the reads above{cut}</p>"
        f"{said}"
    )


def approval_evidence(context: Mapping[str, Any], *, compact: bool = False) -> str:
    """Everything an approval carries for the person, each kind under its own name.

    What the gateway collected (read results) comes first, then the agent's own
    words, which are a claim and are never shown as evidence.
    """
    auto = context.get("auto_evidence")
    left_out = context.get("auto_evidence_left_out")
    claim = context.get("agent_claim")
    if compact:
        parts = []
        if isinstance(auto, list) and auto:
            stale = sum(1 for i in auto if isinstance(i, dict) and i.get("stale"))
            untrusted = sum(1 for i in auto if isinstance(i, dict) and i.get("untrusted"))
            note = f"{len(auto)} read(s) collected"
            if stale:
                note += f", {stale} stale"
            if untrusted:
                note += f", {untrusted} untrusted"
            parts.append(escape(note))
        if isinstance(claim, dict) and claim.get("text"):
            parts.append("agent's claim kept")
        return "<br>".join(parts)
    html = _reads_html(auto)
    if html and isinstance(left_out, int) and left_out > 0:
        html += (
            f"<p class='hint'>{left_out} older read(s) left out "
            "(only the newest 10 are kept).</p>"
        )
    return html + _claim_html(claim)


def approved_with(receipt: dict, decided: list[Approval]) -> str:
    """Who approved a held action, and what they were shown."""
    matches = [
        item
        for item in decided
        if item.decision == "approved"
        and (item.context or {}).get("run_id") == receipt.get("run_id")
        and item.action == receipt.get("action")
        and dict(item.arguments) == (receipt.get("arguments") or {})
    ]
    # Stored arguments have secrets hidden, so calls that differ only in a secret
    # look alike here. Their hashes differ, and then no one is named.
    if not matches or len({item.payload_hash for item in matches}) > 1:
        return ""
    item = matches[0]
    line = f"Approved by {escape(str(item.approver or '—'))} {escape(when_text(item.decided_at))}"
    return f"<p class='meta'>{line}</p>" + approval_evidence(item.context or {})
