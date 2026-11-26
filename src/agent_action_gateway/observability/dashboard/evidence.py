"""What an approval carries for the person: the reads and the agent's claim."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from agent_action_gateway.observability.dashboard.components import badge, when_text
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


def _reads_html(reads: Any) -> str:
    """The read results the gateway collected for an approval.

    Each item shows what was called, its size and SHA-256 fingerprint, how long
    before the request it was read, whether the stored copy still matches the
    fingerprint, and the copy itself (folded). It is marked stale or untrusted
    when it is. Everything is escaped, and nothing here is made clickable.
    """
    if not isinstance(reads, list):
        return ""
    rows = []
    for item in reads[:10]:
        if not isinstance(item, dict):
            continue
        label = escape(str(item.get("label") or "")[:300])
        digest = str(item.get("sha256") or "")
        if not label or not digest:
            continue
        facts = [_size(item.get("size"))]
        facts.append(f"<span class='mono' title='sha256 {escape(digest)}'>sha256 {escape(digest[:12])}</span>")
        age = _ago(item.get("age_seconds"))
        if age:
            facts.append(f"read {age} before the request")
        if item.get("stale"):
            facts.append(badge("stale: check it again", "wait"))
        if item.get("untrusted"):
            facts.append(badge("untrusted content", "bad"))
        matches = evidence_copy_matches(item)
        if item.get("redacted"):
            facts.append("secrets hidden in the copy")
        elif matches is True:
            facts.append(badge("copy matches", "ok"))
        elif matches is False:
            facts.append(badge("copy changed since approval", "bad"))
        elif item.get("copy_left_out"):
            facts.append("fingerprint only (copies over 256 KB in total)")
        elif "text" not in item:
            facts.append("fingerprint only")
        line = f"<span>{label}</span> · frozen · {' · '.join(p for p in facts if p)}"
        if isinstance(item.get("text"), str):
            rows.append(
                f"<details><summary class='meta'>{line} · <u>show copy</u></summary>"
                f"<pre>{escape(item['text'])}</pre></details>"
            )
        else:
            rows.append(f"<div class='meta'>{line}</div>")
    if not rows:
        return ""
    return "<div class='meta'><b>Collected by the gateway: what the agent read</b></div>" + "".join(rows)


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
            f"<div class='meta'>{left_out} older read(s) left out "
            "(only the newest 10 are kept).</div>"
        )
    if isinstance(claim, dict) and isinstance(claim.get("text"), str) and claim["text"]:
        cut = " · cut to 4,000 characters" if claim.get("cut") else ""
        html += (
            "<div class='meta'><b>Agent's claim</b>"
            f"<span>model text, not evidence: check it against the reads above{cut}</span></div>"
            f"<details><summary class='meta'><u>show the agent's last message</u></summary>"
            f"<pre>{escape(claim['text'])}</pre></details>"
        )
    return html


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
