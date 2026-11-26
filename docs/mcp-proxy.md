# MCP Proxy

Many agents get their tools from MCP servers instead of importing a library. The
proxy sits between such an agent and those servers: the agent connects only to
the proxy. The proxy connects to the servers you list, merges their tools into one
list (named `server__tool`), and runs every call through the same checks as the
[library](sdk.md): limits, environment, approval and once-only effects. It uses no
MCP SDK.

## Contents

- [Start it](#start-it)
- [Connecting servers](#connecting-servers)
  - [Signing in to a remote server](#signing-in-to-a-remote-server)
  - [Staying connected](#staying-connected)
- [Deciding the risk](#deciding-the-risk)
  - [Risk decided per call](#risk-decided-per-call)
  - [Pinned definitions](#pinned-definitions)
- [What happens on a call](#what-happens-on-a-call)
- [Changing the config](#changing-the-config)
- [Run it as its own service (HTTP)](#run-it-as-its-own-service-http)
  - [Start the service](#start-the-service)
  - [Connect your agent](#connect-your-agent)
  - [Report tokens and cost](#report-tokens-and-cost)
- [Keys and the boundary](#keys-and-the-boundary)
- [Tested with](#tested-with)

## Start it

```bash
agent-gateway mcp-proxy --config servers.json --db gateway.db
```

`servers.json` lists the servers. The `mcpServers` block that Claude Desktop and
Cursor use works as it is:

```json
{
  "environment": "staging",
  "servers": {
    "db": { "command": "npx", "args": ["-y", "some-postgres-mcp"], "environment": "staging" },
    "tickets": { "url": "https://mcp.example.com/mcp",
                 "headers": { "Authorization": "Bearer ${TICKETS_TOKEN}" } }
  },
  "rules": [
    { "match": "db__list_*", "risk": "read" },
    { "match": "db__run_sql", "argument": "sql", "check": "sql" }
  ],
  "require": [
    { "match": "db__run_*", "arguments": ["target_database"] }
  ],
  "untrusted_output": ["tickets__*"],
  "limits": { "max_steps": 200 }
}
```

## Connecting servers

You do not write routes. At start-up the proxy asks each server for its tools and
prints each one with its risk class on stderr.

| Server key | Meaning |
|---|---|
| `command` | starts a local server over stdio; `args`, `env` and `cwd` are optional |
| `url` | connects to a remote server over Streamable HTTP |
| `headers` | headers sent to a remote server |
| `timeout` | seconds a call may take before its result counts as unknown (default 30) |
| `environment` | where the server's tools act |
| `trust_hints` | whether to believe the server's read-only marks (default on) |

`${NAME}` in `command`, `args`, `env`, `cwd`, `url`, `headers` and `oauth` values
is read from the environment, so a token need not sit in the file. A server that
cannot start stops the proxy.

### Signing in to a remote server

**Client credentials.** Use this instead of an `Authorization` header when the
server wants a token from an authorization server:

```json
"oauth": { "token_url": "https://auth.example.com/token", "client_id": "...",
           "client_secret": "${TICKETS_SECRET}", "scope": "tools" }
```

The proxy fetches a token, reuses it until shortly before it expires, and fetches
a new one if the server rejects it (once). The secret is never printed or kept in
an error.

**Browser sign-in**, for a server where a person signs in once (authorization
code with PKCE). Set `"flow": "authorization_code"` and a `token_file`, then run:

```bash
agent-gateway mcp-login --config servers.json --server tickets
```

- It opens your browser (`--no-browser` prints the link), waits for the redirect
  on `127.0.0.1`, and saves the tokens in `token_file` (mode 0600; a file others
  can read is refused).
- The proxy uses the tokens and refreshes them when they expire, or once if the
  server rejects them. With no sign-in, or no way to refresh, it tells you to run
  `mcp-login`.
- Give the server's `authorization_url`, `token_url` and `client_id`, or leave all
  three out. `client_secret` and `redirect_port` are optional.
- Left out, `mcp-login` finds the endpoints from the server (RFC 9728 and RFC
  8414, as the MCP spec describes) and registers a client if the server allows it
  (RFC 7591). It saves what it found in the token file, for later refreshes. It
  accepts only `https` addresses (or `http` to this machine). If the server offers
  neither, it says so and you give the values by hand.

### Staying connected

| Event | What the proxy does |
|---|---|
| A remote server forgets the proxy's session (HTTP 404) | starts a new session and sends the message again; safe, because the server did not act on it |
| A remote server announces tool changes (on the optional stream opened with a GET) | applies [pinning](#pinned-definitions); if the server has no such stream, it stops asking |
| A local server has stopped | restarts it before the next call and checks its tools against the pins, at most three times a minute. A call that was in flight is not repeated |

## Deciding the risk

The first rule that matches the tool name wins. With no rule, a tool is `read`
only if its server marks it `readOnlyHint` and the server has `trust_hints` on.
Everything else is destructive and needs an approval.

### Risk decided per call

Some tools do anything, such as `execute_sql` or `run_command`. A fixed risk is
wrong for them: `read` lets a `DROP` through, and `destructive` makes every
harmless read wait for a person. A rule with `argument` instead of `risk` checks
that argument on each call. A call is `read` only if the value passes the check.
Anything else, including a value that is not a string, needs an approval for those
exact arguments. Reads are recorded as `<tool>:read`.

Give exactly one of these:

**`"check": "sql"`**, the built-in SQL checker:

```json
{ "match": "db__execute_sql", "argument": "sql", "check": "sql" }
```

- A read means every statement starts with `SELECT`, `WITH`, `SHOW`, `EXPLAIN`,
  `VALUES` or `TABLE`, and nothing writes, locks rows or calls a known server
  function that acts.
- Comments and strings are ignored. Text it cannot read for sure (an unclosed
  quote) is not a read. It reads SQL the PostgreSQL way.
- It cannot see inside your own functions: `SELECT my_cleanup()` counts as a read.
  If that matters, give the database server a user that cannot write.

**`"read_if"`**, your own patterns (Python regular expressions). The **whole**
value must match one of them:

```json
{ "match": "shell__run", "argument": "command", "read_if": ["ls( [\\w./-]+)*"] }
```

The pattern is your responsibility: `ls.*` would also let `ls; rm -rf /` through.
Allow only the characters you need, and never `;`, `&`, `|`, backticks, `$` or
new lines.

### Pinned definitions

A server's hint is its own claim, and the MCP specification says not to trust
annotations from servers you do not trust. So the first time the proxy sees a
server, it pins each tool's full definition. A tool whose definition changes, or a
new tool on a pinned server, is hidden and refused until a person accepts it:

```bash
agent-gateway mcp-pins list --db gateway.db
agent-gateway mcp-pins accept --db gateway.db --tool db__run_sql   # or no --tool for all
# --by NAME records who accepted it
```

The dashboard also lists these under **Tools waiting** when it points at the
proxy's database. It shows each part of the definition that differs, before and
after, with unprintable characters written as codes. **Accept new definition**
accepts only what the page showed: if the tool changed again, it asks you to read
the newest one. The CLI command accepts whatever is waiting when it runs. A tool
pinned by version 0.4.0 or older has no saved earlier definition until the proxy
sees it unchanged once; if it changed first, only the new one is shown.

Pins are stored in that database, so a change made while the proxy was stopped is
caught at the next start. For a server you do not trust
at all, set `"trust_hints": false` and use rules.

## What happens on a call

| Step | Behaviour |
|---|---|
| **Stop and ask** | a call missing an argument that the tool's schema (or `require`) requires is refused before any step is spent or approval created. The agent is told to ask the user, and the refusal is recorded. Unlike the [library](sdk.md#stop-and-ask), the proxy keeps refusing after two questions |
| **Limits** | one proxy process is one budget: 500 steps, one hour and no cost limit by default (change under `limits`; `max_dollars` for cost). Once a limit is reached, including three identical calls in a row, every call is refused until a restart |
| **Environment** | the top-level `environment` is the session's; a server's `environment` is where its tools act. A non-production session cannot reach `prod` |
| **Approval** | a blocked call returns an error with an approval id. Approve it in `agent-gateway dashboard --db gateway.db`; the agent repeats the call and the proxy finds the approval. It covers those exact arguments and works once. A client may pass the id in `params._meta["agent-action-gateway/approval_id"]`. Tool arguments are never read for checks, so any argument name is safe |
| **Evidence** | the approval carries the newest [read results](sdk.md#collected-automatically) the proxy passed to its agents, in one list shared by all of them. `untrusted_output` (name patterns on `server__tool`) marks outside content as untrusted; `"auto_evidence": false` turns collection off. Both apply on a config reload |
| **Repeat** | an action that already ran is not run again (it needs an approval again first). The agent gets a redacted copy of the first result (up to 16 KB), or a message that it ran |
| **Unknown result** | a timeout, a dead server or a broken reply leaves the attempt unfinished; the same call is refused until a person settles it ([which failures](receipt-guarantees.md#which-failures-may-be-retried)) |

## Changing the config

The config file is watched. A change to a server, a rule or a `require` entry
applies within about a second. If it changes the tools, a definition, a risk class
or a required argument, the agent's client is told the tool list changed (a client
that ignores this sees the new list the next time it asks). A server's own
tool-change notices are picked up too. A server that cannot start leaves the
running setup as it was. `environment` and `limits` need a restart.

## Run it as its own service (HTTP)

Started by the agent's app over stdio, the proxy runs as the agent's own user. An
agent with a terminal or file access could then change its config, approve itself
through its database, or read the real servers' secrets. An agent that reaches MCP
servers only by URL cannot use it at all. With `--http` the proxy runs as a
service, so you can put it across the
[two boundaries](gateway-deployment.md#two-boundaries):

```mermaid
flowchart LR
    subgraph agentside[Agent's user, container or host]
        A[Agent<br/>proxy URL + token only]
    end
    subgraph proxyside[Proxy's user, container or host]
        P[MCP proxy --http<br/>config, approvals, server secrets]
        D[Dashboard]
    end
    A -->|HTTP + token| P
    P --> S[Real MCP servers / gateway]
    D --- P
    A -.->|blocked by boundary B| S
```

| Lives on the proxy's side | Lives on the agent's side |
|---|---|
| `servers.json`, the database (approvals, records), the real servers' secrets, network access to the real systems, the dashboard | the proxy's URL and a token (`AGENT_GATEWAY_PROXY_TOKEN`), nothing else |

- **Boundary A:** run it as its own OS user, container or host, so the agent cannot
  read `servers.json`, the database or the secrets.
- **Boundary B:** the agent's network reaches the proxy and nothing else that
  matters. The agent can run commands in its own box, but has no key to steal and
  no other way out.
- **Approvals:** run the dashboard on the proxy's side, against the same database.
- **HTTPS:** across machines, put a TLS reverse proxy in front.

### Start the service

```bash
AGENT_GATEWAY_PROXY_TOKEN=... agent-gateway mcp-proxy --config servers.json \
    --db proxy.db --http --host 0.0.0.0 --port 8090
```

It serves MCP's Streamable HTTP transport at `/mcp`. Use `--host 127.0.0.1` to
keep it to this machine.

| Topic | Rule |
|---|---|
| Tokens | every request needs `Authorization: Bearer <token>`. Several tokens are separated by commas, at least 16 characters each |
| Rights | a token lets an agent call tools through the checks. It cannot approve anything: the dashboard has its own token |
| Web pages | a request with an `Origin` header is refused unless allowed with `--allow-origin` |
| Sessions | each `initialize` opens a session that belongs to its token |
| Replies | plain JSON, with no event stream, so the agent sees tool-list changes the next time it lists tools |

**Reference setup:** `deploy/docker-compose.proxy.yml` runs the proxy, the gateway
behind it and the dashboard beside it, on separate networks, and
`make verify-proxy-boundary` checks it from the agent's side
([deploy/README](../deploy/README.md#the-mcp-proxy)). There is no Kubernetes file
for the proxy yet; the Compose file shows the shape to copy.

### Connect your agent

An agent that takes a URL connects to `https://<host>/mcp` with the token as a
bearer header. An app that only starts commands (Claude Desktop, Cursor) uses
`mcp-connect`, which forwards stdio to the URL and holds nothing else:

```json
{ "mcpServers": { "safe-tools": {
    "command": "agent-gateway",
    "args": ["mcp-connect", "https://proxy.internal/mcp"],
    "env": { "AGENT_GATEWAY_PROXY_TOKEN": "..." } } } }
```

`mcp-connect` reads the token from `AGENT_GATEWAY_PROXY_TOKEN` (or the variable
named with `--token-env NAME`). It refuses plain `http` to another machine, never
follows a redirect, and opens a new session if the proxy restarted. Not built:
OAuth sign-in for agents, so platforms that connect only with OAuth cannot use the
proxy yet.

### Report tokens and cost

The proxy never sees the model, so it cannot count tokens or cost. An agent you
write yourself can report them with the same token, with no MCP session:

```bash
curl -X POST https://<host>/usage -H "Authorization: Bearer $AGENT_GATEWAY_PROXY_TOKEN" \
  -d '{"tokens_in": 120, "tokens_out": 30, "cost_usd": 0.0021}'
```

The fields are `tokens_in`, `tokens_out`, `cost_usd` and `latency_ms`: send at
least one, each 0 or more, with whole token counts. Apps such as Claude Desktop or
Cursor do not expose token counts, so the dashboard shows **not reported**.

## Keys and the boundary

The proxy checks only what goes through it, so remove any direct connection from
the agent to the real servers.

The proxy holds no key of its own. To keep an API key away from the agent too, let
the gateway hold it, and list the gateway as one of the proxy's servers:

```json
{ "servers": { "ops": { "url": "http://127.0.0.1:8080/mcp",
                        "headers": { "Authorization": "Bearer ${GATEWAY_VIRTUAL_KEY}" } } } }
```

The proxy runs the checks; the gateway adds the real credential and makes the call
([behind the MCP proxy](gateway-deployment.md#behind-the-mcp-proxy)). An example
route file is `deploy/routes.credentials.example.json`. The separation holds only
if the agent cannot read the gateway's secrets or the proxy's config. This path is
tested with the real `agent-gateway gateway` process started from a route file.

## Tested with

This project's tests, the official Python MCP SDK client (over stdio, over HTTP,
and through `mcp-connect`), and Claude Code in the [demo](../demo/README.md) (a
real Postgres MCP server on test databases). It has not been run with Claude
Desktop or Cursor.

**Next:** [Gateway deployment](gateway-deployment.md): keep the real keys away from the agent.
