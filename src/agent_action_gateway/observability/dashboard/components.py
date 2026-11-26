"""Small pieces every page uses: the document, icons, badges, times, tables."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from html import escape
from typing import Any
from urllib.parse import urlencode

from agent_action_gateway.observability.dashboard.resources import BOOTSTRAP_PATH, STYLE


def document(title: str, body: str) -> str:
    return (
        "<!doctype html>\n<html lang=\"en\" data-bs-theme=\"light\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta name=\"color-scheme\" content=\"light\">"
        f"<title>{escape(title)}</title>"
        f"<link rel=\"stylesheet\" href=\"{BOOTSTRAP_PATH}\">"
        f"<style>{STYLE}</style></head>{body}</html>"
    )


def message_page(title: str, heading: str, paragraphs: str) -> str:
    """A small page for one message: locked, or a request that was refused."""
    return document(
        title,
        "<body class='plain'><div class='card item'>"
        f"<h1>{escape(heading)}</h1>{paragraphs}</div></body>",
    )


LOGO = (
    "<svg width='20' height='20' viewBox='0 0 15 15' aria-hidden='true'>"
    "<rect width='15' height='15' rx='4' fill='#005DFF'/>"
    "<path d='M4 8l2.3 2.3L11 5' fill='none' stroke='#fff' stroke-width='1.8' "
    "stroke-linecap='round' stroke-linejoin='round'/></svg>"
)


#: Icons from Lucide (lucide.dev, ISC license), inline so the page loads no
#: outside files. They use currentColor, so they stay monochrome.
_ICONS = {
    "shield": "<path d='M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 "
    "1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z'/>"
    "<path d='m9 12 2 2 4-4'/>",
    "alert": "<path d='m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3'/>"
    "<path d='M12 9v4'/><path d='M12 17h.01'/>",
    "wrench": "<path d='M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 "
    "7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z'/>",
    "activity": "<path d='M22 12h-4l-3 9L9 3l-3 9H2'/>",
    "receipt": "<path d='M4 2v20l2-1 2 1 2-1 2 1 2-1 2 1 2-1 2 1V2l-2 1-2-1-2 1-2-1-2 1-2-1-2 1Z'/>"
    "<path d='M16 8h-6'/><path d='M16 12h-6'/><path d='M12 16h-2'/>",
    "gauge": "<path d='m12 14 4-4'/><path d='M3.34 19a10 10 0 1 1 17.32 0'/>",
    "flag": "<path d='M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z'/>"
    "<path d='M4 22v-7'/>",
    "history": "<path d='M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8'/><path d='M3 3v5h5'/>"
    "<path d='M12 7v5l4 2'/>",
    "check": "<path d='M20 6 9 17l-5-5'/>",
    "chevron": "<path d='m9 18 6-6-6-6'/>",
    "server": "<rect width='20' height='8' x='2' y='2' rx='2'/><rect width='20' height='8' x='2' "
    "y='14' rx='2'/><path d='M6 6h.01'/><path d='M6 18h.01'/>",
    "hash": "<path d='M4 9h16'/><path d='M4 15h16'/><path d='M10 3 8 21'/><path d='M16 3l-2 18'/>",
    "clock": "<circle cx='12' cy='12' r='10'/><path d='M12 6v6l4 2'/>",
    "inbox": "<path d='M22 12h-6l-2 3h-4l-2-3H2'/><path d='M5.45 5.11 2 12v6a2 2 0 0 0 2 "
    "2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z'/>",
    "x": "<path d='M18 6 6 18'/><path d='m6 6 12 12'/>",
}


def icon_svg(name: str, size: int = 18) -> str:
    return (
        f"<svg class='icon' width='{size}' height='{size}' viewBox='0 0 24 24' fill='none' "
        "stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' "
        f"aria-hidden='true'>{_ICONS[name]}</svg>"
    )


def json_html(value: object) -> str:
    return escape(json.dumps(value, indent=2, sort_keys=True, default=str))


def args_html(value: dict) -> str:
    """Arguments for a person to read: multi-line text (such as SQL) keeps its
    real line breaks instead of showing as one long line with \\n."""
    if not any(isinstance(v, str) and "\n" in v for v in value.values()):
        return json_html(value)
    parts = []
    for key in sorted(value):
        v = value[key]
        if isinstance(v, str) and "\n" in v:
            parts.append(f"{key}:\n{v}")
        else:
            parts.append(f"{key}: {json.dumps(v, default=str)}")
    return escape("\n\n".join(parts))


#: The icon follows the state, so a badge reads the same without colour.
_BADGE_ICONS = {"ok": "check", "wait": "clock", "bad": "x"}


def badge(text: str, kind: str = "", icon: str | None = None) -> str:
    cls = f"badge b-{kind}" if kind else "badge"
    name = icon or _BADGE_ICONS.get(kind)
    mark = icon_svg(name, 13) if name else ""
    return f"<span class='{cls}'>{mark}{escape(text)}</span>"


def status_kind(status: str) -> str:
    return {"blocked": "bad", "failed": "bad", "completed": "ok"}.get(status, "")


def status_badge(status: str) -> str:
    return badge(status or "unknown", status_kind(status))


#: A receipt's state in a person's words, and the badge it gets.
_OUTCOMES = {
    "done": ("Done", "ok"),
    "resolved": ("Done, confirmed", "ok"),
    "pending": ("Unknown", "wait"),
    "unknown": ("Unknown", "wait"),
    "failed": ("Did not happen", "bad"),
}


def outcome_badge(state: str) -> str:
    label, kind = _OUTCOMES.get(state, (state or "unknown", ""))
    return badge(label, kind)


def visible_text(text: str) -> str:
    """Text with unprintable characters written as codes.

    A tool or a server can send characters a person cannot see and a model
    still reads, so nothing is allowed to hide from the person.
    """
    return "".join(c if c.isprintable() or c in "\n\t" else f"\\u{ord(c):04x}" for c in text)


def readable_result(text: str) -> str:
    """A stored result as a person would read it.

    An MCP answer made only of text shows that text; JSON is indented. Anything
    else is shown as stored, so no part of an answer is left out.
    """
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return visible_text(text)
    if isinstance(value, dict) and set(value) <= {"content", "isError"}:
        parts = value.get("content")
        if isinstance(parts, list) and parts and all(
            isinstance(p, dict) and set(p) == {"type", "text"} and p["type"] == "text"
            for p in parts
        ):
            joined = "\n".join(str(p["text"]) for p in parts)
            if value.get("isError"):
                joined = f"Error: {joined}"
            try:
                value = json.loads(joined)
            except (ValueError, RecursionError):
                return visible_text(joined)
    if isinstance(value, str):
        return visible_text(value)
    return visible_text(json.dumps(value, indent=2, ensure_ascii=False))


def call_line(arguments: Mapping[str, Any], size: int = 90) -> str:
    """The arguments of one call on one line. One argument shows its value only."""
    if not arguments:
        return "<span class='none'>no arguments</span>"
    pairs = [
        (key, value if isinstance(value, str) else json.dumps(value, default=str))
        for key, value in sorted(arguments.items())
    ]
    text = pairs[0][1] if len(pairs) == 1 else " · ".join(f"{k}: {v}" for k, v in pairs)
    return escape(short_text(" ".join(visible_text(text).split()), size))


def call_block(arguments: dict) -> str:
    """The arguments of one call in full, for the person who decides on it."""
    if not arguments:
        return "<p class='meta'>This call takes no arguments.</p>"
    if len(arguments) == 1:
        ((name, value),) = arguments.items()
        if isinstance(value, str):
            # One text, such as SQL: its name, then the text as written.
            return (
                f"<p class='hint'>{escape(name)}</p>"
                f"<pre>{escape(visible_text(value))}</pre>"
            )
    return f"<pre>{args_html(arguments)}</pre>"


def empty_note(message: str) -> str:
    return f"<p class='empty'>{icon_svg('inbox', 16)}{escape(message)}</p>"


def count_pill(number: int) -> str:
    return f"<span class='count'>{number}</span>" if number else ""


def meta_item(icon: str, body: str, title: str = "") -> str:
    """One fact in a card's meta line: an icon, then the value."""
    tip = f" title='{escape(title)}'" if title else ""
    return f"<span class='mi'{tip}>{icon_svg(icon, 15)}{body}</span>"


def run_link(run_id: str) -> str:
    if not run_id:
        return "—"
    return (
        f"<a class='mono' href='/?{escape(urlencode({'run': run_id}))}' title='{escape(run_id)}'>"
        f"run {escape(run_id[:8])}</a>"
    )


def expires_text(value: object) -> str:
    """`expires in 14 min`; the exact time goes in the tooltip."""
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return f"expires {when_text(value)}"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    minutes = int((moment - datetime.now(UTC)).total_seconds() // 60)
    if minutes < 1:
        return "expires in under a minute"
    return f"expires in {minutes} min"


def protection_pill(protected: bool) -> str:
    if protected:
        return (
            "<span class='pill ok' title='Every step went through the checks'>"
            f"{icon_svg('shield', 15)}protected</span>"
        )
    return (
        "<span class='pill wait' title='Steps were recorded, not checked'>"
        f"{icon_svg('alert', 15)}recorded only</span>"
    )


def spend_text(value: Any) -> str:
    """Budget spend. Zero means no step or model call reported a cost, so say that."""
    amount = float(value or 0.0)
    if amount == 0:
        return "<span class='none' title='No step or model call reported a cost (estimated_cost_usd, cost_usd)'>not reported</span>"
    return f"${amount:.4f}"


def short_text(text: str, size: int = 12) -> str:
    return text[:size] + ("…" if len(text) > size else "")


def when_text(value: object) -> str:
    """ISO time as `YYYY-MM-DD HH:MM UTC`, or the text as given."""
    text = str(value or "")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text or "—"
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


#: The CSRF token of the server answering this request. Set by the handler, so
#: the render functions need not pass it along, and two servers in one process
#: each put their own token in their forms.
CSRF: ContextVar[str] = ContextVar("dashboard_csrf", default="")


def csrf_field() -> str:
    return f"<input type='hidden' name='csrf_token' value='{escape(CSRF.get())}'>"


def risk_badge(risk: str) -> str:
    destructive = risk == "destructive"
    return badge(risk or "risk not recorded", "bad" if destructive else "",
                 "alert" if destructive else None)


def approval_link(approval_id: str, label: str = "see the approval") -> str:
    return f"<a href='/?{escape(urlencode({'approval': approval_id}))}'>{escape(label)}</a>"


def table_html(headings: tuple[str, ...], rows: str) -> str:
    head = "".join(
        f"<th>{escape(h)}</th>" if h else "<th><span class='visually-hidden'>Details</span></th>"
        for h in headings
    )
    return (
        "<div class='table-wrap'><table class='table'>"
        f"<thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>"
    )


def _moment(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else moment


def clock_text(value: object) -> str:
    """`12:55:03` for a timeline row; the full date is in its tooltip."""
    moment = _moment(value)
    return "" if moment is None else moment.strftime("%H:%M:%S")


def short_when(value: object) -> str:
    """`26 Nov, 12:55` for the run list."""
    moment = _moment(value)
    if moment is None:
        return "time not recorded"
    return f"{moment.day} {moment.strftime('%b, %H:%M')}"


def group_html(icon: str, title: str, body: str, *, count: int = 0, anchor: str = "") -> str:
    mark = f" id='{anchor}'" if anchor else ""
    return (
        f"<div class='group'{mark}><h2>{icon_svg(icon)}{escape(title)} {count_pill(count)}</h2>"
        f"{body}</div>"
    )
