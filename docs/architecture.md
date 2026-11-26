# Architecture

How one action flows through the system, then how the package is organized,
what the checks cost, and how to configure and test it.

## Contents

- [How it works](#how-it-works)
  - [The approval loop, step by step](#the-approval-loop-step-by-step)
- [Layers](#layers)
- [Package map](#package-map)
- [What the checks cost](#what-the-checks-cost)
- [Configuration](#configuration)
- [Testing](#testing)

## How it works

One picture of the whole system: every part, and every step an action takes.
The numbers are the order of the checks. The picture holds when your deployment
lets the agent reach only the checkpoint, not your tools, the real keys or the
records.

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
        GW["Gateway<br/>virtual key in, real key out;<br/>routes; hosts and private-address<br/>check with a credentials block"]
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

What each part does:

| Part | Job |
|---|---|
| **Agent** | proposes actions. In a separated deployment it holds no real key and cannot write approvals or records. |
| **Library** | wraps your Python tools; each call goes through the checks. |
| **MCP proxy** | sits between the agent and MCP servers; pins tool definitions, then runs the same checks. |
| **Checks 1 to 5** | one code path, `engine.enforce()`, used by both the library and the proxy; the session then runs the call (6). |
| **Gateway** | holds the real API key. The agent gets a virtual key that works only for its routes. It has no approval step. |
| **Records** | approvals (with their frozen evidence), receipts (the claim made *before* running), run records, and pinned tools. Recognised secrets are hidden. |
| **Person** | approves or denies in the dashboard. Settling a held action and accepting a changed tool also work from the CLI. Only a person can do any of these. |

Used **directly** (agent → gateway, no proxy), the gateway and its `/mcp`
endpoint check routes, caller keys, environment, and hosts (with a `credentials`
block), but ask for no
approval and apply no limits or effect claim. For those, put it behind the proxy.

### The approval loop, step by step

```mermaid
sequenceDiagram
    participant Agent
    participant CP as Checkpoint (library or proxy)
    participant Store as Records
    participant Person as Person (dashboard)
    participant Tool as Tool or gateway

    Agent->>CP: delete_branch(name="old")
    CP->>CP: 1-3. risk destructive, limits ok, environment ok
    CP->>Store: 4. no approval: save a request for this exact call (proxy, or your code)
    CP-->>Agent: blocked, approval id A1
    Person->>Store: read the request (action, arguments, risk, run)
    Person->>Store: approve A1
    Agent->>CP: same call again, with A1
    CP->>Store: 4. A1 matches the exact arguments: use it up
    CP->>Store: 5. claim the effect (receipt pending)
    CP->>Store: record the decision
    CP->>Tool: 6. run, with the intent key
    alt ok
        Tool-->>CP: result
        CP->>Store: receipt done
        CP-->>Agent: allowed, with the result
    else timeout or no answer
        CP->>Store: receipt stays pending (held)
        CP-->>Agent: error; a retry is refused, not run twice
        Person->>Store: check the real system, settle: landed or not
    end
```

## Layers

Dependencies mostly point **downward**. The exceptions: `storage/` imports
redaction (`guards/`) and record types (`runtime/`); `audit/` imports effect
fingerprints (`policy/`); `audit/`, `engine/` and `runtime/` import the provider
interface (`integrations/adapters/`).

```mermaid
flowchart TD
    A["cli · integrations · observability<br/>(the ways in: CLI, HTTP gateway, MCP, dashboard)"]
    B["engine · runtime<br/>(the one enforcement pipeline, sessions)"]
    C["policy · guards · credential<br/>(pure rules, redaction, key custody)"]
    D["audit · storage<br/>(receipts, records, SQLite/PostgreSQL)"]
    A --> B --> C --> D
```

| Layer | Rule |
|---|---|
| `policy/` | decision logic. One exception holds state: `locks.py` keeps the approval store (SQLite) |
| `engine/` | the checking pipeline; the library and the MCP proxy call it |
| `credential/` | upstream key custody for the gateway (the proxy and the judge handle their own tokens) |
| `storage/` | persistence; imports only redaction and record types from above |

## Package map

| Package | Job |
|---|---|
| `policy/` | rules: risk, approval, limits, stop-and-ask, effect fingerprints |
| `engine/` | `enforce()`, the checking pipeline |
| `guards/` | redaction, capture policy, run status, the SQL read check, requests that follow no redirect |
| `runtime/` | `session()`, records, lower-level dispatch helpers |
| `credential/` | placeholder vault, secret resolvers, outbound host checks |
| `integrations/` | MCP proxy (stdio, or HTTP with `mcp-connect`), HTTP gateway, route-based MCP server, provider interface |
| `audit/` | receipts, failure grouping, case promotion |
| `eval/` | cases, judges, verdicts, release gate, run sampling, path scoring |
| `storage/` | SQLite and PostgreSQL persistence, including the pinned tool definitions |
| `observability/` | the dashboard (`dashboard/`: one file per page, with Bootstrap, the theme and the refresh script in `static/`) and bypass detection |
| `proofs/` | verification suites about this library, and their test doubles |

## What the checks cost

Measured with `python benchmarks/overhead.py` on an Apple M1, Python 3.12, SQLite
on the local disk, with tools that do no work, so these are the cost of the checks
alone (median of 400 calls; run it yourself, the numbers move from run to run and
roughly double on a busy machine, so the ranges below span both):

| Call | Without the checks | With the checks |
|---|---|---|
| Library, read tool | under 0.01 ms | about 3 to 7 ms |
| Library, destructive tool, approved (claim, receipt, record) | under 0.01 ms | about 13 to 20 ms |
| MCP proxy, read tool | about 0.04 ms (straight to the server) | about 3 to 7 ms |
| MCP proxy, destructive tool, approved | about 0.04 ms | about 13 to 18 ms |

Keeping a read result for [automatic evidence](sdk.md#collected-automatically)
(one JSON encoding and one SHA-256, in memory) did not change these numbers.

Nearly all of it is SQLite writes (the trace, the receipt, the approval). A real
tool call (a network request, a database query) is usually far slower than this,
and a PostgreSQL store will have its own cost. Reads are cheap; the extra time is
for actions that change something.

## Configuration

The repository has **example** configuration (`deploy/`, `demo/config/`). The
installed package ships none of it, only the example evaluation cases. You write your own in your project (your hosts, keys, risks and
limits) and the gateway reads it. No live policy lives in this repository.

## Testing

| Command | Runs |
|---|---|
| `make verify` | lint, type check, full test suite |
| `make test-unit` | every test file not listed as integration, evals or live; this includes tests that use SQLite files, local servers and subprocesses |
| `make test-integration` | database, socket and server tests |
| `make test-evals` | evaluation suites |
| `make proof` | every guarantee suite, with the numbers the README quotes |
| `make mutation` | mutation testing of the safety code (nightly) |

Test lanes are assigned in `tests/conftest.py`. Mutation testing (`mutmut`)
changes the safety code (`policy/`, `engine/`, `audit/`, `credential/`,
`guards/`) and reports any change no test noticed, which coverage cannot show.
It is a development tool only; the package itself has no dependencies.

**Next:** [Demo](../demo/README.md): a real agent using the proxy and the gateway.
