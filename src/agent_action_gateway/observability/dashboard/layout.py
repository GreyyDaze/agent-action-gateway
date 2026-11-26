"""The frame around every page: the top bar, the sidebar and the notice."""

from __future__ import annotations

from html import escape

from agent_action_gateway.observability.dashboard.components import (
    LOGO,
    count_pill,
    document,
    protection_pill,
)
from agent_action_gateway.observability.dashboard.resources import REFRESH_JS
from agent_action_gateway.observability.dashboard.runs import render_runs

#: What the page says after a decision. Only these fixed texts can be shown.
_DONE = {
    "approved": "Approved. The agent may run this call once.",
    "denied": "Denied. The call will not run.",
    "settled-done": "Saved: it happened. It will not run again.",
    "settled-failed": "Saved: it did not happen. The agent may try it again.",
    "accepted": "Accepted. The proxy will show this tool to the agent.",
}


def layout_page(
    *,
    page: str,
    crumb: str,
    body: str,
    view: dict,
    needs_you: int,
    done: str = "",
) -> str:
    def link(href: str, name: str, key: str, extra: str = "") -> str:
        current = " aria-current='page'" if page == key else ""
        return f"<li class='nav-item'><a href='{href}'{current}>{name}{extra}</a></li>"

    sections = [link("/", "Needs you", "needs", count_pill(needs_you)),
                link("/?view=runs", "Runs", "runs")]
    runs = ""
    if page == "runs":
        sections.append(
            "<li class='nav-item sub'><a href='#timeline'>Timeline</a></li>"
            "<li class='nav-item sub'><a href='#receipts'>Receipts</a></li>"
        )
        runs = f"<div class='super'>Newest first</div>{render_runs(view)}"
    sections.append(link("/?view=history", "Approval history", "history"))
    pill = ""
    if page == "runs" and view["has_run"]:
        pill = protection_pill(view["enforcement"] == "enforced")
    flash = ""
    if done in _DONE:
        flash = f"<div class='alert alert-success' role='status'>{_DONE[done]}</div>"
    return document(
        "Agent Action Gateway",
        f"""<body>
<header class="topbar">
  <div class="brand">{LOGO}<span>Agent Action Gateway</span>
    <span class="slash">/</span><span class="crumb">{escape(crumb)}</span></div>
  <div class="top-right">
    <a href="/" class="pill">Needs you {count_pill(needs_you)}</a>
    {pill}
  </div>
</header>
<div class="shell">
  <nav class="sidebar" aria-label="Pages and runs">
    <ul class="nav flex-column">{''.join(sections)}</ul>
    {runs}
  </nav>
  <main><div class="canvas">{flash}{body}</div></main>
</div><script>{REFRESH_JS}</script></body>""",
    )
