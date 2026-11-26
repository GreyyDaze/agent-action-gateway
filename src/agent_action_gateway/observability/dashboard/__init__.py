"""A local dashboard for recorded evidence, and where a person acts.

Server-rendered, one job per page: **Needs you** (approve or deny an action,
settle a held action, accept a changed tool), **Runs** (what one run did),
**Approval history** and one page per approval (who said yes to what).

Every interaction is native HTML: `<details>` to open something, forms with
required fields for a decision. The only script is the short auto-refresh, which
the Content-Security-Policy allows by its hash.

| File | Holds |
|---|---|
| `server.py` | requests, sign-in, the checks on every decision |
| `layout.py` | the top bar and sidebar |
| `needs_you.py`, `runs.py`, `history.py` | one page each |
| `evidence.py` | what an approval shows the person |
| `components.py` | small pieces the pages share |
| `resources.py`, `static/` | Bootstrap, the theme and the script |
"""

from agent_action_gateway.observability.dashboard.server import build_server, serve

__all__ = ["build_server", "serve"]
