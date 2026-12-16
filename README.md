# Agent Action Gateway

[![CI](https://github.com/GreyyDaze/agent-action-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/GreyyDaze/agent-action-gateway/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agent-action-gateway)](https://pypi.org/project/agent-action-gateway/)
[![Docker](https://img.shields.io/badge/docker-ghcr.io-2496ED?logo=docker&logoColor=white)](https://github.com/users/GreyyDaze/packages/container/package/agent-action-gateway)

**Let AI agents change real systems safely. You control what they can do, and
you can prove what they did.**

https://github.com/user-attachments/assets/95ca66ca-6e27-4a9a-8ce5-13cbe748f931

_Demo (2 min 39 sec). Also on [Jumpshare](https://jumpshare.com/share/0efWjRqlmH2PSqu3apdk)._

## 1. Overview

AI agents call tools that change real systems: they delete tables, deploy code,
restart services. Called directly, there is **no control** (a wrong or
prompt-injected agent still acts) and **no proof** (no record of what it tried,
what ran, and what was refused).

This package puts a **checkpoint** between the agent and those tools. The agent
decides what to do. The checkpoint decides if it runs, and records that decision.

## 2. Key features

| | Problem | What the checkpoint does |
|---|---|---|
| **Control** | A risky action runs unseen | It waits until a person approves **that exact action**. The approval works once. |
| | The agent acts in the wrong environment | A `prod` tool is refused from a `dev` or `staging` session. |
| | A retry repeats the action | An action that already ran, with the same arguments, is not run again, also after a crash. |
| | The agent loops or runs too long | Limits on steps and time stop the run. A cost limit counts the cost that is reported. |
| | The agent holds the real API key | With the gateway, the agent never receives it. |
| **Prove** | No record of what happened | The checkpoint records its decisions, with recognised secrets hidden. A dashboard shows them, and is where a person approves, settles held actions and accepts changed tools. |
| | A reviewer approves without seeing why | An approval carries what the agent read through the library or proxy before asking, frozen with SHA-256, apart from the agent's own words. |
| | A new version may be less safe | A release gate compares its answers on your cases with a saved baseline and fails on a clear drop. |

Smaller features (stop and ask for a missing value, risk decided per call for
tools like `execute_sql`, tool pinning, the bypass scanner) are explained in the
[SDK guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/sdk.md), the [gateway guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md) and the
[evaluation guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/evaluation.md).

## 3. Technology stack

- **Python 3.11+, standard library only.** No required dependencies in a safety tool.
- **SQLite** by default, **PostgreSQL** optional: approvals and records survive a
  crash. The PostgreSQL tests need a database and do not run in CI.
- **MCP** (stdio and Streamable HTTP) and **HTTP**, written without an SDK (why: section 8).
- **pytest, ruff, mypy** in CI on Python 3.11 to 3.13.

## 4. Core concepts

- **Risk class:** `read`, `write` or `destructive`. Anything undeclared is
  destructive. Everything except `read` needs an approval. The MCP proxy also
  treats a tool as `read` when its server marks it read-only (turn this off with
  `"trust_hints": false`). A library tool can opt out with
  `requires_approval=False`.
- **Exact approval:** bound to the action and its arguments, used once, expires
  after 15 minutes.
- **Waiting for approval vs held:** an action *waiting for approval* was blocked
  and has not run; a person approves or denies it. A *held* action was approved
  and sent, then got no answer (a timeout), so nobody knows if it happened. It is
  not run again until a person checks the real system and settles it.
- **Collected evidence:** the read results the agent got through the checkpoint
  before asking are frozen onto the approval, not written by the model. It is a
  copy of what the tools returned, not proof that it is true
  ([details and limits](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/sdk.md#evidence-for-the-reviewer)).
- **Effect claim:** recorded *before* the action runs, keyed on what the action
  is. A retry finds it and does not act again. The proxy returns a copy of the
  first result (up to 16 KB); the library answers `DEDUPLICATED` without it. A
  claim does not expire ([details](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/receipt-guarantees.md)).
- **Pinning:** the MCP proxy saves each tool's definition; a changed tool is
  hidden until a person accepts it, and the dashboard shows what changed.
- **Virtual key:** the gateway holds the real key; the agent gets a key that only
  works for its allowed routes.

## 5. Architecture

How it works, in four steps:

1. **The agent asks.** A tool call goes to the checkpoint (the library in
   Python, or the MCP proxy). This protects you when the agent has no other way to
   your tools, the real keys or the records, which your deployment has to ensure.
2. **The checkpoint checks.** Limits, environment, and for anything that is not
   a read, an approval from a person for that exact call.
3. **It runs once.** The action is claimed before it runs, so a retry after a
   crash does not run it again. With the gateway, the real key is added there and
   the agent does not receive it.
4. **Decisions are recorded.** A person sees them in the dashboard, approves calls,
   settles actions with no clear result, and accepts changed tools.

```mermaid
flowchart LR
    A["1. Your agent<br/>asks to run a tool"] --> C

    subgraph C["2. Checkpoint: library or MCP proxy"]
        direction TB
        K["Check limits<br/>and environment"] --> AP{"Not a read:<br/>approved by<br/>a person?"}
    end

    AP -->|no: blocked<br/>until approved| P
    AP -->|yes| O["3. Run once<br/>(claimed first)"]
    O --> T[Your tools /<br/>MCP servers]
    O --> G["Gateway<br/>adds the real key"]
    G --> API[Real APIs]

    C --> R[("4. Records<br/>secrets hidden")]
    O --> R
    R --> P["Person<br/>dashboard"]
    P -->|approves; agent<br/>tries again| A
```

<details>
<summary><b>Show every part and step</b></summary>

```mermaid
flowchart TD
    subgraph AG["Agent side"]
        A["Your agent<br/>(proposes an action)"]
    end

    subgraph CP["Checkpoint"]
        LIB["Library: session() / ctx.tool<br/>(Python functions)"]
        PX["MCP proxy<br/>(stdio, or HTTP with a token)"]
        PIN{"0. Tool definition<br/>same as pinned?"}
        S1["1. Decide the risk<br/>read / write / destructive<br/>(undeclared = destructive)"]
        S2{"2. Within limits?<br/>steps, time, cost, loops"}
        S3{"3. Right environment?"}
        S4{"4. Not a read:<br/>exact approval?<br/>(same action and arguments,<br/>unused, under 15 min)"}
        S5{"5. Claim the effect:<br/>claimed before?"}
        RUN["6. Run it, with the intent key"]
        OUT{"Result?"}
    end

    subgraph TL["Your systems"]
        T["Your tools / MCP servers"]
        GW["Gateway<br/>virtual key in, real key out;<br/>routes, environment, allowed hosts"]
        API["Real APIs"]
    end

    subgraph ST["Records (SQLite or PostgreSQL)"]
        APR[("Approvals")]
        RCP[("Receipts<br/>pending / done / failed / resolved")]
        TR[("Run records<br/>secrets hidden")]
        PN[("Pinned tools")]
    end

    subgraph HU["Person"]
        D["Dashboard<br/>approve or deny, settle held actions,<br/>accept changed tools, see runs<br/>(settle and accept also by CLI)"]
    end

    A -->|Python call| LIB
    A -->|MCP call| PX
    PX --> PIN
    PIN -->|changed: hidden until accepted| PN
    PIN -->|same| S1
    LIB --> S1
    S1 --> S2
    S2 -->|no| BLK["Blocked, with the reason"]
    S2 -->|yes| S3
    S3 -->|no| BLK
    S3 -->|yes| S4
    S4 -->|no| REQ["Blocked: needs approval<br/>(the proxy creates the request;<br/>with the library, your code does)"]
    REQ --> APR
    S4 -->|yes, now used up| S5
    S5 -->|done before| PREV["Not run again<br/>(the proxy returns the first result)"]
    S5 -->|pending: may have landed| HELD["Held: not run again"]
    S5 -->|new, or failed before| RUN
    RUN --> T
    RUN --> GW
    GW --> API
    RUN --> OUT
    OUT -->|ok| OK["Mark done, return the result"]
    OUT -->|clear error| FAIL["Mark failed<br/>(safe to try again)"]
    OUT -->|timeout, 5xx or no answer| HELD

    OK --> RCP
    FAIL --> RCP
    HELD --> RCP
    BLK --> TR
    REQ --> TR
    RUN -.->|decision recorded before it runs| TR

    APR --> D
    RCP --> D
    TR --> D
    PN --> D
    D -->|approve| APR
    D -->|settle: landed or not| RCP
    D -->|accept| PN
    REQ -.->|agent retries after approval| A
```

</details>

Your agent can connect in three ways:

| Way | Use it when your agent calls | Checks | Guide |
|---|---|---|---|
| **Library** (`session()`) | Python functions | everything in section 6 | [SDK guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/sdk.md#sessions) |
| **MCP proxy** (`agent-gateway mcp-proxy`) | MCP tools, started as a command or reached by URL (`--http`) | everything in section 6, plus pinning | [MCP proxy guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/mcp-proxy.md) |
| **Gateway** (`agent-gateway gateway`) | HTTP APIs, key kept from the agent | routes, caller keys, environment, and allowed hosts (with a `credentials` block); **no approval**, limits or effect claim | [gateway guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md) |

For approval, limits, once-only *and* key custody, put the gateway behind the proxy
([how](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md#behind-the-mcp-proxy)). Package layout:
[architecture](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/architecture.md).

## 6. Execution flow

A library or proxy call goes through `enforce()` in the order below, after the
required inputs are checked (in `ctx.run` for the library, on each call in the
proxy). Nothing reaches the tool until the checks pass. Reads need no approval
and are not claimed.

```mermaid
flowchart TD
    I{"Required inputs given?"} -->|no| Q[Stop and ask]
    I -->|yes| K["Decide the risk<br/>(undeclared = destructive)"]
    K --> L{"Within limits?"}
    L -->|yes| E{"Right environment?"}
    E -->|yes| P{"Not a read: exact approval?"}
    P -->|"read, or yes"| O{"Claimed before?<br/>(not for reads)"}
    O -->|no, or failed before| R[Run it]
    O -->|done| D[Do not run it again]
    O -->|pending| H[Held until a person settles it]
    R -->|timeout or no answer| H
    L -->|no| B[Block, with the reason]
    E -->|no| B
    P -->|no| A[Block until approved]
    R --> REC[(Record)]
    H --> REC
    B --> REC
    A --> REC
```

**When something goes wrong:**

- **Unknown result** (a timeout, a dropped connection, a 5xx, a crash mid-call):
  the action may have happened, so it is held and not run again. Check the real
  system, then settle it with `agent-gateway receipts`.
- **Failed** (a refused connection, a 4xx, any error not recognised as unknown):
  it may be tried again, with the same intent key. Your tool can raise
  `OutcomeUnknown` to have it held instead.
- **Through the MCP proxy:** a few rules differ
  ([which failures may be retried](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/receipt-guarantees.md#which-failures-may-be-retried)).
- **Dead MCP server:** restarted (at most 3 times a minute), tools re-checked
  against the pins. A broken config edit keeps the last good config.

The approval loop and the held path, step by step:
[architecture](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/architecture.md#the-approval-loop-step-by-step).

## 7. Implementation

| Feature | Main files |
|---|---|
| Check pipeline | `engine/enforcement.py` |
| Sessions, wrapped tools, stop-and-ask | `runtime/session.py` |
| Approvals, limits | `policy/locks.py`, `policy/fuses.py` |
| Collected evidence | `runtime/session.py`, `policy/locks.py` |
| Effect claims | `audit/receipts.py`, `policy/fingerprint.py` |
| MCP proxy, per-call risk | `integrations/mcp_proxy.py`, `guards/sql.py` |
| Tool pinning | `storage/tool_pins.py` |
| Gateway, key custody | `integrations/gateway.py`, `credential/` |
| Records (SQLite, PostgreSQL) | `storage/traces.py`, `storage/postgres.py` |
| Redaction | `guards/redaction.py` |
| Dashboard | `observability/dashboard/` |
| Release gate | `eval/gate.py`, `gate_cli.py` |
| Bypass scanner | `observability/wiring.py` |

## 8. Technical decisions

| Decision | Why | Trade-off |
|---|---|---|
| Unknown means destructive | a forgotten tool must not run freely | new tools need a rule or an approval |
| Approval used once, for exact arguments | it cannot be reused for another action | a retry after a failure needs a new approval |
| Claim the effect before running | catches a repeat after a crash | needs a store that survives restarts |
| Hold an unclear result instead of retrying | running an action twice can do damage | a person must check and settle it |
| Evidence collected by the checkpoint, not written by the model | a reviewer need not rely on the agent's account | only the newest 10 reads, which may not all relate to the action |
| No secret search in the text of call arguments | the approver sees what will run | a password typed into SQL or a command is stored and shown |
| A proxy instead of changing MCP servers | works with servers you do not control | calls that skip the proxy are not checked |
| Keys in a separate gateway | an agent cannot leak a key it never had | one more service to run |
| Approval only in the library and the proxy | one place that asks and checks | the gateway on its own forwards every allowed call |
| MCP written without the SDK | no dependencies, full control in a security proxy; checked by hand with the official SDK client | we follow MCP spec changes ourselves |
| Built-in release gate, not promptfoo or DeepEval | no dependency; `gate online` scores the runs the checkpoint recorded | fewer features than those tools |

## 9. Limits and future work

- It checks actions, not reasoning, and cannot detect a guessed value.
- Only calls through the checkpoint are checked. An agent with a terminal can go
  around it unless it runs with no keys and no direct route to your systems
  ([setups](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md#choosing-a-setup)).
- It judges what is in the call. It cannot see what your tool does inside (for
  example, a database function that deletes rows).
- "Once" is per action and arguments, with no expiry: to do the same thing again
  on purpose, include something that tells the two apart. After a crash, finding
  out what happened needs a person or a lookup from the provider.
- Run records hold decisions, including a repeat that was not run and a gateway
  caller refused for its key. A read's arguments and result are not recorded.
  "Completed" means allowed; the outcome of a write is on its receipt. A tool
  that reports a failure as ordinary text, without marking it as an error (some
  database servers do for failed SQL), is recorded as `done`.
- Secrets are hidden when recognised (names such as `password` or `token`, and
  common key formats). In tool answers and model text, a secret written next to
  its name is hidden too; in call arguments it is not, so a person sees what they
  approve. Other text is stored as it is.
- Limits last as long as the session. Once one is reached, every later call is
  refused. For the proxy that means until a restart (default: 500 steps, 1 hour,
  no cost limit).
- Evidence on an approval is the newest 10 reads that went through, not only the
  ones about this action. Reads made with an agent's own tools are not seen. There
  is no screen recording.
- Usage (tokens, cost) shows only if the agent reports it.
- Not independently audited. ([full list](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md#known-limitations))

**Future work:**

- **Verified approvers:** names are typed today. Sign-in through your own
  identity provider would tie each approval to a real person.
- **Named agents on a shared proxy:** agents on one proxy share a budget, a list of
  reads and the approvals today. Naming each agent would separate them (until
  then, run one proxy per agent). An agent would still be told apart only by its
  token ([details](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/sdk.md#planned-named-agents)).
- **Evidence about this action only:** keep the reads since the previous approval.
  It narrows the list but cannot be exact, because the gateway cannot tell which
  read led to which action.
- **More clients tested** (Claude Desktop, Cursor), **usage hooks for more
  agents**, and an independent security review.

## 10. Testing

- About 800 automated tests, plus lint and type checks, in CI.
- `make proof`: 1,000 attempts at one action, every one crashed on purpose, cause
  **1** side effect. Approval tests check that a missing, expired, used or changed
  approval is refused.
- Run with Claude Code in the [demo](https://github.com/GreyyDaze/agent-action-gateway/blob/main/demo/README.md): the MCP proxy, a real
  Postgres MCP server and the gateway, on test databases. Not yet run with
  Claude Desktop or Cursor. PostgreSQL tests need a test database.

## 11. Setup

There is no hosted version. Everything runs on your machines, and nothing is sent to us.

| Part | How it runs |
|---|---|
| Library | inside your agent's Python code; no server |
| MCP proxy | started by your MCP client (stdio), or as a service you run (`--http`) |
| Gateway | a server you run; it holds the real keys |
| Dashboard | a local web page (127.0.0.1); to share it, put it behind your own sign-in |

```bash
pip install agent-action-gateway
```

Or the Docker image (amd64 and arm64): `docker pull ghcr.io/greyydaze/agent-action-gateway:0.4.0`.

**Use the library.** Wrap a tool and give the agent the wrapped version:

~~~python
from agent_action_gateway import session

def drop_table(table: str, intent_key: str = "") -> dict:
    # Your real code. Pass `intent_key` to your provider as an idempotency key.
    return {"dropped": table}

with session(environment="prod") as ctx:
    drop = ctx.tool(drop_table, action="db.drop_table", risk="destructive")

    drop(table="users")                       # blocked: needs approval

    approval = ctx.request_approval("db.drop_table", {"table": "users"})
    ctx.approve(approval.approval_id, "on-call engineer")
    drop(table="orders", approval_id=approval.approval_id)  # blocked: approval was for "users"
    drop(table="users", approval_id=approval.approval_id)   # allowed, and only once
~~~

Your agent is any function that takes the task and the tools:

~~~python
result = ctx.run(agent, task, tools={"drop_table": drop})
result["status"]   # "blocked" if any action was refused
~~~

More: [SDK guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/sdk.md).

**Commands:**

| To | Run |
|---|---|
| check MCP tool calls | `agent-gateway mcp-proxy --config servers.json` |
| run the proxy as its own service | `agent-gateway mcp-proxy --config servers.json --http` |
| run the key-holding gateway (no approval step) | `agent-gateway gateway --config routes.json --db gateway.db` |
| approve, settle held actions, accept tools, see runs | `agent-gateway dashboard` |
| settle actions held with an unknown outcome | `agent-gateway receipts list` |
| find calls that skip the checkpoint | `agent-gateway check --app your_agent.py` (`--format json` for CI) |
| test a new agent version | `agent-gateway gate check --cases your-cases.json ...` ([guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/evaluation.md)) |
| show Claude Code's tokens and cost | add [`report_usage.mjs`](https://github.com/GreyyDaze/agent-action-gateway/blob/main/integrations/claude-code/report_usage.mjs) (in the repository, not the pip package) as a `Stop` hook; set `AGENT_GATEWAY_USAGE_URL` and `AGENT_GATEWAY_PROXY_TOKEN` |

Secrets come from environment variables (upstream keys can also come from
`file:` paths): the upstream keys named in the route file, the master key (the variable named by `master_key_env` in the route file),
`AGENT_GATEWAY_DASHBOARD_TOKEN`,
`AGENT_GATEWAY_PROXY_TOKEN` (proxy over HTTP), and `${NAME}`
in the proxy config. Run the gateway and the proxy where the agent cannot read
their keys, config or approvals (separate user, container or host).
[`deploy/`](https://github.com/GreyyDaze/agent-action-gateway/tree/main/deploy/) has a Compose setup for each, and `agent-gateway
verify-boundary` checks it from the agent's side; see the
[gateway guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md).

Develop: `pip install -e ".[dev]"`, then `make verify` and `make proof`.

## Documentation

| Guide | Read it for |
|---|---|
| [SDK guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/sdk.md) | the library, approvals, limits, stop-and-ask, records and the dashboard |
| [MCP proxy guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/mcp-proxy.md) | connecting servers, rules, per-call risk, pinning, HTTP mode |
| [Gateway guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/gateway-deployment.md) | holding keys, deployment setups, checking your deployment, known limitations |
| [Receipt guarantees](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/receipt-guarantees.md) | exactly what "once only" means |
| [Evaluation guide](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/evaluation.md) | the release gate, `gate online`, `path`, `wall` |
| [Architecture](https://github.com/GreyyDaze/agent-action-gateway/blob/main/docs/architecture.md) | how the package is organized |
| [`deploy/`](https://github.com/GreyyDaze/agent-action-gateway/tree/main/deploy/) | Docker Compose for the gateway and the proxy, Kubernetes and systemd examples |

## License

MIT
