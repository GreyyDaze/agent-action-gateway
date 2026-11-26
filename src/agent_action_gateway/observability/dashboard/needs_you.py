"""The page where a person acts: approvals, held actions, changed tools."""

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
    csrf_field,
    empty_note,
    expires_text,
    group_html,
    icon_svg,
    meta_item,
    risk_badge,
    run_link,
    state_badge,
    when_text,
)
from agent_action_gateway.observability.dashboard.evidence import approval_evidence, approved_with
from agent_action_gateway.policy.locks import Approval


def _decision_form(
    action: str,
    fields: Mapping[str, str],
    field_id: str,
    *,
    confirm: str,
    outcome: str,
    buttons: str,
    extra: str = "",
    kind: str = "act",
) -> str:
    """One decision, read from top to bottom: who, a check, what happens, the buttons."""
    hidden = "".join(
        f"<input type='hidden' name='{name}' value='{escape(value)}'>"
        for name, value in fields.items()
    )
    return (
        f"<form class='{kind}' method='post' action='{action}'>{csrf_field()}{hidden}"
        "<div class='row g-3'><div class='col-sm-6 col-lg-4'>"
        f"<label class='form-label' for='{escape(field_id)}'>Your name</label>"
        f"<input class='form-control' type='text' id='{escape(field_id)}' name='approver' "
        "required autocomplete='name'></div>"
        f"{extra}</div>"
        "<div class='form-check'>"
        f"<input class='form-check-input' type='checkbox' id='{escape(field_id)}-ok' required>"
        f"<label class='form-check-label' for='{escape(field_id)}-ok'>{escape(confirm)}</label></div>"
        f"<p class='outcome'>{escape(outcome)}</p>"
        f"<div class='buttons'>{buttons}</div></form>"
    )


def _render_approvals(pending: list[Approval]) -> str:
    if not pending:
        return empty_note("No approvals are waiting on a human.")
    cards = []
    for item in pending:
        context = item.context or {}
        risk = str(context.get("risk") or "")
        run_id = str(context.get("run_id") or "")
        form = _decision_form(
            "/approvals/approve",
            {"approval_id": item.approval_id},
            "ap-" + item.approval_id,
            confirm="I checked what this call will do",
            outcome="Approve once: the agent may run exactly this call, one time. "
            "Deny: it does not run.",
            buttons=f"<button class='btn btn-primary' type='submit'>{icon_svg('check', 16)}"
            "Approve once</button>"
            "<button class='btn btn-outline-secondary' type='submit' formnovalidate "
            f"formaction='/approvals/deny'>{icon_svg('x', 16)}Deny</button>",
        )
        cards.append(
            "<div class='card item'>"
            "<div class='item-head'>"
            f"<span class='item-title mono'>{escape(item.action)}</span>"
            f"<span>{risk_badge(risk)}</span>"
            "</div>"
            "<div class='meta'>"
            + meta_item("server", f"<b>{escape(str(context.get('environment') or '—'))}</b>",
                        "environment")
            + meta_item("hash", run_link(run_id))
            + meta_item("clock", escape(expires_text(item.expires_at)), when_text(item.expires_at))
            + "</div>"
            "<h3>What will run</h3>"
            f"<pre>{args_html(redact(dict(item.arguments)))}</pre>"
            + approval_evidence(context)
            + form
            + "</div>"
        )
    return f"<div class='stack'>{''.join(cards)}</div>"


def _approved_line(approval: Approval) -> str:
    return (
        f"<p class='meta'>Approved by {escape(str(approval.approver or '—'))} "
        f"{escape(when_text(approval.decided_at))} · {approval_link(approval.approval_id)}</p>"
    )


def _render_held(
    view: dict,
    approvals: Mapping[str, Approval],
    decided: list[Approval] | None = None,
) -> str:
    held = view.get("held") or []
    if not held:
        return empty_note("No held actions: every claimed action has a known outcome.")
    cards = []
    for receipt in held:
        key = str(receipt.get("intent_key") or "")
        run_id = str(receipt.get("run_id") or "")
        used = approvals.get(str(receipt.get("approval_id") or ""))
        if used is not None:
            who = _approved_line(used) + approval_evidence(used.context or {})
        else:
            who = approved_with(receipt, decided or [])
        reference = (
            "<div class='col-sm-6 col-lg-5'>"
            f"<label class='form-label' for='ref-{escape(key)}'>Reference (optional)</label>"
            f"<input class='form-control' type='text' id='ref-{escape(key)}' name='ref' "
            f"aria-describedby='help-{escape(key)}'>"
            f"<div class='outcome' id='help-{escape(key)}'>For example a ticket or record id.</div>"
            "</div>"
        )
        form = _decision_form(
            "/receipts/settle",
            {"intent_key": key},
            "st-" + key,
            confirm="I checked the real system",
            outcome="It happened: it will not run again. It did not happen: the agent may "
            "try it again.",
            extra=reference,
            kind="act settle",
            buttons="<button class='btn btn-outline-secondary' type='submit' name='outcome' "
            f"value='done'>{icon_svg('check', 16)}It happened</button>"
            "<button class='btn btn-outline-secondary' type='submit' name='outcome' "
            f"value='failed'>{icon_svg('x', 16)}It did not happen</button>",
        )
        cards.append(
            "<div class='card item'>"
            "<div class='item-head'>"
            f"<span class='item-title mono'>{escape(str(receipt.get('action') or ''))}</span>"
            f"{state_badge(str(receipt.get('state') or ''))}"
            "</div>"
            "<div class='meta'>"
            + meta_item("alert", escape(str(receipt.get('state_meaning') or '')))
            + meta_item("hash", run_link(run_id))
            + meta_item("clock", "since " + escape(when_text(receipt.get('created_at'))))
            + "</div>"
            "<h3>What was sent</h3>"
            f"<pre>{args_html(redact(receipt.get('arguments') or {}))}</pre>"
            + who
            + form
            + "</div>"
        )
    return f"<div class='stack'>{''.join(cards)}</div>"


def _visible(value: Any) -> str:
    """A part of a tool definition as text, with hidden characters made visible.

    A server can put characters in a description that a person cannot see and a
    model still reads, so anything unprintable shows as its code.
    """
    text = value if isinstance(value, str) else json.dumps(value, indent=2, sort_keys=True,
                                                           ensure_ascii=False, default=str)
    return "".join(
        c if c.isprintable() or c in "\n\t" else f"\\u{ord(c):04x}" for c in text
    )


def _definition_change(why: str, before: dict | None, after: dict | None) -> str:
    """What differs between the accepted definition and the one now waiting."""
    if after is None:
        return (
            "<div class='alert alert-warning' role='note'>The new definition is not saved. "
            "Restart the MCP proxy, then reload this page to read it.</div>"
        )
    new_tool = why == "new tool"
    note = ""
    if not new_tool and before is None:
        note = (
            "<div class='alert alert-warning' role='note'>The accepted definition was not "
            "saved, so only the new one can be shown.</div>"
        )
    names = sorted(set(before or {}) | set(after))
    if before is not None:
        names = [n for n in names if before.get(n) != after.get(n)]
    if new_tool:
        heading = "The new tool"
    elif before is None:
        heading = "The new definition"
    else:
        heading = "What changes"
    parts = [note, f"<h3>{heading}</h3>"]
    if not names:
        parts.append("<p class='meta'>No difference from the accepted definition.</p>")
    for name in names:
        if name == "name":
            continue
        columns = []
        if before is not None:
            old = _visible(before[name]) if name in before else "(not there)"
            columns.append(
                "<div class='col-md-6'><div class='meta'>Accepted before</div>"
                f"<pre>{escape(old)}</pre></div>"
            )
        new = _visible(after[name]) if name in after else "(removed)"
        columns.append(
            f"<div class='col-md-{6 if before is not None else 12}'>"
            f"<div class='meta'>{'New now' if before is not None else 'Definition'}</div>"
            f"<pre>{escape(new)}</pre></div>"
        )
        parts.append(
            f"<div class='mt-2'><b class='mono small'>{escape(_visible(name))}</b>"
            f"<div class='row g-3'>{''.join(columns)}</div></div>"
        )
    return "".join(parts)


def _render_tools(waiting: list[tuple[str, str, str, dict | None, dict | None]] | None) -> str:
    if waiting is None:
        return empty_note("No MCP proxy data in this database.")
    if not waiting:
        return empty_note("No tools are waiting: every tool the proxy shows was accepted.")
    cards = []
    for tool, why, digest, before, after in waiting:
        form = _decision_form(
            "/tools/accept",
            {"tool": tool, "digest": digest},
            "tl-" + tool,
            confirm="I read the new definition",
            outcome="Accept: the proxy shows this tool to the agent with the new definition. "
            "Not sure? Leave it, and it stays hidden.",
            buttons=f"<button class='btn btn-primary' type='submit'>{icon_svg('check', 16)}"
            "Accept new definition</button>",
        )
        cards.append(
            "<div class='card item'>"
            "<div class='item-head'>"
            f"<span class='item-title mono'>{escape(tool)}</span>{badge(why, 'wait')}"
            "</div>"
            "<p class='meta'>Hidden from the agent until a person accepts it. A changed "
            "definition can change what the tool does.</p>"
            + _definition_change(why, before, after)
            + form
            + "</div>"
        )
    return f"<div class='stack'>{''.join(cards)}</div>"


def needs_you_page(
    view: dict,
    pending: list[Approval],
    tools: list | None,
    approvals: Mapping[str, Approval],
    decided: list[Approval],
) -> str:
    held = view.get("held") or []
    held_note = ""
    if held:
        held_note = (
            "<div class='alert alert-warning' role='note'>"
            f"{len(held)} action{'' if len(held) == 1 else 's'} "
            f"{'has' if len(held) == 1 else 'have'} an unknown outcome. The same "
            "action is refused until a person settles it, because repeating an "
            "uncertain action is how a duplicate happens.</div>"
        )
    return (
        "<h1>Needs you</h1>"
        "<p class='lede'>Read each card from top to bottom. Nothing here runs until you "
        "act.</p>"
        + group_html("shield", "Approvals waiting", _render_approvals(pending),
                     count=len(pending))
        + group_html("alert", "Held actions", held_note + _render_held(view, approvals, decided),
                     count=len(held))
        + group_html("wrench", "Tools waiting", _render_tools(tools), count=len(tools or []))
    )
