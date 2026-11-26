# Receipt Guarantees

A receipt is the durable record that a side effect was attempted. It is what
lets the library and the MCP proxy refuse to run the same effect again, even
after a crash, a restart, or a second worker. The gateway on its own writes no
receipts.

## Contents

- [What "the same effect" means](#what-the-same-effect-means)
- [Lifecycle](#lifecycle)
  - [Which failures may be retried](#which-failures-may-be-retried)
- [Resolving an unknown outcome](#resolving-an-unknown-outcome)
  - [With a provider](#with-a-provider)
  - [By a person](#by-a-person)
  - [Recovery by action type](#recovery-by-action-type)
- [Provider interface](#provider-interface)
- [Storage](#storage)
- [Replays](#replays)
- [How this is verified](#how-this-is-verified)

## What "the same effect" means

Each guarded destructive call is identified by an **effect key**: a fingerprint
of the action name and its arguments, plus an optional `effect_scope`. It does
not include the run, the process or the host. So these all produce the same
key, and only the first one executes:

- a retry after a crash
- a second worker picking up the same job
- the same request sent twice

Argument order, float drift and similar accidents do not change the key. Two
options change what counts as the same effect:

| Option | Use |
|---|---|
| `effect_scope="tenant-a"` | keep two tenants' identical actions apart |
| `identity_fields=("service", "title")` | only these arguments define the effect; others may change between retries |

## Lifecycle

The receipt is claimed **before** the action is sent:

```mermaid
flowchart TD
    C[Claim the effect<br/>insert receipt: pending] --> O{Who holds it?}
    O -->|this caller| R[Call the provider]
    R -->|succeeds| D[done: result recorded]
    R -->|error: did not land| F[failed: a later attempt may retry]
    R -->|timeout, 5xx, crash: may have landed| P[stays pending: outcome unknown]
    O -->|someone else| S{Their state}
    S -->|done| DD[not run again: DEDUPLICATED]
    S -->|failed| RT[did not land: take it over and try again]
    S -->|pending| IF[refuse: EffectInFlight]
```

| Receipt state | Meaning | Next attempt |
|---|---|---|
| `pending` | claimed; the outcome is not known yet | refused until resolved |
| `done` | the effect landed | `DEDUPLICATED` |
| `resolved` | settled by `resolve_unknown()`: it had landed | `DEDUPLICATED` |
| `failed` | the effect did not land | may run, reusing this receipt |

`DEDUPLICATED` carries what was stored with the receipt: the proxy stores a copy
of the first result, a `provider` call its reference, and a wrapped library tool
nothing.

A receipt left `pending` after a crash means nobody knows whether the action
landed. Running it again risks a duplicate and reporting success may be wrong, so
the library and the proxy do neither until it is settled.

### Which failures may be retried

The question is whether the request could have reached the provider. Who
answers it depends on the way in:

| Failure | Classification | Receipt | Retry allowed |
|---|---|---|---|
| Connection refused, 4xx, an error in your own code | did not happen | `failed` | yes, with the same intent key |
| Timeout, connection reset or dropped, 5xx | may have happened | stays `pending` | no, settle first |
| `OutcomeUnknown` raised by your tool | may have happened | stays `pending` | no, settle first |
| Interrupted mid-call (Ctrl-C, exit), or the process dies | may have happened | stays `pending` | no, settle first |

The same rules apply to a wrapped tool, a provider's `execute`, and the MCP
proxy. Timeouts, dropped connections and 5xx statuses are recognised from
Python's own errors, and from the class names and status fields that common HTTP
libraries use (requests, httpx and others), also when your error wraps one with
`raise ... from`. An error that is not recognised counts as "did not happen".

In the MCP proxy:

| What happens | Counts as |
|---|---|
| no answer within the server's `timeout`, a server that dies mid-call, or an answer that cannot be read or is cut off | unknown: held |
| a remote server's 5xx or redirect (redirects are not followed) | unknown: held |
| a JSON-RPC error reply | unknown: held, unless its code refuses the request before it runs (`-32700`, `-32600`, `-32601`, `-32602`) |
| a tool that only reports an error | failed, so it may be tried again, unless the gateway marks the outcome unknown |
| an answer that describes a failure in ordinary text, not marked as an error | `done`: the proxy does not read the text. Some database servers answer failed SQL this way, so check the stored answer or the real system |

A retry of a `failed` effect takes the same receipt over, so the provider sees the
same idempotency key each time. Of several retries at once, exactly one gets it.

## Resolving an unknown outcome

A `pending` receipt is settled by `resolve_unknown()` when a provider can look it
up, or by a person after checking the real system.

### With a provider

`resolve_unknown()` asks the provider whether the effect already happened,
using the intent key it was sent with. If the answer is no, it sends the action
again with the same key, but only for a provider that sets
`safe_to_resend = True`:

| Provider capability | Guarantee |
|---|---|
| Idempotency key and a lookup by key | set `safe_to_resend`: effectively once, the provider settles it |
| Lookup by key, no idempotency | set it only if the lookup is exact: a wrong "not found" sends it again |
| Neither | leave it unset: the action stays held for a person |

Exactly-once execution is not possible when the external system cannot support
or verify it. A receipt with no persisted target cannot be replayed; the resolver
settles the others, then raises `UnresolvableReceiptError` naming it, for manual
review.

### By a person

After checking the real system:

```bash
agent-gateway receipts list --db data/runtime.db
agent-gateway receipts settle --db data/runtime.db --key KEY --done    # or --failed
```

| Choice | Effect |
|---|---|
| `--done` | a repeat answers `DEDUPLICATED`; add `--ref` to record the provider's reference, which that answer carries |
| `--failed` | a later attempt may run |

The dashboard offers the same on each held action, under **Needs you → Held
actions** ("It happened" / "It did not happen"). The run's timeline records who
settled it, how, and any reference (`receipt.settled`). A held action also shows
who approved it and the approval's evidence, frozen when the approval was asked
for ([what it shows and its limits](sdk.md#evidence-for-the-reviewer)).
`agent-gateway receipts list` does not show that evidence.

### Recovery by action type

| Action type | Recovery |
|---|---|
| Idempotent with lookup | finish by resolving the same intent |
| Reversible | the package has no undo step: undo it yourself once the provider confirms the original action |
| Irreversible, no lookup | manual resolution |

Approval for destructive actions is a separate lock. Receipts only make the
side-effect lifecycle durable and recoverable.

## Provider interface

For actions that need their own recovery logic, implement
`ExternalActionProvider`:

```python
execute(target, intent_key) -> provider_ref
find(intent_key, target=None) -> provider_ref | None
```

`target` is whatever the action acts on: a deployment, a file path, a row id.
`execute` performs the action and returns the provider's reference for it.
`find` answers whether an uncertain action already happened, and is the only
part specific to your system.

| Adapter | Reconciliation |
|---|---|
| `HttpExternalActionProvider` | `POST /effects` to act, `GET /effects/{intent_key}` to look up. Only a `404` on the lookup counts as "not found"; any other failed lookup raises, and nothing is sent. Sets `safe_to_resend` |
| your own | whatever your system offers: a lookup by key, or replaying an idempotent request |

## Storage

Receipts are stored in SQLite (WAL mode) on a single host, or in PostgreSQL
across hosts. Both backends keep the same invariants, and the claim made in the
[lifecycle](#lifecycle) is a single transactional insert on either.

## Replays

A replay is stored as a new record linked to the original
(`replay_of_trace_id`). The original record is never changed, so it stays as
evidence even when a replay succeeds.

## How this is verified

`make proof` runs the crash-safety suites:

- **crash safety:** 1,000 provider calls, each crashed at a random point and then
  recovered; no effect is applied twice. This relies on the provider accepting the
  idempotency key.
- **duplicate suppression:** one action attempted 1,000 times through a guarded
  session, every attempt crashed. The first dies after the side effect; the effect
  happens exactly once, with no help from the provider.

CI runs them with 200 jobs on every push, and with 1,000 every night.

**Next:** [Evaluation](evaluation.md): test a new agent version, and read what recorded runs did.
