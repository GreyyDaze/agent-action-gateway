# SDK Guide

The SDK is how your agent gets its tools. Your application still owns the
agent, its model and its loop; the SDK decides what each tool call may do, and
records what happened.

The guide goes from the library (sessions, the checks, their results) to the
other ways in (the MCP proxy and the gateway's MCP tools), then to records, the
dashboard and the limits.

## Contents

- [Sessions](#sessions)
  - [Open a session and wrap tools](#open-a-session-and-wrap-tools)
  - [Session API](#session-api)
  - [ctx.tool options](#ctxtool-options)
- [What every call goes through](#what-every-call-goes-through)
- [Control](#control)
  - [Stop and ask](#stop-and-ask)
  - [Limits](#limits)
  - [Environments](#environments)
  - [Approvals](#approvals)
  - [Doing an effect once](#doing-an-effect-once)
  - [Custom action providers](#custom-action-providers)
  - [Retrying](#retrying)
- [Results](#results)
  - [A guarded call](#a-guarded-call)
  - [A run](#a-run)
- [Other ways in](#other-ways-in)
  - [MCP proxy](#mcp-proxy)
  - [Gateway routes as MCP tools](#gateway-routes-as-mcp-tools)
- [Recording](#recording)
  - [What is recorded](#what-is-recorded)
  - [Keeping the store small](#keeping-the-store-small)
- [Storage and dashboard](#storage-and-dashboard)
  - [Storage](#storage)
  - [Dashboard](#dashboard)
- [Limits of the SDK](#limits-of-the-sdk)
- [Planned: named agents](#planned-named-agents)

## Sessions

### Open a session and wrap tools

Every guarded tool comes from a session. The agent receives the wrapped
function, never the raw one, so it cannot route around the checks.

```python
from agent_action_gateway import session

with session(environment="prod") as ctx:
    drop = ctx.tool(drop_table, action="db.drop_table", risk="destructive")
    query = ctx.tool(run_query, action="db.query", risk="read")
    result = ctx.run(agent, task, tools={"drop_table": drop, "query": query})
```

### Session API

| Method | Purpose |
|---|---|
| `session(store=..., environment=..., limits=..., run_id=..., batch=..., auto_evidence=..., evidence_stale_after=...)` | open a session; every argument has a safe default |
| `ctx.tool(fn, action=..., risk=...)` | wrap a function so every call is checked |
| `ctx.run(agent, task, tools=..., required_inputs=...)` | run an agent with the guarded tools it may use |
| `ctx.request_approval(action, arguments, auto_evidence=...)` | create an approval bound to those exact arguments, with [evidence](#evidence-for-the-reviewer) |
| `ctx.approve(id, approver)` / `ctx.deny(id, approver)` | decide a pending approval |
| `ctx.pending_approvals()` | list approvals waiting on a person |
| `ctx.retrying(tool, attempts=...)` | retry transient failures, never refusals |
| `ctx.record_model_exchange(...)` | record a prompt and completion against the run |

### `ctx.tool` options

| Option | Default | Meaning |
|---|---|---|
| `action` | required | the action's name, used in approvals and records |
| `risk` | `"destructive"` | `"read"` needs no approval; anything else does. `requires_approval=True` or `False` overrides that |
| `target_environment` | none | where the tool acts: `dev`, `staging` or `prod` |
| `required_fields` | `()` | fields the tool's result must contain; a result without them is reported, not trusted |
| `estimated_cost_usd` | `0.0` | counted against the cost limit |
| `effect_scope` | `""` | keeps identical actions of different tenants apart |
| `identity_fields` | all arguments | the arguments that define "the same effect" |
| `untrusted_output` | `False` | a read tool whose results hold outside content (email, web pages, tickets); its [collected evidence](#collected-automatically) is marked untrusted |

## What every call goes through

The checks run in this order. Steps 1 to 4 never call your function, so a
refusal there means no side effect at all.

```mermaid
flowchart LR
    R[1. Risk class] --> B[2. Limits] --> E[3. Environment] --> A[4. Approval]
    A --> C[5. Claim the effect] --> T[6. Record the decision] --> D[7. Call your function] --> V[8. Check the result]
```

| Check | When it fails |
|---|---|
| Action has no declared risk | treated as destructive |
| Limit reached, or the same call repeated with no progress | stopped before the action is sent |
| Different environment | blocked |
| Destructive action without a valid approval (missing, expired, used, or for other arguments) | blocked |
| Limits marked unavailable (you call `ctx.fuse.mark_unavailable()`, for example when your shared limit service is down) | writes blocked; up to 10 reads continue; run status `degraded` |
| Effect already applied | `DEDUPLICATED`; your function is not called again |
| An earlier attempt's outcome is unknown | blocked until it is resolved |
| Empty result, with `required_fields` or `high_stakes` and no cross-check | reported as `blocked` (`CROSS_CHECK`) |
| Empty result, with a cross-check configured | checked against a second source, then reported as `blocked` (`ASK`, or `BLOCK` in batch mode) |
| Non-empty result missing a `required_fields` entry | reported as `blocked` (`REPORT_PARTIAL`; `ASK` or `BLOCK` with `high_stakes`) with the `missing` fields; your function has already run |

## Control

Stop and ask applies before a run. Limits, environments, approvals and once-only
apply to each call, in that order.

### Stop and ask

Name the inputs a task cannot proceed without, with `None` for each one still
unknown. If any is missing, the agent is not called:

```python
result = ctx.run(agent, task, tools=tools, required_inputs={"deployment_id": None})
```

```mermaid
flowchart TD
    S[Required input missing] --> B{Batch mode?}
    B -->|yes, nobody can answer| X[blocked]
    B -->|no| Q{Asked fewer than 2 times?}
    Q -->|yes| A[needs_clarification:<br/>ask a person, once per turn]
    Q -->|no| C[run proceeds, with a caveat<br/>recorded and returned]
```

| `ctx.run(...)` option | Meaning |
|---|---|
| `required_inputs={"name": value}` | `None` or `""` counts as missing |
| `new_turn=True` | the person has replied; a new question is allowed |
| `batch=True` | nobody can answer, so a missing input blocks |

The count of questions is saved under the session's `run_id`, so it survives
across turns and processes. Open each turn with the same `run_id`.

### Limits

| Limit | Default | Applies to |
|---|---|---|
| Steps | 50 | guarded calls per run |
| Time | 600 seconds | the whole run. On Unix, in the main thread, an agent that runs over is interrupted; elsewhere the run is reported `blocked` once the agent returns |
| Cost | $2.00 | model and tool cost reported to the session |
| Repeats | 3 | the same action with the same arguments and no progress |

```python
from agent_action_gateway import FuseLimits, session

with session(limits=FuseLimits(max_steps=20, max_wall_seconds=120, max_dollars=0.50)) as ctx:
    ...
```

Cost counts only what is reported (`estimated_cost_usd`,
`record_model_exchange(cost_usd=...)`). Once any limit is reached, including the
repeat limit, every later call in that session is refused. A run whose budget is
already spent does not start.

### Environments

A session is `dev`, `staging` or `prod` (default `dev`). A tool that declares
`target_environment="prod"` cannot be called from a `staging` session.

### Approvals

```python
approval = ctx.request_approval("db.drop_table", {"table": "users"})
ctx.approve(approval.approval_id, "on-call engineer")

drop(table="orders", approval_id=approval.approval_id)  # blocked: approval was for "users"
drop(table="users", approval_id=approval.approval_id)   # allowed
```

| Property | Behaviour |
|---|---|
| Bound to arguments | a different payload is refused |
| Expires | after 15 minutes by default |
| Single use | a second call with the same approval is refused |

Two states are easy to mix up:

| State | What happened | Where it shows | What a person does |
|---|---|---|---|
| **Waiting for approval** | the action was blocked and has not run | dashboard: Approvals waiting | approves or denies it |
| **Held** | the action was approved and sent, then got no clear answer (a timeout, a 5xx, a crash), so nobody knows if it happened | dashboard: Held actions; `agent-gateway receipts list` | checks the real system, then marks it happened or not ([details](#doing-an-effect-once)) |

#### Evidence for the reviewer

An approval carries two kinds of context, each shown under its own name:

| Kind | Who supplies it | Can the model write it? |
|---|---|---|
| **Collected by the checkpoint** | the library or proxy, from the read results it saw pass through | no |
| **Agent's claim** | the model's last message, from `record_model_exchange` | yes, so it is never shown as evidence |

Nobody attaches anything by hand. Each request gets different evidence, because
the agent read different things before asking.

##### Collected automatically

The session keeps a frozen copy of each read result in memory. When an approval is
asked for (by `ctx.request_approval`, or by the MCP proxy when it blocks a call),
the newest reads are stored with it. They are the tools' own output, which the
model cannot change.

```python
with session(environment="prod") as ctx:
    errors = ctx.tool(get_error_rate, action="metrics.errors", risk="read")
    logs = ctx.tool(get_logs, action="logs.read", risk="read")
    errors(service="checkout")
    logs(service="checkout", minutes=30)
    # The approval carries both results, frozen, with no extra code:
    ctx.request_approval("service.restart", {"service": "checkout"})
```

| What | Rule |
|---|---|
| Which calls | reads (`risk="read"`, and per-call reads in the proxy) that returned. A read that raised is not kept; writes and destructive calls never are. |
| How many | the newest 10 of the session, newest first. Older ones are counted as left out. The same read with the same result is kept once. |
| What is kept | the action and its arguments (secrets hidden), when it was read, the result's SHA-256 and size, and a copy when the result is at most 64 KB. Copies stop at 256 KB per approval; past that an item keeps its fingerprint only. |
| Fingerprint | of the result as returned: text as is, anything else as JSON with sorted keys. Secrets are hidden in the copy, so such a copy is not compared. |
| Stale | a read older than `evidence_stale_after` seconds (default 600) when the approval is asked for is marked **stale: check it again**. |
| Untrusted | a tool made with `untrusted_output=True` (in the proxy: listed in `untrusted_output`) is marked **untrusted content**: text from outside can carry instructions aimed at the agent. |
| Where it lives | in memory until an approval is asked for, then in that approval's record only. Reads that never reach an approval are not stored. |
| Off | `session(auto_evidence=False)`, or `request_approval(..., auto_evidence=False)` for one approval. In the proxy: `"auto_evidence": false`. |

##### What it proves, and what it does not

- It proves which data the tool returned to the agent before the action was asked
  for.
- It does not prove the data is true (a wrong monitoring number is copied
  faithfully) or that it is enough. The person decides.
- "Copy matches" catches a copy changed after the approval. It is not a
  tamper-proof seal: someone who can edit the database can change the copy and its
  fingerprint together.
- It shows the session's newest 10 reads, not only those about this action; each
  is labelled with its action and arguments. One MCP proxy is one session, so
  agents sharing a proxy share one list.
- Only reads through the library or the proxy are collected, not those of an
  agent's own file or shell tools. With no reads, there is no evidence.
- An age such as "read 3 min before the request" is measured at the request, not
  at the decision.
- Reads are lost if the process stops before an approval is asked for.
- There is no screen or browser recording. The run's timeline records each checked
  call in order, including repeats that were not run.
- The dashboard shows the evidence. `agent-gateway receipts list` does not, and
  `agent-gateway prune` does not remove it.

##### The agent's claim

This is the last completion given to `record_model_exchange` (secrets hidden, cut
at 4,000 characters). The dashboard shows it apart, as "model text, not
evidence". Without recorded model exchanges there is no claim; the proxy has none.

### Doing an effect once

Each destructive call gets an `intent_key`: a stable name for *what the action
is*, not which run attempted it. A retry after a crash, a second worker or a
repeated request gives the same key, and only the first call runs. A later attempt
(with its own approval) answers `decision: DEDUPLICATED`. A session keeps no copy
of the first result, so that answer carries none (only a reference given when a
held action was settled). The MCP proxy does return a copy.

#### What counts as the same effect

A claim does not expire. To repeat an action on purpose, add an argument that
tells the two apart, such as a release number or a request id. You can also
separate or narrow the key ([details](receipt-guarantees.md#what-the-same-effect-means)):

```python
# Two tenants must not suppress each other.
ctx.tool(write_config, action="config.write", effect_scope="tenant-a")

# Only these arguments define the effect; others may change between retries.
ctx.tool(open_ticket, action="ticket.open", identity_fields=("service", "title"))
```

#### Passing the key to your provider

A function with an `intent_key` parameter (or `**kwargs`) receives the key. Hand
it to your provider as its idempotency key:

```python
def drop_table(table: str, intent_key: str = "") -> dict:
    return db_admin.drop(table, idempotency_key=intent_key)
```

| Your function | Second call | Process dies in the middle of the call |
|---|---|---|
| accepts `intent_key` | not run | held; the provider can say whether it happened |
| does not | not run | held, left for a person |

#### When your function raises

What happens next depends on whether the action may have landed:

| Error | Meaning | Next attempt |
|---|---|---|
| a refused connection, a 4xx, an error in your own code | it did not happen | may run, with the same `intent_key` |
| a timeout, a reset or broken connection, a 5xx, Ctrl-C mid-call, or `OutcomeUnknown` | it may have happened | refused until settled |

Common timeout, connection and 5xx errors are recognised
([which failures](receipt-guarantees.md#which-failures-may-be-retried)). Raise
`OutcomeUnknown` yourself when you know the request went out but not what became
of it:

```python
from agent_action_gateway import OutcomeUnknown

def deploy(ref: str, intent_key: str = "") -> dict:
    try:
        return api.deploy(ref, idempotency_key=intent_key)
    except api.NoAnswer as exc:
        raise OutcomeUnknown("deploy was sent, no answer") from exc
```

#### Settling a held action

Check the real system first, then settle the action here or in the dashboard
([what each choice does](receipt-guarantees.md#by-a-person)):

```bash
agent-gateway receipts list --db data/runtime.db
agent-gateway receipts settle --db data/runtime.db --key KEY --done     # it happened
agent-gateway receipts settle --db data/runtime.db --key KEY --failed   # it did not
```

### Custom action providers

For actions that need their own recovery logic, implement `execute` and `find`, or
use `HttpExternalActionProvider` for an HTTP service
([provider interface](receipt-guarantees.md#provider-interface)).

### Retrying

Retrying is the easiest way to turn a limit into a suggestion, so `retrying()`
is asymmetric on purpose:

```python
status = ctx.retrying(ctx.tool(get_status, action="service.status", risk="read"), attempts=3)
```

| Outcome | Behaviour |
|---|---|
| Allowed, but a transient failure (`transient: true`, or a 5xx in the result) | retried up to `attempts` times (for a `ctx.tool` tool, at most the loop limit, 3 by default); the run goes on afterwards |
| **Blocked** | **never retried** |
| An error raised by your function | not retried; it reaches your code |

Retrying is for reads. A write or destructive call is not run again: its
approval was used by the first try, so a retry is refused. To try a write
again, ask for a new approval; if the first try landed, the call answers
`DEDUPLICATED` instead of acting twice.

## Results

### A guarded call

A refusal comes back as a dict rather than an exception, so the agent can read
what happened and adjust. An error raised by your own function is raised to the
caller as it is (see [Doing an effect once](#doing-an-effect-once) for what that means for a retry).

| Key | Meaning |
|---|---|
| `status` | `allowed` or `blocked` |
| `decision` | `ALLOW`, `APPROVAL`, `FUSE`, `ENVIRONMENT` or `DEDUPLICATED`; for a tool with a result check, `CONTINUE` (passed), `REPORT_PARTIAL`, `CROSS_CHECK`, `ASK` or `BLOCK` |
| `result` | your function's return value; `None` when refused; `{"provider_ref": ...}` for a repeat that answers `DEDUPLICATED` |
| `error` | why it was refused (not set by a result check) |
| `missing` | required fields the result did not contain |
| `needs_approval` | true when it was refused because no approval id was given |
| `risk` | the risk class applied (not set on a result-check answer) |

### A run

| Key | Meaning |
|---|---|
| `status` | `completed`, `degraded`, `blocked`, `failed` or `needs_clarification` |
| `output` | what the agent returned |
| `error` | why the run stopped, if it did |
| `missing_fields` | with `needs_clarification`: what to ask for |
| `caveat` | the run proceeded without a required input |
| `decisions`, `blocked_decisions` | how many calls were checked, and refused |
| `pending_approvals` | approvals waiting on a person |

A blocked call makes the whole run `blocked`, whatever the agent says.

## Other ways in

### MCP proxy

For agents that get their tools from MCP servers. The agent connects only to the
proxy, which runs every call through the same checks as the library:

```bash
agent-gateway mcp-proxy --config servers.json --db gateway.db
```

Setup, risk rules, approvals and HTTP mode are in the
[MCP proxy guide](mcp-proxy.md).

### Gateway routes as MCP tools

The gateway serves its routes as MCP tools at `/mcp`. On its own it checks only
routes, keys, environment, and hosts (with a `credentials` block), and asks for no
approval. For the full checks, put the
[MCP proxy](mcp-proxy.md#keys-and-the-boundary) in front.

To register the routes' tools with an MCP library you already use:

```python
from agent_action_gateway.integrations.mcp import MCPToolBridge, tool_definitions

bridge = MCPToolBridge.from_policy(store, policy)
tools = tool_definitions(policy)   # register these with your MCP library
result = bridge.call_tool("deploy", {"ref": "v2"})
```

## Recording

### What is recorded

| Record | Holds |
|---|---|
| Run record | each decision: the action, its risk class, and the reason for a refusal. A result check adds its outcome. Written before your function runs, so `completed` means allowed. |
| Receipt | each claimed write: arguments and state (`done`, `failed`, `pending`, `resolved`) |
| Approval | the action, arguments, who decided, and the evidence |
| Budget | how much of its limits the run used |

Not recorded: a read's arguments and result (unless it becomes evidence on an
approval), and an error your function raised (inside `ctx.run`, an error that ends
the run is recorded with its message).

Secrets are hidden before anything is written: values under names such as
`password`, `token`, `api_key`, `email` or `card`, and recognised tokens, keys,
emails and card numbers. An approval still matches the exact original arguments,
and a `provider` call's receipt keeps its `target`, because recovery needs it.

In what a tool or a model said (read copies, stored results, model exchanges and
run records' output), text is searched too:

| Found in text | Example |
|---|---|
| JSON, also JSON inside JSON | `{"password": "..."}` |
| a quoted value next to its name | `{'api_key': '...'}`, `password = '...'` |
| `NAME=value` with no spaces | `DB_PASSWORD=...`, `?access_token=...` |
| a line that is only `name: value` | `password: ...`, `Authorization: Basic ...` |
| the password in a URL | `postgres://user:...@host/db` |

Call arguments are not searched this way: a person approves them as written, and
a guess could hide part of a command. A secret with no name beside it (a table
column, a sentence), names and phone numbers in free text are stored as they are.

The SDK does not make your model call, so record it yourself to have it in the
audit:

```python
response = client.messages.create(model=..., messages=...)   # your own model call
ctx.record_model_exchange(
    prompt, response.content[0].text,
    tokens_in=response.usage.input_tokens,
    tokens_out=response.usage.output_tokens,
    cost_usd=0.012,   # optional: from your model's price
)
```

Without a report, the dashboard shows Model calls, Tokens and Cost as **not
reported**, not 0. An empty value means *not captured*, not *zero*. A reported
`cost_usd` counts against `max_dollars` and shows under Budget. Going over the
limit keeps the record and refuses the next checked call.

### Keeping the store small

```bash
agent-gateway prune --db data/runtime.db --older-than 30 --keep-latest 10 --dry-run
```

| Behaviour | Why |
|---|---|
| Discards prompt and completion text, keeps the row | the action, timing, cost and outcome stay as evidence |
| Marks rows `exchange_state=pruned` | "discarded" stays distinguishable from "never recorded" |
| Never touches receipts | they are the once-only guarantee |
| Does not remove approval evidence | the read results and the agent's claim stay with the approval |
| Never runs automatically, and refuses with no limit given | a silent retention policy is a silent deletion of evidence |

## Storage and dashboard

### Storage

| `--db` value | Backend | Use for |
|---|---|---|
| a file path | SQLite | one host |
| `postgresql://...` | PostgreSQL (`pip install 'agent-action-gateway[postgres]'`) | several hosts or gateway replicas |

Both run the same schema and migrations. `tests/test_backend_agreement.py`
runs the store checks on both and compares the answers; without
`AGENT_GATEWAY_TEST_POSTGRES` set, the PostgreSQL half skips visibly.

### Dashboard

```bash
agent-gateway dashboard --db data/runtime.db
```

Open the printed address with `?token=...` once. Point it at the database the
proxy or your sessions write to.

| Page | Shows | A person can |
|---|---|---|
| **Needs you** | approvals waiting (the call with secrets hidden, risk, environment, the run that asked, and their [evidence](#evidence-for-the-reviewer): what the gateway collected, and the agent's claim apart); held actions from every run, with who approved them and that evidence; MCP tools waiting, with what changed in their definition | approve once or deny; settle a held action ("it happened", with an optional reference, or "it did not happen"); accept a tool's new definition |
| **Runs** | the newest run by default (pick another in the sidebar, listed by time): why it stopped if it reached a limit, steps, blocked steps, receipts, model calls, tokens, cost; a timeline that names what happened, the tool and the time; receipts as the call, its outcome (**Done**, **Did not happen**, **Unknown**), who decided and when, with the full arguments and result under **Details**; limits and gate verdicts | read the evidence |
| **Approval history** | the newest 50 approvals given or denied, across runs (**Show all** lists every one): the call, risk, environment, run, decision, who, when, whether it was used, and a short summary of its evidence. **Open** shows one approval in full: the answer first, then the arguments, what came of it and the evidence | see who let what run |

On an approval, each read is one row (the call and how long before the request).
Stale reads, outside content and changed copies are counted above the list.
Opening a row shows the result, its size and its SHA-256 fingerprint.

Each decision asks for your name and a ticked box ("I checked ..."), and the
buttons stay grey until they are filled in. **Deny** needs the name only. After
a decision the page says what was saved; a refused one says what to do.

Names are typed, not verified: anyone with the dashboard token can type any
name. With more than one operator, put sign-in in front of it (below).

| Protection | Detail |
|---|---|
| Access token | from `AGENT_GATEWAY_DASHBOARD_TOKEN`, or a new one printed at start-up. `?token=` is swapped for an HttpOnly, SameSite=Strict cookie and removed from the address; `Authorization: Bearer` also works |
| Local by default | binds to `127.0.0.1`; any other address needs `AGENT_GATEWAY_DASHBOARD_TOKEN` |
| CSRF and origin checks | on every form; a POST from another site is refused. When you open it at a different address than it binds to (a container bound to `0.0.0.0`, opened as `http://127.0.0.1:8765`), name that address with `--allow-origin` |
| One script only | the Content-Security-Policy allows one short script, by its hash: it reloads the page every 10 seconds, and waits while you type, fill a field, tick a box or open a step. No other script can run |
| Nothing from outside | the layout uses Bootstrap's stylesheet, shipped inside the package and served by the dashboard. That file is public, so it needs no token |

Restarting the dashboard invalidates open forms, and a printed token, on purpose.
To share it beyond one machine, put a TLS reverse proxy with its own sign-in in
front of it.

## Limits of the SDK

| It does not | Because |
|---|---|
| prevent hallucinations or judge a plan | it checks actions, not reasoning |
| guarantee exactly-once without provider idempotency or lookup | nobody can tell whether such an effect landed |
| replace human approval | it enforces it |
| control the agent's model calls | your application owns them |
| keep a key from an agent in the same process | that needs the [self-hosted gateway](gateway-deployment.md) |
| see what an agent does with its own tools (a coding agent's file or shell tools) | only calls through the library or the proxy are checked and collected as evidence |
| tell agents apart on one shared proxy | all agents on a proxy share one budget, one list of reads and the approvals (planned: [named agents](#planned-named-agents)); run one proxy per agent until then |
| record the agent's screen or browser | the timeline records checked calls, not a video |

For the release gate and run scoring, see [evaluation.md](evaluation.md).

## Planned: named agents

Not built. One MCP proxy is one session, so agents on it share one budget, one
list of read results and the approvals: an approval can show another agent's
reads, and any agent can use an approval given for the same action and arguments.

The idea is to give each agent a name and a token in the proxy config, keep the
reads per agent, make an approval work only for the agent it was asked for, and
show the agent's name on the approval card. The budget and the dashboard would
stay shared. It would tell agents apart only by their token, which does not prove
who an agent is. Until then, run one proxy per agent.

**Next:** [MCP proxy](mcp-proxy.md): the same checks for agents that use MCP tools.
