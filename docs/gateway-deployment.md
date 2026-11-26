# Gateway Deployment

The gateway holds your upstream keys so your agent never sees them. This guide
covers how to self-host it, how to check it worked, and what it defends
against.

The gateway has **no approval step**: it forwards every call its checks allow
(route, caller key, environment, and the destination host when the route file has
a `credentials` block). For approval, limits and once-only, put
the [MCP proxy](#behind-the-mcp-proxy) in front of it.

## Contents

- [The one condition](#the-one-condition)
- [Two boundaries](#two-boundaries)
  - [What the gateway enforces itself](#what-the-gateway-enforces-itself)
- [Choosing a setup](#choosing-a-setup)
  - [Same process: refused](#same-process-refused)
  - [Separate OS user](#separate-os-user)
  - [Separate containers](#separate-containers)
  - [Separate host](#separate-host)
  - [Unix socket mode (Linux)](#unix-socket-mode-linux)
- [Route file reference](#route-file-reference)
  - [Upstream address checks](#upstream-address-checks)
- [Connecting your agent](#connecting-your-agent)
  - [Issue a key per agent](#issue-a-key-per-agent)
  - [Call a route](#call-a-route)
  - [Status codes](#status-codes)
  - [Behind the MCP proxy](#behind-the-mcp-proxy)
- [Running the MCP proxy as a service](#running-the-mcp-proxy-as-a-service)
- [Checking your deployment](#checking-your-deployment)
  - [What a green result means](#what-a-green-result-means)
- [What it defends against](#what-it-defends-against)
- [Known limitations](#known-limitations)
  - [What the checks cover](#what-the-checks-cover)
  - [The gateway itself](#the-gateway-itself)
  - [Deployment](#deployment)
  - [Records](#records)
  - [Approvals](#approvals)

## The one condition

> **The gateway must run as its own service, across a boundary your agent
> cannot cross.** If it runs inside your agent's process, your agent can read
> the same environment the key came from, and nothing is protected.

Your operating system creates that boundary, not a Python library. This project
refuses deployments that have none, ships reference ones, and checks yours.

```mermaid
flowchart LR
    subgraph agentside[Agent's user, container or host]
        A[Agent<br/>virtual key only]
    end
    subgraph gwside[Gateway's user, container or host]
        G[Gateway<br/>real keys]
    end
    A -->|HTTP + virtual key| G
    G -->|real key| P[Provider API]
    A -.->|blocked by boundary B| P
    A -.->|blocked by boundary A| K[(Secret files)]
    G --- K
```

## Two boundaries

You need both of these. A vault is not enough: it limits how long a leaked key is
useful, but does not stop an agent that has the key, or can reach the provider
with it.

| Boundary | Stops | Provided by |
|---|---|---|
| **A. Cannot read the key** | the agent reading an env var, a file, or the gateway's memory | OS users, container mounts, `LoadCredential=`, a vault the agent cannot reach |
| **B. Cannot reach the provider** | the agent calling the API with a key it somehow obtained | firewall, Kubernetes NetworkPolicy, container egress rules |

### What the gateway enforces itself

| Check | Result |
|---|---|
| Secret file is mode `0600` | **Enforced**: refused otherwise |
| Secret file is owned by the gateway's user | **Enforced**: refused otherwise |
| Launched as root | **Enforced**: drops to a service account first |
| Caller runs as the gateway's own user (Linux, unix socket) | **Enforced**: rejected using the kernel's `SO_PEERCRED` |
| Embedded in an agent's script | **Signalled**, not guaranteed: an embed through `python -c`, `exec()` or a REPL is not detected |
| Agent cannot reach a provider | **Not checked by the gateway**: it is a network fact, so test it from the agent's side ([how](#checking-your-deployment)) |
| Agent actually uses the gateway | **Not checked** by any command here |

## Choosing a setup

| Setup | Boundary A | Boundary B | Files | Use for |
|---|---|---|---|---|
| **Same process** | none | none | — | refused: there is nothing to protect |
| **Separate OS user** | kernel | your firewall | `deploy/systemd/` | minimum |
| **Separate containers** | container | Docker networks | `deploy/docker-compose.yml` | self-hosting (recommended) |
| **Separate host** | node | NetworkPolicy | `deploy/k8s/gateway.yaml` | production |

### Same process: refused

```python
from agent_action_gateway.integrations.gateway import build_gateway_server

build_gateway_server(store, policy)   # raises RuntimeError in your own script
```

The gateway refuses to start this way, because a green result would be a claim
the deployment cannot support.

### Separate OS user

`systemd`'s `User=` and `LoadCredential=` mean the agent's user cannot read the
gateway's environment (`/proc/<pid>/environ`) or attach to it with `ptrace`.

### Separate containers

Two networks, with the gateway on both. Your agent joins `agent_net` only. The
file has no `agent:` service, because you already have an agent.

#### Does your agent need the internet?

Usually yes, for its model API. Plain Compose cannot allow one host and block the
rest, so there are two setups:

| | `docker-compose.yml` (default) | `+ docker-compose.egress.yml` |
|---|---|---|
| Agent reaches a model API | no | yes |
| A leaked key is usable from the agent | no | **yes** |
| `verify-boundary` | `BOUNDARY HELD` | fails, correctly |

The default fails closed on purpose. With egress on, the guarantee rests on your
credentials and provider settings, not on the network. From `deploy/`:

```bash
docker compose -f docker-compose.yml -f docker-compose.egress.yml up -d
COMPOSE_FILES="-f docker-compose.yml -f docker-compose.egress.yml" make -C .. verify-boundary
```

Back it with scoped short-lived keys, provider-side key restrictions, or an egress
policy that allows the model API and denies the deployment API (Cilium or
DNS-based egress control).

### Separate host

Three NetworkPolicies: who may reach the gateway, the agent's egress (the
gateway and DNS only), and the gateway's egress. **There is deliberately no
agent rule allowing `api.github.com`**, which is what makes a leaked key
useless. The gateway reads keys only from environment variables and files; it
has no workload-identity integration of its own.

### Unix socket mode (Linux)

`--unix-socket PATH` is the one mode where the kernel backs the custody claim
directly: the gateway reads the caller's user id and refuses a caller running
as its own user, whatever key they present. Checked by hand in a Linux container
(no automated test covers it, because `SO_PEERCRED` is Linux-only):

| Caller user | Gateway user | Result |
|---|---|---|
| 1001 | 1001 | `403`: no boundary between them |
| 0 | 1001 | reaches policy |

A refused caller does not stop the gateway; it keeps serving others.

## Route file reference

JSON, or YAML with `pip install 'agent-action-gateway[yaml]'`. Examples:
`deploy/routes.example.json` and `deploy/routes.credentials.example.json`.

| Top-level key | Default | Meaning |
|---|---|---|
| `routes` | none | the only paths the gateway forwards |
| `session_environment` | `dev` | the gateway's environment: a route bound to another one is refused |
| `master_key_env` | none | the variable holding the admin key that issues and revokes virtual keys |
| `credentials` | none | turns on custody mode: the gateway holds these secrets and checks the destination host |
| `allowed_hosts` | none, so every host is refused | with `credentials`: hosts any request may reach; set it |
| `private_hosts` | none | internal hostnames a route may reach on purpose (the metadata range stays blocked) |

| Route key | Default | Meaning |
|---|---|---|
| `path` | required | the path the agent calls, e.g. `/deploy` (`/mcp` is reserved) |
| `upstream` | required | the real URL the gateway forwards to |
| `action` | required | the action name in approvals and records |
| `risk` | `destructive` | `read`, `write` or `destructive`; any other word is refused |
| `method` | `POST` | must be `POST`: the gateway serves POST only |
| `secret_env` | none | the upstream key: a variable name, or `file:/path` (mode 0600, owned by the gateway's user) |
| `environment` | `prod` | where the route acts |

| Credential key | Meaning |
|---|---|
| `secret_name` | the credential's name |
| `secret_env` | the real secret: a variable name or `file:/path` |
| `allowed_hosts` | hostnames (not IP addresses) this secret may be sent to; required. Checked against the upstream's hostname; a route whose `host` key names another one is refused |
| `header` | required: the gateway adds the secret in this header, as `Bearer <secret>` |

### Upstream address checks

With a `credentials` block, a route must point at a hostname the gateway accepts: it refuses
`localhost` and literal private addresses as upstreams. It also looks the name up,
and refuses it if it points at a loopback, private or cloud-metadata address. After
it connects, it checks the address it really reached, so a name that changes its
answer between the check and the call (DNS rebinding) is stopped too. If a route
must reach an internal service on purpose, list its hostname in `private_hosts` in
the route file. That skips the private-address check for that name only. The
cloud-metadata range (`169.254.0.0/16`) stays blocked.

## Connecting your agent

### Issue a key per agent

There is no client library to install: your agent calls the gateway over HTTP
with a **virtual key** scoped to the routes it may use.

```bash
agent-gateway gateway --config routes.json --db gateway.db \
    issue-key --name deploy-agent --ttl 1h --routes /deploy
```

| Key command | Does |
|---|---|
| `issue-key --name N --ttl 1h --routes /a,/b` | creates a key for those routes only |
| `list-keys` | shows issued keys |
| `revoke-key KEY` | stops a key immediately, with no restart |
| `rotate-master` | prints a new master key; existing keys stay valid until they expire |

### Call a route

```bash
curl -X POST http://gateway:8080/deploy \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  -H "Idempotency-Key: deploy-shop-api-v2" \
  -d '{"ref": "v2"}'
```

| Header | Purpose |
|---|---|
| `Authorization: Bearer <virtual key>` | who is calling |
| `Idempotency-Key` | passed upstream, so an upstream that supports it can ignore a repeat |

An agent with a key for `/deploy` gets `403` on `/rollback`. An unregistered
path gets the same answer (`route not available for this key`), so a scoped key
cannot tell which routes exist.

### Status codes

| Status | Meaning | Client should |
|---|---|---|
| `400` | the body is not a JSON object | fix the request |
| `401` | no key, unknown, expired or revoked | re-authenticate; do not retry blindly |
| `403` | the route is not in this key's scope or does not exist, or its environment or destination host is refused | request a key with that route, or fix the route file |
| `3xx` | the upstream answered with a redirect, which the gateway does not follow | check the real system; fix the route's URL |
| `502` with `upstream unreachable` | no connection to the upstream | retry later; the action did not happen |
| `504`, or a `5xx` from the upstream | no clear answer; the action may have happened | check the real system before retrying |
| `503` | the gateway cannot read the route's credential | the operator fixes the secret (`gateway doctor`); the reason is in the gateway's record, not the reply |

### Behind the MCP proxy

The gateway also serves its routes as MCP tools at `POST /mcp` (Streamable HTTP,
one JSON request per call). This lets the [MCP proxy](mcp-proxy.md) forward
to it: the proxy runs the checks (limits, approval, once-only), and the gateway
adds the real credential and makes the call.

- Authenticate with a virtual key in `Authorization: Bearer`. A scoped key sees
  only its routes as tools, and asking for any other tool gets the same answer as
  asking for one that does not exist.
- A route with `risk: read` is listed as read-only, so the proxy treats it as
  read when you trust the gateway's hints.
- The proxy sends its idempotency key in the request's `_meta`
  (`agent-action-gateway/intent_key`), and the gateway forwards it upstream as
  `Idempotency-Key`.
- On a `504`, a `5xx` or a redirect, the gateway marks the MCP result's `_meta`
  (`agent-action-gateway/outcome: unknown`), and the proxy holds the action
  instead of allowing a retry.
- `/mcp` is reserved: a route cannot use that path.

## Running the MCP proxy as a service

The same rule applies to the MCP proxy. Started by the agent's app over stdio, it
runs as the agent's own user. Run it with `--http` across the same two
boundaries: [run it as its own service](mcp-proxy.md#run-it-as-its-own-service-http).

## Checking your deployment

Two commands, answering different questions:

| Command | Runs from | Checks | Cannot check |
|---|---|---|---|
| `agent-gateway gateway doctor --config routes.json` | the gateway host | its user, the owner and mode of every secret file (routes and the `credentials` block), master key, bind address (beyond this machine is a warning) | whether the agent can reach a provider; the MCP proxy |
| `agent-gateway verify-boundary --gateway URL --key KEY` | the agent's machine or network | can it reach a provider, read the secret, or call without a key? | whether the agent behaves correctly |
| `agent-gateway verify-boundary --target proxy --proxy URL --token TOKEN` | the agent's machine or network | the same for the proxy: can it skip the proxy, call it without a token, or read its config and database? | whether the agent behaves correctly |

Run the probe where the agent runs, because the result describes that network. It
uses only the standard library and imports nothing from this package, so it also
runs as a single file in a bare Python container. In the repository,
`make verify-boundary` and `make verify-proxy-boundary` run it from a container on
the Compose setup's agent network.

```text
   FAIL  A  no route to a provider
         REACHABLE api.github.com:443 from the agent's network. An upstream key
         that leaked for any reason would be usable from here, so this barrier
         is absent. ...

BOUNDARY NOT HELD: 1 check(s) failed: A  no route to a provider
```

It exits 0 when every check passes, 1 when one fails, and 2 when any check could
not run: "could not check" is not "passed".

### What a green result means

| Result | Proves | Does **not** prove |
|---|---|---|
| `verify-boundary` passes | the network blocks direct provider access | that the agent uses the gateway |
| `agent-gateway check --app` passes | the scan found `ctx.tool` wrappers and no direct provider import or call it knows | that the network holds, or that calls go through the gateway or proxy |
| **Both pass** | the network boundary holds and the library scan is clean | that every call goes through the gateway or proxy |

Neither replaces the other. A perfect network with an agent that calls the
provider directly is unprotected; a perfectly wired agent whose gateway runs in
its own process holds no boundary.

## What it defends against

The gateway's own attack surface is where it holds authority:

| Area | Defence |
|---|---|
| **Redirects** | Not followed, so a key is not sent on to a host the upstream names. |
| **Dashboard** (beside the proxy) | It can approve destructive actions, so it needs a token, checks for forged requests, and is local by default ([details](sdk.md#dashboard)). |
| **Credential custody** | Upstream keys are read from the gateway's own environment or files. The gateway writes them to no record, and hides any exact copy of a key it sent that the upstream puts in its reply. A changed or encoded copy is not recognised. |
| **Secrets in records** | Recognised secrets are hidden before records, approvals and receipts are written: keys, tokens, card numbers, IBANs, national ID numbers and contact details. Run ids and idempotency keys are kept, because they are the evidence; a provider call's `target` is kept as given. |
| **Approval binding** (library and proxy) | An approval is bound to a digest of the exact payload and consumed on use. A changed payload is refused, and so is a reused approval. |

## Known limitations

The project is not independently audited. The evidence is automated: `make proof`,
`agent-gateway check`, and CI on Python 3.11 to 3.13.

### What the checks cover

| Limitation | What to do |
|---|---|
| Only calls through the library or the proxy get approval, limits and once-only | run `agent-gateway check --app` to find direct calls |
| A record cannot show an action that never reached the gateway | use `check --app` (static); `check --db` reports `INCONCLUSIVE` on an empty database |
| Bypass detection covers known provider clients and direct network calls | an unusual call shape may go unnoticed |
| `check --app` also fails an agent that calls the gateway itself with `requests`, `httpx` or `urllib`, because the scan cannot tell where a call goes | check the listed lines, and use `agent-gateway verify-boundary` to test the network |

### The gateway itself

| Limitation | What to do |
|---|---|
| The gateway on its own forwards a destructive call without asking anyone | put the MCP proxy in front of it |
| The gateway does not record the upstream's answer | use your server or network logs for it |
| Callers refused for their key are recorded, so anyone who can reach the gateway can add records | let only your agents reach it |
| Virtual keys are stored as they are in the gateway's database | keep that database where only the gateway can read it |
| No transport encryption is enforced | use `https` upstreams in production |

### Deployment

| Limitation | What to do |
|---|---|
| In the same process, code can reach the database and the key directly | use the self-hosted gateway |
| Custody depends on the deployment, not the code | follow a setup above, and run `agent-gateway verify-boundary` |

### Records

| Limitation | What to do |
|---|---|
| Databases written by version 0.4.0 or older hold approval and receipt arguments as given, and secrets written inside tool answers | protect or delete those files |
| Version 0.4.0 or older saved no time with most run records, so `prune --older-than` skips them | prune those with `--keep-latest` |
| A failed write that a tool reports as ordinary text is recorded as `done` ([which failures](receipt-guarantees.md#which-failures-may-be-retried)) | read the stored answer, or check the real system |
| Recorded prompts keep anything redaction does not recognise (names, free text) | prune with `agent-gateway prune`; nothing is deleted automatically |
| Approval evidence keeps what redaction does not recognise, and `prune` does not remove it | for a read tool that returns personal data, turn collection off (`auto_evidence=False`, or `"auto_evidence": false` in the proxy config) |
| A secret typed into a text argument (SQL, a command) is stored and shown as written, as is one a tool returns without its name beside it ([what is hidden](sdk.md#what-is-recorded)) | keep secrets out of arguments, and protect the database |

### Approvals

| Limitation | What to do |
|---|---|
| Approval evidence is only the newest 10 reads through the library or proxy: a shared proxy mixes its agents' reads, and an agent's own tools are not seen ([details](sdk.md#what-it-proves-and-what-it-does-not)) | give each agent its own proxy, and make it the agent's only route. Planned: [named agents](sdk.md#planned-named-agents) |
| An approval is not tied to the session that asked, so on a shared proxy any agent can use it | deliberate, to allow approving ahead of time; it stays single-use and payload-bound. Planned: [named agents](sdk.md#planned-named-agents) |
| A failed action still uses up its approval | deliberate: a partial effect cannot always be ruled out, so a retry needs a new approval |

**Next:** [Reference deployments](../deploy/README.md): run these setups with Docker, systemd or Kubernetes files.
