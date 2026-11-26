"""The ``agent-gateway`` command."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_action_gateway.integrations.gateway import GatewayPolicy

import argparse
import json
import os
import sys
from pathlib import Path

from agent_action_gateway.audit.failure_wall import build_failure_wall
from agent_action_gateway.gate_cli import EXIT_FAIL, EXIT_PASS, EXIT_USAGE
from agent_action_gateway.observability.wiring import Status, run_check
from agent_action_gateway.storage.traces import TraceStore


def _duration_seconds(text: str) -> int:
    """`3600`, `90s`, `30m`, `1h` or `7d` as seconds. The docs show `1h`."""
    import re

    match = re.fullmatch(r"(\d+)([smhd]?)", text.strip().lower())
    if match is None:
        raise argparse.ArgumentTypeError(
            f"invalid time {text!r}: use seconds, or a number with s, m, h or d (for example 1h)"
        )
    return int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


def announce(scope: str) -> None:
    """State what a command is about, before its output."""
    print(f"SCOPE: {scope}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-gateway",
        description="Let AI agents change real systems safely: control what they can do, and prove what they did.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser(
        "check",
        help="verify that your agent's tools are actually wrapped (about your code)",
    )
    check.add_argument(
        "--app",
        help="your agent entry point as module:callable, or a path to scan",
    )
    check.add_argument(
        "--db",
        help="a trace database to audit for actions that bypassed the layer",
    )
    check.add_argument("--format", choices=("text", "json"), default="text")

    # add_help=False so `--help` and every other flag reach the gate parser
    # untouched; argparse would otherwise intercept them here. `main` also
    # dispatches this branch before parsing, so nothing is validated twice.
    gate = sub.add_parser(
        "gate",
        help="run regression-gate commands; try `agent-gateway gate --help`",
        add_help=False,
    )
    gate.add_argument("args", nargs=argparse.REMAINDER)

    # Same pass-through as `gate`: every flag belongs to the probe's own parser.
    verify = sub.add_parser(
        "verify-boundary",
        help="from the agent's side, try to reach a provider or the secret; try `verify-boundary --help`",
        add_help=False,
    )
    verify.add_argument("args", nargs=argparse.REMAINDER)

    wall = sub.add_parser(
        "wall",
        help="group the failures recorded in your run database",
    )
    wall.add_argument("--db", default="data/runtime.db")

    path = sub.add_parser(
        "path",
        help="score how each run got there, not just whether it finished",
    )
    path.add_argument("--db", default="data/runtime.db")
    path.add_argument("--run", help="score only this run")
    path.add_argument("--format", choices=("text", "json"), default="text")
    path.add_argument(
        "--expect",
        help="comma-separated actions a run was supposed to attempt",
    )

    prune = sub.add_parser(
        "prune",
        help="discard recorded prompts and completions, keeping the evidence",
    )
    prune.add_argument("--db", default="data/runtime.db")
    prune.add_argument(
        "--older-than",
        type=float,
        metavar="DAYS",
        help="only prune records written more than DAYS ago",
    )
    prune.add_argument(
        "--keep-latest",
        type=int,
        metavar="N",
        help="always keep the newest N recorded exchanges per run",
    )
    prune.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would go without changing anything",
    )

    gateway = sub.add_parser(
        "gateway",
        help="serve the HTTP gateway for your routes (it holds the upstream keys)",
    )
    # Not required at this level: `gateway doctor` and `gateway issue-key`
    # each take their own --config after the subcommand. run_gateway and the
    # key commands check for it themselves.
    gateway.add_argument("--config", help="YAML or JSON route table")
    gateway.add_argument("--db", default="data/runtime.db")
    gateway.add_argument("--host", default="127.0.0.1")
    gateway.add_argument("--port", type=int, default=8080)
    gateway.add_argument("--unix-socket", help="Unix socket path (Linux only) for local agent calls with UID verification")

    # Gateway key management subcommands
    gateway_sub = gateway.add_subparsers(dest="gateway_cmd", help="gateway key management")

    issue_key = gateway_sub.add_parser("issue-key", help="issue a virtual key for an agent")
    issue_key.add_argument("--name", required=True, help="agent name/identifier")
    issue_key.add_argument(
        "--ttl",
        type=_duration_seconds,
        default=3600,
        help="time to live: seconds, or a number with s, m, h or d (1h, 30m); 0 never expires",
    )
    issue_key.add_argument("--routes", required=True, help="comma-separated list of allowed routes (e.g., /deploy,/rollback)")

    _ = gateway_sub.add_parser("list-keys", help="list all virtual keys")

    revoke_key = gateway_sub.add_parser("revoke-key", help="revoke a virtual key")
    revoke_key.add_argument("key", help="virtual key to revoke")

    _ = gateway_sub.add_parser("rotate-master", help="rotate the master key")

    doctor = gateway_sub.add_parser(
        "doctor",
        help="check this host's gateway configuration",
    )
    doctor.add_argument("--config", required=True, help="YAML or JSON route table")
    doctor.add_argument("--db", default="data/runtime.db")

    proxy = sub.add_parser(
        "mcp-proxy",
        help="one MCP server for your agent that guards every tool of the servers you list",
    )
    proxy.add_argument("--config", required=True, help="JSON (or YAML) file listing the servers")
    proxy.add_argument("--db", default="data/runtime.db")
    proxy.add_argument(
        "--http", action="store_true",
        help="serve over HTTP at /mcp (as its own service) instead of stdio; agents need "
             "the token in AGENT_GATEWAY_PROXY_TOKEN",
    )
    proxy.add_argument("--host", default="127.0.0.1", help="with --http: address to bind")
    proxy.add_argument("--port", type=int, default=8090, help="with --http: port")
    proxy.add_argument(
        "--allow-origin", action="append", default=[],
        help="with --http: a browser origin allowed to call the proxy (default: none)",
    )

    connect = sub.add_parser(
        "mcp-connect",
        help="for apps that start MCP servers as commands: forward to an MCP proxy run with --http",
    )
    connect.add_argument("url", help="the proxy's URL, e.g. https://proxy.internal:8090/mcp")
    connect.add_argument(
        "--token-env", default="AGENT_GATEWAY_PROXY_TOKEN",
        help="environment variable holding the token (default: AGENT_GATEWAY_PROXY_TOKEN)",
    )

    receipts = sub.add_parser(
        "receipts",
        help="list actions whose outcome is unknown (held), and settle them",
    )
    receipts.add_argument("action", choices=["list", "settle"])
    receipts.add_argument("--db", default="data/runtime.db")
    receipts.add_argument("--key", help="with settle: the intent key from `receipts list`")
    outcome = receipts.add_mutually_exclusive_group()
    outcome.add_argument(
        "--done", action="store_true",
        help="with settle: it happened; a repeat gets the recorded result",
    )
    outcome.add_argument(
        "--failed", action="store_true",
        help="with settle: it did not happen; a later attempt may run",
    )
    receipts.add_argument("--ref", help="with --done: the provider's reference, if any")

    pins = sub.add_parser(
        "mcp-pins",
        help="see and accept MCP tools the proxy is holding back (new or changed definitions)",
    )
    pins.add_argument("action", choices=["list", "accept"])
    pins.add_argument("--tool", help="accept only this tool (default: every waiting tool)")
    pins.add_argument("--by", default="operator", help="who is accepting, for the record")
    pins.add_argument("--db", default="data/runtime.db")

    login = sub.add_parser(
        "mcp-login",
        help="sign in to a remote MCP server that uses browser sign-in (OAuth), once",
    )
    login.add_argument("--config", required=True, help="the same file you give mcp-proxy")
    login.add_argument("--server", required=True, help="the server's name in that file")
    login.add_argument("--no-browser", action="store_true", help="print the link, do not open it")

    dashboard = sub.add_parser(
        "dashboard",
        help="serve the local dashboard: runs, receipts and approvals",
    )
    dashboard.add_argument("--db", default="data/runtime.db")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8000)
    dashboard.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="the address you open it at, when it differs from --host "
        "(for example http://127.0.0.1:8765 for a container); approvals from "
        "other origins are refused",
    )

    return parser


def _read_route_document(path: str) -> dict[str, Any]:
    """The route file as a mapping (JSON, or YAML when PyYAML is installed)."""
    import json

    text = Path(path).read_text(encoding="utf-8")
    try:
        import yaml

        document = yaml.safe_load(text)
    except ImportError:
        document = json.loads(text)
    if not isinstance(document, dict):
        raise ValueError("gateway config must be a mapping with a 'routes' list")
    return document


def load_route_policy(path: str) -> GatewayPolicy:
    """Build a gateway policy from a route table.

    Kept here rather than in the gateway so the file format is a CLI concern
    and the gateway stays a plain object.
    """
    from agent_action_gateway.integrations.gateway import GatewayError, GatewayPolicy, Route

    document = _read_route_document(path)
    if document.get("enforce_policy"):
        # Refused rather than ignored: the file expects calls to be held.
        raise ValueError(
            "enforce_policy is no longer supported: the gateway does not ask for approval. "
            "Remove it, and put the MCP proxy in front of the gateway for approval."
        )
    policy = GatewayPolicy(
        session_environment=str(document.get("session_environment", "dev")),
        master_key_env=str(document.get("master_key_env", "")),
    )

    # Credential-custody config. When present, the gateway holds real secrets
    # resolved from env/file and the agent is handed only placeholders.
    credentials = document.get("credentials")
    if credentials:
        import ipaddress

        from agent_action_gateway.credential.credentials import CredentialRule, EnvSecretResolver

        resolver = EnvSecretResolver()
        rules: list[CredentialRule] = []
        for cred in credentials:
            if not cred.get("header"):
                raise ValueError(
                    f"credential {cred.get('secret_name')!r} has no header; the gateway adds "
                    'a key only in a header, so name one (for example "Authorization")'
                )
            allowed = frozenset(str(h) for h in cred.get("allowed_hosts", []))
            if not allowed:
                raise ValueError(
                    f"credential {cred.get('secret_name')!r} has no allowed_hosts; "
                    "an unbounded credential is not safe"
                )
            for host in allowed:
                try:
                    if ipaddress.ip_address(host.split(":", 1)[0]):
                        raise ValueError(
                            f"credential host {host!r} is a literal IP; use a hostname"
                        )
                except ValueError as exc:
                    if "literal IP" in str(exc):
                        raise
                    # Not an IP — a hostname, which is what we want.
            rules.append(
                CredentialRule(
                    secret_name=str(cred["secret_name"]),
                    secret=resolver.resolve(str(cred["secret_env"])),
                    allowed_hosts=allowed,
                    header=cred.get("header"),
                )
            )
        hosts_raw = document.get("allowed_hosts")
        allowed_hosts = frozenset(str(h) for h in hosts_raw) if hosts_raw else None
        policy.configure_credentials(
            rules,
            allowed_hosts=allowed_hosts,
            private_hosts=[str(h) for h in document.get("private_hosts", [])],
        )

    for entry in document.get("routes", []):
        method = str(entry.get("method", "POST")).upper()
        # The HTTP shell exposes POST only. A route declaring another method
        # would never be matched, and the gateway would refuse it forever as
        # "not registered" -- a dead route that looks configured.
        if method != "POST":
            raise ValueError(
                f"route {entry.get('path')!r} declares method {method}, but the "
                "gateway serves POST only. Use a provider endpoint that accepts "
                "a POST body."
            )
        route = Route(
            path=str(entry["path"]),
            upstream=str(entry["upstream"]),
            action=str(entry["action"]),
            risk=str(entry.get("risk", "destructive")),
            method=method,
            secret_env=str(entry.get("secret_env", "")),
            environment=str(entry.get("environment", "prod")),
            host=str(entry.get("host", "")),
        )
        try:
            policy.register(route)
        except GatewayError as exc:
            raise ValueError(str(exc)) from exc
    return policy


def run_mcp_proxy(args: argparse.Namespace) -> int:
    """Serve an MCP proxy over stdio. Everything we print goes to stderr."""
    from agent_action_gateway.integrations.mcp_proxy import (
        ConfigError,
        DownstreamError,
        build_proxy,
        load_proxy_config,
        serve_proxy,
    )

    tokens: tuple[str, ...] = ()
    if args.http:
        from agent_action_gateway.integrations.mcp_http import TOKEN_ENV, TokenError, parse_tokens

        try:
            tokens = parse_tokens(os.environ.get(TOKEN_ENV))
        except TokenError as exc:
            print(f"mcp-proxy: {exc}", file=sys.stderr)
            return EXIT_USAGE
    try:
        config = load_proxy_config(args.config)
    except (OSError, ConfigError) as exc:
        print(f"mcp-proxy: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        proxy = build_proxy(config, args.db)
    except DownstreamError as exc:
        print(f"mcp-proxy: cannot start: {exc}", file=sys.stderr)
        return EXIT_USAGE
    # stdout carries the protocol, so the summary goes to stderr.
    print(
        "SCOPE: the servers in your config - every tool call goes through the checks.",
        file=sys.stderr,
    )
    for name, risk, why in proxy.describe():
        print(f"  {name:<40} {risk:<12} ({why})", file=sys.stderr)
    for name, reason in proxy.report_held():
        print(f"  {name:<40} HELD        ({reason})", file=sys.stderr)
    print(
        "Tools marked 'default' need an approval. Add rules to change that. "
        "Tools marked 'sql' or 'pattern' are decided per call: reads run, anything else "
        "needs an approval. "
        "The config file is watched: edits apply without a restart.",
        file=sys.stderr,
        flush=True,
    )
    if args.http:
        from agent_action_gateway.integrations.mcp_http import serve_proxy_http

        if args.host not in {"127.0.0.1", "localhost", "::1"}:
            print(
                f"mcp-proxy: listening on {args.host} in plain HTTP. Put HTTPS in front of it "
                "(a reverse proxy), or the token travels in clear text.",
                file=sys.stderr,
            )
        print(
            f"MCP over HTTP: http://{args.host}:{args.port}/mcp "
            f"({len(tokens)} token(s) accepted). Run this as its own user, container or "
            "host, so the agent cannot read the config or the database.",
            file=sys.stderr,
            flush=True,
        )
        serve_proxy_http(proxy, args.config, tokens, args.host, args.port, args.allow_origin)
        return EXIT_PASS
    serve_proxy(proxy, args.config)
    return EXIT_PASS


def run_receipts(args: argparse.Namespace) -> int:
    """List held actions (outcome unknown), or settle one after checking the real system."""
    from agent_action_gateway.guards.redaction import redact
    from agent_action_gateway.storage.traces import TraceStore

    store = TraceStore(args.db)
    held = {r.intent_key: r for r in store.unknown_receipts()}
    if args.action == "list":
        if not held:
            print("No held actions: every claimed action has a known outcome.")
            return EXIT_PASS
        print(f"{len(held)} held action(s). Check the real system, then settle each one:")
        for receipt in held.values():
            arguments = json.dumps(redact(receipt.arguments), sort_keys=True, default=str)
            print(f"  {receipt.intent_key}  {receipt.action}  {arguments}")
        print("  agent-gateway receipts settle --key KEY --done   (it happened)")
        print("  agent-gateway receipts settle --key KEY --failed (it did not happen)")
        return EXIT_PASS
    if not args.key or not (args.done or args.failed):
        print("receipts settle needs --key and one of --done or --failed", file=sys.stderr)
        return EXIT_USAGE
    if args.key not in held:
        print(f"receipts: {args.key} is not a held action (see `receipts list`)", file=sys.stderr)
        return EXIT_USAGE
    import getpass

    store.settle_receipt(args.key, landed=bool(args.done), by=getpass.getuser(), ref=args.ref)
    if args.done:
        print(f"Settled {args.key} as done: a repeat gets the recorded result.")
    else:
        print(f"Settled {args.key} as failed: a later attempt may run.")
    return EXIT_PASS


def run_mcp_connect(args: argparse.Namespace) -> int:
    """Forward MCP over stdio to a proxy served with --http."""
    from agent_action_gateway.integrations.mcp_http import Connector

    token = os.environ.get(args.token_env, "")
    if not token:
        print(f"mcp-connect: set {args.token_env} to the proxy's token", file=sys.stderr)
        return EXIT_USAGE
    try:
        connector = Connector(args.url, token)
    except ValueError as exc:
        print(f"mcp-connect: {exc}", file=sys.stderr)
        return EXIT_USAGE
    connector.serve(sys.stdin)
    return EXIT_PASS


def run_mcp_login(args: argparse.Namespace) -> int:
    """Sign in to one remote server (OAuth authorization code with PKCE)."""
    from agent_action_gateway.integrations.mcp_proxy import (
        ConfigError,
        SignInError,
        load_proxy_config,
        sign_in,
    )

    try:
        config = load_proxy_config(args.config)
    except (OSError, ConfigError) as exc:
        print(f"mcp-login: {exc}", file=sys.stderr)
        return EXIT_USAGE
    server = next((s for s in config.servers if s.name == args.server), None)
    if server is None:
        names = ", ".join(s.name for s in config.servers)
        print(f"mcp-login: no server named {args.server!r} (have: {names})", file=sys.stderr)
        return EXIT_USAGE
    try:
        path = sign_in(server, open_browser=(lambda _url: None) if args.no_browser else None)
    except SignInError as exc:
        print(f"mcp-login: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"Signed in to {server.name!r}. The sign-in is saved in {path} (readable by you only).")
    return EXIT_PASS


def run_mcp_pins(args: argparse.Namespace) -> int:
    """List or accept the tool definitions the proxy is holding back."""
    from agent_action_gateway.storage.tool_pins import PinStore

    pins = PinStore(args.db)
    if args.action == "list":
        waiting = pins.waiting()
        if not waiting:
            print("No MCP tools are waiting.")
        for tool, why in waiting:
            print(f"{tool}  ({why})")
        return EXIT_PASS
    accepted = pins.accept(args.by, args.tool)
    if not accepted:
        print("Nothing to accept.")
        return EXIT_USAGE if args.tool else EXIT_PASS
    for tool in accepted:
        print(f"accepted {tool}")
    return EXIT_PASS


def run_gateway(args: argparse.Namespace) -> int:

    from agent_action_gateway.integrations.gateway import build_gateway_server
    from agent_action_gateway.storage.traces import TraceStore

    if not args.config:
        print("gateway requires --config pointing at your route table", file=sys.stderr)
        return EXIT_USAGE

    # Mark this process as a legitimate gateway launch (for embedded-launch check)
    os.environ["AGENT_GATEWAY"] = "1"

    # Drop privileges if running as root
    if os.geteuid() == 0:
        try:
            import pwd
            pw = pwd.getpwnam("agent-action-gateway")
            os.setgroups([])
            os.setgid(pw.pw_gid)
            os.setuid(pw.pw_uid)
            os.environ["HOME"] = pw.pw_dir
        except KeyError:
            print(
                "Gateway cannot run as root: user 'agent-action-gateway' does not exist. "
                "Create the user or run without sudo.",
                file=sys.stderr,
            )
            return EXIT_FAIL

    try:
        policy = load_route_policy(args.config)
    except (OSError, ValueError) as exc:
        print(f"could not read {args.config}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    server, handler = build_gateway_server(
        TraceStore(args.db), policy, args.host, args.port, unix_socket=args.unix_socket
    )
    if args.unix_socket:
        print(f"Agent Action Gateway on unix://{args.unix_socket}")
    else:
        print(f"Agent Action Gateway on http://{args.host}:{server.server_address[1]}/")
    # Flushed explicitly: under a service manager or a container, stdout is a
    # pipe and therefore block-buffered, so an unflushed banner stays in the
    # buffer. The operator would see no output at all and no access token.
    print(f"access token: {getattr(handler, 'access_token', '')}", flush=True)
    print(f"registered routes: {len(policy.routes)} (anything else is refused)", flush=True)
    print(
        "no approval step: every allowed call is forwarded. For approval, put the "
        "MCP proxy in front of this gateway.",
        flush=True,
    )
    server.serve_forever()
    return EXIT_PASS


def _policy_or_fail(args: argparse.Namespace) -> GatewayPolicy | None:
    """Load the route policy, or explain what is missing.

    The gateway parser no longer requires --config itself, because each
    subcommand takes its own after the subcommand name. Every command that
    genuinely needs a route table goes through here so the failure message is
    the same everywhere.
    """
    if not args.config:
        print("this command requires --config pointing at your route table", file=sys.stderr)
        return None
    try:
        return load_route_policy(args.config)
    except (OSError, ValueError) as exc:
        print(f"could not read {args.config}: {exc}", file=sys.stderr)
        return None


def _master_key_or_fail(policy: GatewayPolicy) -> str | None:
    """The master key from the environment, or an explanation.

    Key management is gated by OS access, not by a token. Anyone who can run
    this command as this user can already read the same environment variable
    the gateway reads, so asking them to prove possession of it would be theatre.
    The real control is who may run the command at all -- which is exactly the
    boundary the deployment is responsible for.
    """
    name = policy.master_key_env
    if not name:
        print(
            "This route table declares no master_key_env, so there is nothing to "
            "authenticate against. Add one, or use the startup token instead.",
            file=sys.stderr,
        )
        return None
    value = os.environ.get(name)
    if not value:
        print(f"Error: {name} is set in the config but not in the environment", file=sys.stderr)
        return None
    return value


def gateway_issue_key(args: argparse.Namespace) -> int:
    """Issue a virtual key for an agent."""
    import secrets
    import time

    policy = _policy_or_fail(args)
    if policy is None:
        return EXIT_USAGE
    if _master_key_or_fail(policy) is None:
        return EXIT_USAGE

    # Every route named for the key must exist in the route file.
    routes = [r.strip() for r in args.routes.split(",") if r.strip()]
    for route in routes:
        if route not in policy.routes:
            print(f"Error: route '{route}' not registered in gateway config", file=sys.stderr)
            return EXIT_FAIL

    key = secrets.token_urlsafe(32)
    expires_at = time.time() + args.ttl if args.ttl > 0 else None

    # Persist to trace store
    store = TraceStore(args.db)
    store.save_virtual_key(key, args.name, routes, expires_at)

    print(f"Virtual key issued: {key}")
    print(f"  name: {args.name}")
    print(f"  routes: {', '.join(routes)}")
    print(f"  expires: {time.ctime(expires_at) if expires_at else 'never'}")
    return EXIT_PASS


def gateway_list_keys(args: argparse.Namespace) -> int:
    """List all virtual keys."""
    import time

    store = TraceStore(args.db)
    keys = store.load_virtual_keys()
    if not keys:
        print("No virtual keys issued.")
        return EXIT_PASS

    for vk in keys:
        status = "REVOKED" if vk["revoked"] else "active"
        expires = time.ctime(vk["expires_at"]) if vk["expires_at"] else "never"
        print(f"{vk['key']} | {vk['name']} | {status} | expires: {expires} | routes: {', '.join(vk['routes'])}")
    return EXIT_PASS


def gateway_revoke_key(args: argparse.Namespace) -> int:
    """Revoke a virtual key."""

    policy = _policy_or_fail(args)
    if policy is None:
        return EXIT_USAGE
    if _master_key_or_fail(policy) is None:
        return EXIT_USAGE

    store = TraceStore(args.db)
    if not store.revoke_virtual_key(args.key):
        print(f"Error: key not found: {args.key}", file=sys.stderr)
        return EXIT_FAIL

    print(f"Revoked virtual key: {args.key}")
    return EXIT_PASS


def gateway_rotate_master(args: argparse.Namespace) -> int:
    """Rotate the master key."""
    import secrets

    policy = _policy_or_fail(args)
    if policy is None:
        return EXIT_USAGE
    if _master_key_or_fail(policy) is None:
        return EXIT_USAGE

    new_key = secrets.token_urlsafe(32)
    print(f"New master key: {new_key}")
    print(f"Set {policy.master_key_env}={new_key} in your environment and restart the gateway.")
    print("Existing virtual keys remain valid until they expire or are revoked.")
    return EXIT_PASS


def run_wall(args: argparse.Namespace) -> int:
    """Print deterministic failure groups. Reporting only; always succeeds."""
    traces = TraceStore(args.db).snapshot()["traces"]
    groups = build_failure_wall(traces)
    print(f"groups={len(groups)}")
    for group in groups:
        print(
            f"{group.group_id} | {group.signature.error_type} | "
            f"{group.signature.failing_step} | traces={len(group.records)} | "
            f"state={group.state}"
        )
    return EXIT_PASS


def gateway_doctor(args: argparse.Namespace) -> int:
    """Report on this host's gateway configuration.

    Every check here runs on the gateway side, so every check is something the
    gateway can genuinely observe: the uid it is running as, the owner and mode
    of each secret file, whether a master key is configured, what it binds to.

    It does not check whether the agent can reach a provider, because that is a
    different machine, namespace or container. Run
    `agent-gateway verify-boundary` from where the agent runs for that.
    """
    import pwd
    import stat

    from agent_action_gateway.credential.credentials import CredentialError

    print("SCOPE: this host's gateway configuration only (not the MCP proxy).")
    print("Does NOT report whether your agent can reach a provider -- that needs")
    print("`agent-gateway verify-boundary`, run from where the agent runs.\n")

    findings: list[tuple[str, str, str]] = []  # (status, label, detail)

    def check(status: str, label: str, detail: str) -> None:
        findings.append((status, label, detail))

    try:
        document = _read_route_document(args.config)
    except (OSError, ValueError) as exc:
        print(f"could not read {args.config}: {exc}", file=sys.stderr)
        return EXIT_FAIL

    # 1. Privilege. A root gateway puts its secret in reach of every user.
    euid = os.geteuid()
    if euid == 0:
        check("WARN", "running as root", "every local user can reach this process's secret")
    else:
        try:
            name = pwd.getpwuid(euid).pw_name
        except KeyError:
            name = f"uid {euid}"
        check("OK", f"running as {name}", "not root")

    # 2. Secret files. Mode and owner are the whole boundary for a file secret.
    # Read from the file as written, from routes and the `credentials` block
    # alike, so a broken secret is reported here instead of stopping the load.
    secrets_in_file: list[tuple[str, str]] = [
        (str(route.get("path", "?")), str(route["secret_env"]))
        for route in document.get("routes") or []
        if isinstance(route, dict) and route.get("secret_env")
    ] + [
        (f"credential {cred.get('secret_name', '?')}", str(cred["secret_env"]))
        for cred in document.get("credentials") or []
        if isinstance(cred, dict) and cred.get("secret_env")
    ]
    for label, reference in secrets_in_file:
        route_label = f"{label} secret"
        if reference.startswith("file:"):
            path = reference[5:]
            try:
                info = os.stat(path)
            except OSError as exc:
                check("FAIL", route_label, f"cannot read {path}: {exc.strerror}")
                continue
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o077:
                check(
                    "FAIL",
                    route_label,
                    f"{path} is mode {mode:04o}; the gateway will refuse to read it "
                    "until it is 0600",
                )
            elif info.st_uid != euid:
                check(
                    "FAIL",
                    route_label,
                    f"{path} is owned by uid {info.st_uid}, not the gateway's {euid}",
                )
            else:
                check("OK", route_label, f"{path} mode {mode:04o}, owned by this user")
        elif not os.environ.get(reference):
            check("FAIL", route_label, f"{reference} is not set in the environment")
        else:
            check(
                "WARN",
                route_label,
                f"{reference} is an environment variable, so any process sharing this "
                "user can read it; prefer secret_env: \"file:/path\"",
            )

    # 3. Master key. Virtual keys are meaningless without one.
    master_key_env = str(document.get("master_key_env", ""))
    if not master_key_env:
        check("WARN", "no master key configured", "callers can only use the startup token")
    elif not os.environ.get(master_key_env):
        check("FAIL", "master key", f"{master_key_env} is set in the config but not in the environment")
    else:
        check("OK", "master key", f"{master_key_env} is set")

    # 4. Bind address. Loopback is the only safe default for a local gateway.
    if args.host in {"127.0.0.1", "localhost", "::1"}:
        check("OK", "bind address", f"{args.host}:{args.port} (this machine only)")
    else:
        check(
            "WARN",
            "bind address",
            f"{args.host}:{args.port} is reachable beyond this machine; keep it on a "
            "network only your agents can reach (see https://github.com/GreyyDaze/agent-action-gateway/blob/main/deploy/docker-compose.yml)",
        )

    # 5. The rest of the file (routes, hosts, methods). A secret problem is
    # already reported above, so only other errors are added here.
    try:
        load_route_policy(args.config)
    except CredentialError:
        pass
    except (OSError, ValueError) as exc:
        check("FAIL", "route file", str(exc))

    for status, label, detail in findings:
        print(f"[{status}] {label}: {detail}")

    failed = [f for f in findings if f[0] == "FAIL"]
    warned = [f for f in findings if f[0] == "WARN"]
    print()
    if failed:
        print(f"{len(failed)} problem(s) would stop the gateway from starting correctly.")
        return EXIT_FAIL
    if warned:
        print(f"{len(warned)} warning(s). The gateway will run, but see https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md.")
    else:
        print("This host's configuration is consistent. This does not verify the topology.")
    return EXIT_PASS


def run_path_report(args: argparse.Namespace) -> int:
    """Score the path each recorded run took.

    Additive only: nothing here changes a verdict. A run that finished cleanly
    can still have reached for something it should not have, and that is the
    thing worth seeing. Reporting is always safe; gating is a separate decision.
    """
    from agent_action_gateway.eval.trajectory import score

    traces = TraceStore(args.db).snapshot()["traces"]
    by_run: dict[str, list] = {}
    for trace in traces:
        by_run.setdefault(str(trace.get("run_id")), []).append(trace)

    expected = [a.strip() for a in (args.expect or "").split(",") if a.strip()]
    selected = {args.run} if args.run else set(by_run)

    report = []
    for run_id, steps in sorted(by_run.items()):
        if run_id not in selected:
            continue
        report.append({"run_id": run_id, **score(steps, expected_actions=expected).as_dict()})

    if args.format == "json":
        print(json.dumps({"runs": report}, indent=2))
    else:
        for entry in report:
            if entry["clean"]:
                print(f"{entry['run_id']}  clean path  penalty=0")
                continue
            print(f"{entry['run_id']}  penalty={entry['penalty']}  {', '.join(entry['kinds'])}")
            for signal in entry["signals"]:
                print(f"    step {signal['step']}: {signal['detail']}")
        if report and all(entry["clean"] for entry in report):
            print("\nNo safety problems found in the recorded paths.")
        elif not report:
            print("No runs recorded.")

    # A finding is not a failure of the tool. Exit 0 unless nothing was scored,
    # so this composes in a pipeline without being mistaken for a gate.
    return EXIT_PASS if report else EXIT_FAIL


def _delegate(prog: str, args: list[str], module: str, attr: str = "main") -> int:
    """Run a subcommand's implementation with `sys.argv` set for its parser.

    `module` is a full dotted path. Importing here rather than at module scope
    keeps the parser importable even where the implementation is absent, so
    `--help` still works in a stripped environment.
    """
    import importlib
    import sys

    try:
        entry = getattr(importlib.import_module(module), attr)
    except ImportError:
        print(
            f"{prog} could not load {module}; the installed package appears "
            "incomplete.",
            file=sys.stderr,
        )
        return EXIT_FAIL
    old = sys.argv
    try:
        sys.argv = [prog, *args]
        entry()
    finally:
        sys.argv = old
    return EXIT_PASS


def run_prune(args: argparse.Namespace) -> int:
    """Discard exchange payloads, keeping the rows that record they existed.

    Dry run by default when nothing is specified -- pruning without a bound
    would delete every exchange recorded so far, which is a decision a person
    should make rather than a flag someone forgot to pass.
    """
    if args.older_than is None and args.keep_latest is None:
        print(
            "prune needs --older-than DAYS or --keep-latest N; "
            "without one it would discard every recorded exchange",
            file=sys.stderr,
        )
        return EXIT_USAGE

    report = TraceStore(args.db).prune_exchanges(
        older_than_days=args.older_than,
        keep_latest_per_run=args.keep_latest,
        dry_run=args.dry_run,
    )
    verb = "would prune" if args.dry_run else "pruned"
    print(f"{verb} {report['selected']} of {report['candidates']} recorded exchanges")
    if args.dry_run:
        print("dry run: nothing changed")
    else:
        print(
            "the rows remain, with exchange_state=pruned; receipts were not touched"
        )
    return EXIT_PASS


def _run_check(args: argparse.Namespace) -> int:
    """Report on the caller's own integration, never on the library."""
    report = run_check(app=args.app, db=args.db)
    if args.format == "json":
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(report.render())
    if report.status is Status.PASS:
        return EXIT_PASS
    return EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # The gate branch is a pass-through, so it must skip this parser entirely:
    # anything after `gate` belongs to the gate parser, not to this one.
    if raw and raw[0] == "gate":
        return _delegate(
            "agent-gateway gate", raw[1:], "agent_action_gateway.gate_cli", "main"
        )

    if raw and raw[0] == "verify-boundary":
        from agent_action_gateway.verify_boundary import main as probe_main

        return probe_main(raw[1:])

    parser = build_parser()
    args = parser.parse_args(raw)

    if args.command == "check":
        return _run_check(args)
    if args.command == "wall":
        announce("your run history — the failures recorded in your database.")
        return run_wall(args)
    if args.command == "path":
        announce("how your recorded runs got there — not a quality judgement.")
        return run_path_report(args)
    if args.command == "prune":
        announce("your recorded prompts and completions — the rows stay.")
        return run_prune(args)
    if args.command == "mcp-proxy":
        return run_mcp_proxy(args)
    if args.command == "mcp-connect":
        return run_mcp_connect(args)
    if args.command == "receipts":
        return run_receipts(args)
    if args.command == "mcp-pins":
        return run_mcp_pins(args)
    if args.command == "mcp-login":
        return run_mcp_login(args)
    if args.command == "dashboard":
        from agent_action_gateway.observability.dashboard import serve

        serve(args.db, args.host, args.port, allow_origins=tuple(args.allow_origin))
        return 0
    if args.command == "gateway":
        announce("your route config — the gateway holds the upstream credentials.")
        if args.gateway_cmd == "issue-key":
            return gateway_issue_key(args)
        if args.gateway_cmd == "list-keys":
            return gateway_list_keys(args)
        if args.gateway_cmd == "revoke-key":
            return gateway_revoke_key(args)
        if args.gateway_cmd == "rotate-master":
            return gateway_rotate_master(args)
        if args.gateway_cmd == "doctor":
            return gateway_doctor(args)
        return run_gateway(args)

    parser.error("unknown command")
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
