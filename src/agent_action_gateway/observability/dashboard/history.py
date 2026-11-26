"""Approvals given and denied, and everything about one of them."""

from __future__ import annotations

from html import escape

from agent_action_gateway.guards.redaction import redact
from agent_action_gateway.observability.dashboard.components import (
    approval_link,
    badge,
    call_block,
    call_line,
    empty_note,
    meta_item,
    outcome_badge,
    readable_result,
    risk_badge,
    run_link,
    table_html,
    when_text,
)
from agent_action_gateway.observability.dashboard.evidence import approval_evidence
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


def _render_history(decided: list[Approval]) -> str:
    if not decided:
        return empty_note("No approval has been given or denied yet.")
    rows = []
    for item in decided:
        context = item.context or {}
        kind = "ok" if item.decision == "approved" else "bad"
        facts = " · ".join(
            escape(str(v)) for v in (context.get("risk"), context.get("environment")) if v
        )
        run_id = str(context.get("run_id") or "")
        if run_id:
            facts += f" · {run_link(run_id)}"
        rows.append(
            "<tr>"
            f"<td class='wide'><code>{escape(item.action)}</code>"
            f"<span class='preview mono'>{call_line(redact(dict(item.arguments)))}</span>"
            f"<div class='meta'>{facts}</div></td>"
            f"<td class='text-nowrap'>{badge(item.decision, kind)}"
            f"<span class='preview'>by {escape(str(item.approver or '—'))}</span></td>"
            f"<td class='text-nowrap'>{escape(when_text(item.decided_at))}</td>"
            f"<td class='text-nowrap'>{escape(_used(item))}</td>"
            f"<td class='text-nowrap'>{approval_evidence(context, compact=True) or '—'}</td>"
            f"<td>{approval_link(item.approval_id, 'Open')}</td>"
            "</tr>"
        )
    return table_html(
        ("Call", "Decision", "When", "Used", "Evidence", ""), "".join(rows)
    )


def history_page(decided: list[Approval], all_history: bool) -> str:
    return (
        "<h1>Approval history</h1>"
        "<p class='lede'>Who let what run, across every run. Names are as typed: anyone with "
        "the dashboard token can type any name.</p>"
        + _render_history(decided if all_history else decided[:HISTORY_SHOWN])
        + _history_more(len(decided), all_history)
    )


def _answer(item: Approval) -> str:
    """The decision, first on the page: what, who and when."""
    if item.decision not in {"approved", "denied"}:
        return "<div class='alert alert-warning' role='status'><b>Waiting</b> for a decision.</div>"
    approved = item.decision == "approved"
    used = ""
    if approved:
        used = " · it was used" if item.consumed_at else " · not used yet"
    return (
        f"<div class='alert alert-{'success' if approved else 'danger'}' role='status'>"
        f"<b>{'Approved' if approved else 'Denied'}</b> by "
        f"<b>{escape(str(item.approver or '—'))}</b> · "
        f"{escape(when_text(item.decided_at))}{used}</div>"
    )


def _result(item: Approval, receipts: list[dict]) -> str:
    """What came of the decision."""
    linked = [r for r in receipts if r.get("approval_id") == item.approval_id]
    if linked:
        shown = []
        for receipt in linked:
            answer = str(receipt.get("provider_ref") or "")
            shown.append(f"<p class='meta'>{outcome_badge(str(receipt.get('state') or ''))}</p>")
            if answer:
                shown.append(f"<pre>{escape(readable_result(answer))}</pre>")
        return "".join(shown)
    if item.decision == "denied":
        return "<p class='meta'>Denied, so nothing ran under this approval.</p>"
    if item.decision == "approved" and not item.consumed_at:
        return "<p class='meta'>Not used yet.</p>"
    arguments = redact(dict(item.arguments))
    for receipt in receipts:
        if (receipt.get("action") == item.action
                and receipt.get("state") in {"done", "resolved"}
                and redact(receipt.get("arguments") or {}) == arguments):
            return (
                "<p class='meta'><span>Nothing ran again: this call had already run, in "
                f"{run_link(str(receipt.get('run_id') or ''))}.</span></p>"
            )
    return "<p class='meta'>No result is recorded for this approval.</p>"


def approval_page(item: Approval | None, receipts: list[dict]) -> str:
    """Everything about one approval: the answer, what was asked, what came of it."""
    back = "<p class='meta'><a href='/?view=history'>← Approval history</a></p>"
    if item is None:
        return back + "<h1>Approval</h1>" + empty_note("There is no approval with this id.")
    context = item.context or {}
    return (
        back
        + "<h1 class='mb-3'>Approval</h1>"
        + _answer(item)
        + "<div class='card item'>"
        "<div class='item-head'>"
        f"<span class='item-title mono'>{escape(item.action)}</span>"
        f"<span>{risk_badge(str(context.get('risk') or ''))}</span></div>"
        "<div class='meta'>"
        + meta_item("server", f"<b>{escape(str(context.get('environment') or '—'))}</b>",
                    "environment")
        + meta_item("hash", run_link(str(context.get("run_id") or "")))
        + "</div><h3>What was asked</h3>"
        + call_block(redact(dict(item.arguments)))
        + "<h3>What came of it</h3>"
        + _result(item, receipts)
        + approval_evidence(context)
        + "</div>"
    )
