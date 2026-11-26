"""The page about one run: what stopped it, its timeline and its receipts."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any
from urllib.parse import urlencode

from agent_action_gateway.guards.redaction import redact
from agent_action_gateway.observability.dashboard.components import (
    approval_link,
    badge,
    call_block,
    call_line,
    clock_text,
    empty_note,
    group_html,
    icon_svg,
    json_html,
    outcome_badge,
    readable_result,
    short_text,
    short_when,
    spend_text,
    status_badge,
    status_kind,
    table_html,
    when_text,
)
from agent_action_gateway.policy.locks import Approval


def render_runs(view: dict) -> str:
    if not view["runs"]:
        return empty_note("No runs recorded yet.")
    items = []
    for run in view["runs"]:
        current = " aria-current='page'" if run["run_id"] == view["run_id"] else ""
        kind = status_kind(run["status"])
        steps = f"{run['steps']} step{'' if run['steps'] == 1 else 's'}"
        if run.get("blocked"):
            steps += f" · {run['blocked']} blocked"
        items.append(
            f"<li class='nav-item'><a href='/?{escape(urlencode({'run': run['run_id']}))}'"
            f"{current} title='run {escape(run['run_id'])} · {escape(run['status'])}'>"
            f"<span><span class='run-when'>{escape(short_when(run.get('started_at')))}</span>"
            f"<span class='run-what'><span class='mono'>{escape(run['run_id'][:8])}</span> · "
            f"{escape(steps)}</span></span>"
            f"<span class='dot {kind}' role='img' aria-label='{escape(run['status'])}'></span>"
            "</a></li>"
        )
    return f"<ul class='nav flex-column'>{''.join(items)}</ul>"


#: What each recorded event means, in words. Others show their own name.
_EVENT_TITLES = {
    "enforcement.approval": "Blocked: needs approval",
    "enforcement.environment": "Blocked: wrong environment",
    "enforcement.fuse": "Blocked: limit reached",
    "enforcement.dispatch": "Blocked: already in progress",
    "enforcement.repeat": "Not run again: already done",
    "enforcement.result": "Result check",
    "receipt.settled": "Settled by a person",
    "model.exchange": "Model call",
    "session.start": "Session started",
    "session.end": "Session ended",
    "session.close": "Session closed",
    "gateway.forward": "Gateway: sent on",
    "gateway.denied": "Gateway: refused",
    "gateway.egress_denied": "Gateway: address refused",
    "gateway.credential_unavailable": "Gateway: key not available",
}


def _event_summary(trace: Mapping[str, Any]) -> tuple[str, str]:
    """(what happened, which tool) for one timeline row."""
    event = str(trace.get("event") or "step")
    status = str(trace.get("status") or "")
    if event == "enforcement.decision":
        title = "Allowed" if status == "completed" else "Blocked"
    else:
        title = _EVENT_TITLES.get(event, event)
    given, produced = trace.get("input"), trace.get("output")
    tool = ""
    for source in (produced, given):
        if isinstance(source, Mapping) and isinstance(source.get("action"), str):
            tool = source["action"]
            break
    if not tool and event.startswith("enforcement.") and isinstance(given, str):
        tool = given
    if tool.endswith(":read"):
        tool = tool[: -len(":read")] + " (read)"
    return title, tool


def _render_traces(view: dict) -> str:
    if not view["traces"]:
        return empty_note("No steps recorded for this run.")
    cards = []
    for trace in view["traces"]:
        flags = list(trace.get("flags") or [])
        prompt = trace.get("prompt")
        completion = trace.get("completion")
        title, tool = _event_summary(trace)
        meta = [
            f"event {trace.get('event')}",
            f"#{trace.get('id')}",
            f"step {trace.get('step')}",
            str(trace.get("enforcement") or "unknown"),
        ]
        if trace.get("cost_usd") is not None:
            meta.append(f"${float(trace['cost_usd']):.4f}")
        if trace.get("latency_ms") is not None:
            meta.append(f"{float(trace['latency_ms']):.0f} ms")
        if trace.get("tokens_in") is not None or trace.get("tokens_out") is not None:
            meta.append(f"{trace.get('tokens_in') or 0} in / {trace.get('tokens_out') or 0} out")

        rows = []
        output = trace.get("output")
        if isinstance(output, Mapping) and output.get("reason"):
            rows.append(f"<dt>Why</dt><dd>{escape(str(output['reason']))}</dd>")
        rows.append(f"<dt>Input</dt><dd><pre>{json_html(trace.get('input'))}</pre></dd>")
        rows.append(f"<dt>Output</dt><dd><pre>{json_html(output)}</pre></dd>")
        if prompt is not None or completion is not None:
            state = str(trace.get("exchange_state") or "never_recorded")
            label = {
                "captured": "model exchange recorded",
                "pruned": "model exchange discarded by retention",
                "never_recorded": "no model exchange was recorded for this step",
            }.get(state, state)
            rows.append(f"<dt>Exchange</dt><dd>{escape(label)}</dd>")
            if prompt is not None:
                rows.append(f"<dt>Prompt</dt><dd><pre>{json_html(prompt)}</pre></dd>")
            if completion is not None:
                rows.append(f"<dt>Completion</dt><dd><pre>{json_html(completion)}</pre></dd>")
        for field in ("provider_metadata", "provider_evidence"):
            value = trace.get(field)
            if value:
                rows.append(
                    f"<dt>{escape(field.replace('_', ' ').title())}</dt>"
                    f"<dd><pre>{json_html(value)}</pre></dd>"
                )

        bits = [status_badge(str(trace.get("status") or ""))]
        if flags:
            bits.append(badge(", ".join(flags), "wait"))
        named = f" <code>{escape(tool)}</code>" if tool else ""
        cards.append(
            f"<details class='card step' id='trace-{trace['id']}'>"
            f"<summary>{icon_svg('chevron', 16)}"
            f"<span class='step-title'><b>{escape(title)}</b>{named}</span>"
            f"<span class='when' title='{escape(when_text(trace.get('created_at')))}'>"
            f"{escape(clock_text(trace.get('created_at')))}</span>"
            f"<span>{' '.join(bits)}</span></summary>"
            f"<div class='meta'>{escape(' · '.join(meta))}</div>"
            f"<dl class='kv'>{''.join(rows)}</dl></details>"
        )
    return f"<div class='stack'>{''.join(cards)}</div>"


def _who(receipt: Mapping[str, Any], approvals: Mapping[str, Approval], settled: Mapping) -> str:
    lines = []
    used = approvals.get(str(receipt.get("approval_id") or ""))
    if used is not None:
        lines.append(approval_link(used.approval_id, f"Approved by {used.approver or '—'}"))
    by = settled.get(str(receipt.get("intent_key") or ""))
    if by:
        lines.append(f"Settled by {escape(str(by.get('by') or '—'))}")
    return "<br>".join(lines) or "<span class='none'>no approval linked</span>"


def _outcome(receipt: Mapping[str, Any]) -> str:
    """What happened, then the result in a few words or what to do next."""
    state = str(receipt.get("state") or "")
    answer = str(receipt.get("provider_ref") or "")
    if receipt.get("needs_review"):
        note = "<a href='/'>Settle it in Needs you</a>"
    elif answer:
        note = escape(short_text(" ".join(readable_result(answer).split()), 70))
    else:
        note = ""
    return outcome_badge(state) + (f"<span class='preview'>{note}</span>" if note else "")


def _call(receipt: Mapping[str, Any]) -> str:
    """The call, readable at a glance; everything recorded about it on opening."""
    arguments = redact(receipt.get("arguments") or {})
    answer = str(receipt.get("provider_ref") or "")
    result = f"<h3>Result</h3><pre>{escape(readable_result(answer))}</pre>" if answer else ""
    return (
        f"<code>{escape(str(receipt.get('action') or ''))}</code>"
        f"<span class='preview mono'>{call_line(arguments)}</span>"
        "<details><summary class='meta'><u>Details</u></summary>"
        f"<h3>Arguments</h3>{call_block(arguments)}{result}"
        f"<p class='tech mono'>record {escape(str(receipt.get('step_id') or ''))} · "
        f"effect {escape(str(receipt.get('effect_key') or '—'))}</p></details>"
    )


def _time(receipt: Mapping[str, Any]) -> str:
    created, updated = receipt.get("created_at"), receipt.get("updated_at")
    shown = f"<span title='{escape(when_text(created))}'>{escape(clock_text(created))}</span>"
    if updated and clock_text(updated) != clock_text(created):
        shown += (
            f"<div class='meta' title='{escape(when_text(updated))}'>"
            f"changed {escape(clock_text(updated))}</div>"
        )
    return shown


def _render_receipts(view: dict, approvals: Mapping[str, Approval]) -> str:
    if not view["receipts"]:
        return empty_note(
            "No side-effect receipts for this run. Reads do not create one; "
            "a destructive action always does."
        )
    rows = "".join(
        "<tr>"
        f"<td class='wide'>{_call(receipt)}</td>"
        f"<td>{_outcome(receipt)}</td>"
        f"<td class='text-nowrap'>{_who(receipt, approvals, view.get('settled') or {})}</td>"
        f"<td class='text-nowrap'>{_time(receipt)}</td>"
        "</tr>"
        for receipt in view["receipts"]
    )
    return table_html(("Call", "Outcome", "Decided by", "Time"), rows)


def run_page(view: dict, approvals: Mapping[str, Approval]) -> str:
    if not view["has_run"]:
        return (
            "<h1>Runs</h1>"
            "<p class='lede'>Nothing recorded yet. Run an agent through a session or the MCP "
            "proxy, then open this page again.</p>"
            + group_html("activity", "Timeline", _render_traces(view), anchor="timeline")
            + group_html("receipt", "Side-effect receipts", _render_receipts(view, approvals),
                         anchor="receipts")
        )
    totals = view["totals"]
    budget = view.get("budget") or {}
    protected = view["enforcement"] == "enforced"
    run_id = str(view["run_id"])
    started = next(
        (r.get("started_at") for r in view["runs"] if r["run_id"] == view["run_id"]), ""
    )

    def metric(label: str, value: object) -> str:
        if value is None:
            shown = (
                "<div class='value none' title='Your agent did not report this. "
                "See record_model_exchange, or the proxy&#39;s /usage.'>not reported</div>"
            )
        else:
            shown = f"<div class='value'>{escape(str(value))}</div>"
        return (
            f"<div class='col'><div class='card metric'><div class='label'>{escape(label)}</div>"
            f"{shown}</div></div>"
        )

    reported = totals["model_calls"] > 0
    cost = totals["cost_usd"]
    stopped = ""
    if budget.get("tripped"):
        stopped = (
            "<div class='alert alert-warning' role='alert'><b>This run reached a limit.</b> "
            f"{escape(str(budget.get('reason') or 'The reason was not recorded.'))}</div>"
        )

    parts = [
        f"<h1>Run of {escape(when_text(started))}</h1>",
        f"<p class='lede'><span class='mono'>{escape(run_id)}</span> · "
        f"{'every step went through the checks' if protected else 'steps were recorded, not checked'} "
        f"{badge(view['enforcement'])}</p>",
        stopped,
        "<div class='row row-cols-2 row-cols-md-3 row-cols-xl-6 g-3'>",
        metric("Steps", totals["steps"]),
        metric("Blocked", totals["blocked"]),
        metric("Receipts", totals["receipts"]),
        metric("Model calls", totals["model_calls"] if reported else None),
        metric("Tokens", totals["tokens"]),
        metric("Cost", None if cost is None else f"${cost:.4f}"),
        "</div>",
        group_html("activity", "Timeline", _render_traces(view), anchor="timeline"),
        group_html("receipt", "Side-effect receipts", _render_receipts(view, approvals),
                   anchor="receipts"),
    ]
    if budget:
        tripped = bool(budget.get("tripped"))
        row = (
            "<tr>"
            f"<td>{budget.get('steps_used', 0)}</td>"
            f"<td>{spend_text(budget.get('dollars_used'))}</td>"
            f"<td>{float(budget.get('elapsed_seconds', 0.0)):.3f}s</td>"
            f"<td>{badge('tripped' if tripped else 'ok', 'bad' if tripped else 'ok')}</td>"
            f"<td>{escape(str(budget.get('reason') or '—'))}</td>"
            "</tr>"
        )
        parts.append(group_html(
            "gauge", "Budget", table_html(("Steps", "Spend", "Elapsed", "Limits", "Reason"), row)
        ))
    if view["gates"]:
        rows = "".join(
            f"<tr><td>{badge(str(g['verdict']), 'ok' if g['verdict'] == 'PASS' else 'bad')}</td>"
            f"<td>{float(g['score']):.4f}</td><td>{float(g['threshold']):.4f}</td></tr>"
            for g in view["gates"]
        )
        parts.append(group_html(
            "flag", "Gate history", table_html(("Verdict", "Score", "Threshold"), rows)
        ))
    return "".join(parts)
