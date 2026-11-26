"""Approvals given and denied, and everything about one of them."""

from __future__ import annotations

import json
from collections.abc import Mapping
from html import escape
from typing import Any

from agent_action_gateway.guards.redaction import redact
from agent_action_gateway.observability.dashboard.components import (
    approval_link,
    args_html,
    badge,
    empty_note,
    meta_item,
    risk_badge,
    run_link,
    short_text,
    state_badge,
    table_html,
    when_text,
)
from agent_action_gateway.observability.dashboard.evidence import approval_evidence
from agent_action_gateway.observability.view import state_meaning
from agent_action_gateway.policy.locks import Approval

#: Approvals listed in the history before "Show all".
HISTORY_SHOWN = 50


def _history_more(count: int, all_history: bool) -> str:
    if all_history or count <= HISTORY_SHOWN:
        return ""
    return (
        f"<p class='meta'>Showing the newest {HISTORY_SHOWN}. "
        "<a href='/?view=history&amp;history=all'>Show all</a></p>"
    )


def _used(item: Approval) -> str:
    if item.consumed_at:
        return "used"
    return "not used" if item.decision == "approved" else "—"


def _preview(arguments: Mapping[str, Any]) -> str:
    """The start of a call's arguments on one line, secrets hidden."""
    if not arguments:
        return "<span class='none'>no arguments</span>"
    shown = redact(dict(arguments))
    text = " · ".join(
        f"{key}: {value if isinstance(value, str) else json.dumps(value, default=str)}"
        for key, value in sorted(shown.items())
    )
    return f"<span class='preview mono'>{escape(short_text(' '.join(text.split()), 110))}</span>"


def _render_history(decided: list[Approval]) -> str:
    if not decided:
        return empty_note("No approval has been given or denied yet.")
    rows = []
    for item in decided:
        context = item.context or {}
        kind = "ok" if item.decision == "approved" else "bad"
        environment = context.get("environment")
        facts = " · ".join(
            escape(str(v)) for v in (context.get("risk"), environment) if v
        )
        run_id = str(context.get("run_id") or "")
        rows.append(
            "<tr>"
            f"<td><code>{escape(item.action)}</code><div class='meta'>{facts}</div>"
            f"<div class='meta'>{run_link(run_id) if run_id else ''}</div></td>"
            f"<td>{_preview(item.arguments)}</td>"
            f"<td>{badge(item.decision, kind)}</td>"
            f"<td>{escape(str(item.approver or '—'))}</td>"
            f"<td class='text-nowrap'>{escape(when_text(item.decided_at))}</td>"
            f"<td>{escape(_used(item))}</td>"
            f"<td>{approval_evidence(context, compact=True) or '—'}</td>"
            f"<td>{approval_link(item.approval_id, 'Open')}</td>"
            "</tr>"
        )
    return table_html(
        ("Action", "Call", "Decision", "By (as typed)", "When", "Approval", "Evidence", ""),
        "".join(rows),
    )


def history_page(decided: list[Approval], all_history: bool) -> str:
    return (
        "<h1>Approval history</h1>"
        "<p class='lede'>Who let what run, across every run. Names are as typed: anyone with "
        "the dashboard token can type any name.</p>"
        + _render_history(decided if all_history else decided[:HISTORY_SHOWN])
        + _history_more(len(decided), all_history)
    )


def _why_no_result(item: Approval) -> str:
    if item.decision == "denied":
        return "Denied, so nothing ran under this approval."
    if item.decision == "approved" and not item.consumed_at:
        return "Not used yet."
    return ("No receipt is linked to this approval. An approved repeat of an action "
            "that already ran does not run it again.")


def approval_page(item: Approval | None, receipts: list[dict]) -> str:
    """Everything about one approval: what was asked, who answered, what came of it."""
    back = "<p class='meta'><a href='/?view=history'>← Approval history</a></p>"
    if item is None:
        return back + "<h1>Approval</h1>" + empty_note("There is no approval with this id.")
    context = item.context or {}
    run_id = str(context.get("run_id") or "")
    if item.decision == "approved":
        answer = badge("approved", "ok")
    elif item.decision == "denied":
        answer = badge("denied", "bad")
    else:
        answer = badge(item.decision or "waiting", "wait")
    facts = [
        meta_item("server", f"<b>{escape(str(context.get('environment') or '—'))}</b>",
                  "environment"),
        meta_item("hash", run_link(run_id)),
    ]
    if item.decided_at:
        facts.append(meta_item(
            "clock",
            f"{escape(item.decision)} by <b>{escape(str(item.approver or '—'))}</b> "
            f"{escape(when_text(item.decided_at))}",
        ))
        if item.decision == "approved":
            facts.append(meta_item("receipt", escape(_used(item))))
    linked = [r for r in receipts if r.get("approval_id") == item.approval_id]
    if linked:
        result = "".join(
            f"<p class='meta'>{state_badge(str(r.get('state') or ''))} "
            f"{escape(state_meaning(str(r.get('state') or '')))}</p>"
            + (f"<pre>{escape(str(r['provider_ref']))}</pre>" if r.get("provider_ref") else "")
            for r in linked
        )
    else:
        result = f"<p class='meta'>{_why_no_result(item)}</p>"
    return (
        back
        + "<h1>Approval</h1><div class='card item mt-3'>"
        "<div class='item-head'>"
        f"<span class='item-title mono'>{escape(item.action)}</span>"
        f"<span>{risk_badge(str(context.get('risk') or ''))} {answer}</span></div>"
        f"<div class='meta'>{''.join(facts)}</div>"
        "<h3>What was asked</h3>"
        f"<pre>{args_html(redact(dict(item.arguments)))}</pre>"
        + approval_evidence(context)
        + "<h3>What came of it</h3>"
        + result
        + "</div>"
    )
