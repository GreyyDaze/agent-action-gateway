"""The HTTP server, and the one place a person's decision is written.

Approving, settling a held action and accepting a tool are the human trust
boundary of the product, so every check on a request is in this file.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

from agent_action_gateway.observability.dashboard.components import CSRF, message_page
from agent_action_gateway.observability.dashboard.history import (
    HISTORY_SHOWN,
    approval_page,
    history_page,
)
from agent_action_gateway.observability.dashboard.layout import layout_page
from agent_action_gateway.observability.dashboard.needs_you import needs_you_page
from agent_action_gateway.observability.dashboard.resources import (
    BOOTSTRAP_PATH,
    REFRESH_HASH,
    bootstrap_css,
)
from agent_action_gateway.observability.dashboard.runs import run_page
from agent_action_gateway.observability.view import build_run_view
from agent_action_gateway.policy.locks import Approval, ApprovalError, ApprovalStore
from agent_action_gateway.storage.tool_pins import PinStore
from agent_action_gateway.storage.traces import TraceStore

#: The session cookie set after the token is presented once. HttpOnly, so a page
#: cannot read it; SameSite=Strict, so another site's form cannot send it.
_COOKIE = "agw_session"


_CHALLENGE_PAGE = message_page(
    "Dashboard locked",
    "Dashboard locked",
    "<p class='mt-3'>This dashboard holds run evidence and the approval queue, so every "
    "page needs the token printed when the server started.</p>"
    "<p class='mb-0'>Open <code>/?token=&lt;token&gt;</code> once, or send "
    "<code>Authorization: Bearer &lt;token&gt;</code>.</p>",
)


#: The POST endpoints. Every one is a person's decision, so every one needs the
#: token, a trusted origin and the CSRF token.
_ACTIONS = frozenset({"/approvals/approve", "/approvals/deny", "/receipts/settle", "/tools/accept"})


class Handler(BaseHTTPRequestHandler):
    """Evidence viewer with an explicit write boundary for a person's decisions.

    Approving, settling a held action and accepting a tool are the human trust
    boundary of the whole product, so a POST must not be forgeable by another
    web page. Every form carries a per-process CSRF token, POSTs must come from
    a trusted origin, and the session cookie is SameSite=Strict.
    """

    store: TraceStore
    approvals: ApprovalStore
    csrf_token: str
    #: Bearer token required on every route. Printed at startup so the
    #: operator, and only the operator, can read the evidence.
    access_token: str
    allowed_origins: frozenset[str]

    def _security_headers(self, cache: str = "no-store") -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # same-origin, not no-referrer: with no-referrer a browser sends
        # `Origin: null` on our own form posts, and the origin check then
        # refuses every real approval. Other sites still receive nothing.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", cache)
        # Styles: this server's own file and the page's theme. Images: only the
        # small drawings inside that stylesheet.
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'sha256-{REFRESH_HASH}';"
            " style-src 'self' 'unsafe-inline'; img-src data:; form-action 'self';"
            " base-uri 'none'; frame-ancestors 'none'",
        )

    def _send(self, payload: bytes, content_type: str, status: int = 200,
              cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self._security_headers(cache)
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, body: str, status: int = 200) -> None:
        self._send(body.encode("utf-8"), "text/html; charset=utf-8", status)

    def _refuse(self, status: int, problem: str, fix: str) -> None:
        """A refused decision: what went wrong, what to do, and the way back."""
        self._send_html(
            message_page(
                "Not saved",
                "Not saved",
                f"<p class='mt-3'>{escape(problem)}</p><p><b>{escape(fix)}</b></p>"
                "<p class='mb-0'><a href='/'>Back to Needs you</a></p>",
            ),
            status,
        )

    def _send_auth_challenge(self) -> None:
        """401 with instructions, rather than a bare refusal.

        The token is printed to the operator's terminal at startup, so the
        remedy is always available without guessing.
        """
        body = _CHALLENGE_PAGE.encode("utf-8")
        self.send_response(401)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("WWW-Authenticate", 'Bearer realm="agent-action-gateway"')
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: object, status: int = 200) -> None:
        encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        self._send(encoded, "application/json", status)

    def _redirect(self, location: str, *, set_session: bool = False) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        if set_session:
            self.send_header(
                "Set-Cookie",
                f"{_COOKIE}={self.access_token}; HttpOnly; SameSite=Strict; Path=/",
            )
        self._security_headers()
        self.end_headers()

    def _cookie_token(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == _COOKIE and value:
                return value
        return None

    def _authorized(self, query: dict[str, list[str]] | None = None) -> bool:
        """Every route needs the per-process token.

        Accepted as a bearer header, the session cookie, or `?token=` (which
        the GET handler swaps for the cookie straight away). CSRF stops another
        site driving the browser. This stops any local process or user on the
        machine, which CSRF does not.
        """
        header = self.headers.get("Authorization", "")
        presented = header[7:] if header.startswith("Bearer ") else None
        if presented is None:
            presented = self.headers.get("X-Safety-Token") or None
        if presented is None:
            presented = self._cookie_token()
        if presented is None and query:
            candidates = query.get("token") or [""]
            presented = candidates[0]
        if presented is None:
            return False
        return secrets.compare_digest(presented, self.access_token)

    def _origin_is_trusted(self) -> bool:
        """Reject writes that were initiated by another site.

        A cross-site form POST carries the attacker's Origin. Requests with no
        Origin header at all are same-origin navigations from our own forms.
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin in self.allowed_origins

    def _pins(self) -> PinStore | None:
        """The proxy's pin store, when this database is a proxy's. None otherwise."""
        if not self.store._table_exists("mcp_tool_pins"):
            return None
        return PinStore(self.store.path)

    def _waiting_tools(self) -> list[tuple[str, str, str, dict | None, dict | None]] | None:
        pins = self._pins()
        if pins is None:
            return None
        return [(tool, why, *pins.change(tool)) for tool, why in pins.waiting()]

    def _approval(self, approval_id: str) -> Approval | None:
        try:
            return self.approvals.get(approval_id)
        except ApprovalError:
            return None

    def _used_approvals(self, receipts: list[dict]) -> dict[str, Approval]:
        """The approvals these receipts were run under, by id."""
        found: dict[str, Approval] = {}
        for receipt in receipts:
            approval_id = str(receipt.get("approval_id") or "")
            if not approval_id or approval_id in found:
                continue
            item = self._approval(approval_id)
            # Only an approval that was really spent on this action is named.
            if (item is not None and item.decision == "approved" and item.consumed_at
                    and item.action == receipt.get("action")):
                found[approval_id] = item
        return found

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == BOOTSTRAP_PATH:
            self._send(bootstrap_css(), "text/css; charset=utf-8",
                       cache="public, max-age=31536000, immutable")
            return
        if parsed.path not in {"/", "/api/state"}:
            self.send_error(404)
            return

        if not self._authorized(query):
            self._send_auth_challenge()
            return

        if "token" in query and parsed.path == "/":
            # Swap the token in the address bar for an HttpOnly cookie, so it
            # leaves the URL (history, screenshots) and the forms work.
            rest = {k: v[0] for k, v in query.items() if k != "token" and v}
            self._redirect("/" + (f"?{urlencode(rest)}" if rest else ""), set_session=True)
            return

        snapshot = self.store.dashboard_snapshot()
        if parsed.path == "/api/state":
            self._send_json(snapshot)
            return
        self._send_html(self._page(snapshot, {k: v[0] for k, v in query.items() if v}))

    def _page(self, snapshot: dict, query: Mapping[str, str]) -> str:
        CSRF.set(self.csrf_token)
        view = build_run_view(snapshot, query.get("run"))
        pending = self.approvals.waiting()
        tools = self._waiting_tools()
        held = view.get("held") or []
        needs_you = len(pending) + len(held) + len(tools or [])
        all_history = query.get("history") == "all"

        if "approval" in query:
            page, crumb = "history", "Approval"
            body = approval_page(self._approval(query["approval"]), snapshot.get("receipts", []))
        elif "run" in query or query.get("view") == "runs":
            page, crumb = "runs", "Runs"
            body = run_page(view, self._used_approvals(view["receipts"]))
        elif query.get("view") == "history" or "history" in query:
            page, crumb = "history", "Approval history"
            # One more than is shown, to know whether there is more.
            decided = self.approvals.decided(None if all_history else HISTORY_SHOWN + 1)
            body = history_page(decided, all_history)
        else:
            page, crumb = "needs", "Needs you"
            body = needs_you_page(
                view, pending, tools, self._used_approvals(held),
                self.approvals.decided(HISTORY_SHOWN) if held else [],
            )
        return layout_page(page=page, crumb=crumb, body=body, view=view, needs_you=needs_you,
                           done=query.get("done", ""))

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path not in _ACTIONS:
            self.send_error(404)
            return
        if not self._authorized(parse_qs(self.path.partition("?")[2])):
            self._send_auth_challenge()
            return
        if not self._origin_is_trusted():
            self._refuse(
                403, "This request came from another address, so it was rejected.",
                "Open the dashboard at its own address. If you open it at a different one, "
                "start it with --allow-origin and that address.",
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400, "invalid Content-Length")
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
        if not secrets.compare_digest(
            form.get("csrf_token", [""])[0] or "", self.csrf_token
        ):
            self._refuse(403, "This page is old: the dashboard has restarted since it loaded.",
                         "Reload the page, then press the button again.")
            return

        def field(name: str) -> str:
            return (form.get(name, [""])[0] or "").strip()

        name = field("approver")
        if not name:
            self._refuse(400, "A name is required.",
                         "Go back, enter your name, then press the button again.")
            return
        try:
            if path in {"/approvals/approve", "/approvals/deny"}:
                approval_id = field("approval_id")
                if not approval_id:
                    self._refuse(400, "The request did not say which approval.",
                                 "Reload the page and use the buttons on the card.")
                    return
                if path.endswith("/approve"):
                    self.approvals.approve(approval_id, name)
                    done = "approved"
                else:
                    self.approvals.deny(approval_id, name)
                    done = "denied"
            elif path == "/receipts/settle":
                outcome = field("outcome")
                if outcome not in {"done", "failed"}:
                    self._refuse(400, "The request did not say what happened.",
                                 "Reload the page and press It happened or It did not happen.")
                    return
                self.store.settle_receipt(
                    field("intent_key"), landed=outcome == "done", by=name,
                    ref=field("ref") or None,
                )
                done = f"settled-{outcome}"
            else:
                pins = self._pins()
                tool = field("tool")
                if pins is None or not tool or not pins.accept(
                    name, tool, expect=field("digest") or None
                ):
                    self._refuse(
                        400, "That tool is not waiting, or it changed again after the page "
                        "was loaded.", "Reload the page and read the newest change.",
                    )
                    return
                done = "accepted"
        except (ApprovalError, ValueError) as exc:
            # Surface the policy message, never an internal traceback.
            self._refuse(400, str(exc),
                         "Reload the page to see what is still waiting. If an approval "
                         "expired, let the agent ask again.")
            return
        self._redirect(f"/?done={done}")


def build_server(
    path: str,
    host: str,
    port: int,
    token: str | None = None,
    allow_origins: tuple[str, ...] = (),
) -> tuple[ThreadingHTTPServer, type[Handler]]:
    """Create a dashboard server with per-instance state.

    State lives on a generated subclass rather than being mutated onto the
    shared Handler, so two servers can coexist in one process and tests do not
    leak state into each other.

    The trusted origins are derived from the address the OS actually bound, not
    the requested one, so `--port 0` and host aliases resolve correctly.
    `allow_origins` adds the address a person really opens, when it differs
    from the bound one: a container bound to 0.0.0.0 and opened as
    http://127.0.0.1:8765 from the host.
    """
    store = TraceStore(path)
    csrf_token = secrets.token_urlsafe(32)
    access_token = token or secrets.token_urlsafe(32)

    class BoundHandler(Handler):
        pass

    bound = BoundHandler
    bound.store = store
    bound.approvals = ApprovalStore(store)
    bound.csrf_token = csrf_token
    bound.access_token = access_token

    server = ThreadingHTTPServer((host, port), bound)
    # server_address is (host, port); decode because the socket family may
    # report the address as bytes.
    raw_host, raw_port = server.server_address[0], server.server_address[1]
    bound_host = raw_host.decode() if isinstance(raw_host, bytes) else str(raw_host)
    bound_port = int(raw_port)
    bound.allowed_origins = frozenset(
        {f"http://{bound_host}:{bound_port}", f"https://{bound_host}:{bound_port}"}
        | {origin.rstrip("/") for origin in allow_origins}
    )
    return server, bound


def serve(
    path: str,
    host: str,
    port: int,
    token: str | None = None,
    allow_origins: tuple[str, ...] = (),
) -> None:
    """Start the dashboard, printing the access token to the operator.

    Binding beyond loopback is refused unless a token was supplied explicitly:
    an exposed dashboard without authentication would leak every trace and let
    anyone approve destructive actions.
    """
    resolved = token or os.environ.get("AGENT_GATEWAY_DASHBOARD_TOKEN")
    if host not in {"127.0.0.1", "localhost", "::1"} and not resolved:
        raise SystemExit(
            f"refusing to bind {host}: a dashboard reachable off-host needs an "
            "explicit AGENT_GATEWAY_DASHBOARD_TOKEN"
        )
    server, handler = build_server(path, host, port, resolved, allow_origins)
    print(f"Agent Action Gateway dashboard on http://{host}:{server.server_address[1]}/")
    print(f"access token: {handler.access_token}")
    print("Open /?token=... once (it becomes a cookie), or send "
          "'Authorization: Bearer ...'. Keep it private.")
    server.serve_forever()
