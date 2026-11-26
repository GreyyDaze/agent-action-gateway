"""Durable receipts, so a retried action cannot happen twice."""
from __future__ import annotations

import http.client
import urllib.error
from typing import Any

from agent_action_gateway.integrations.adapters.base import ExternalActionProvider
from agent_action_gateway.policy.fingerprint import fingerprint
from agent_action_gateway.storage.traces import TraceStore

TARGET_KEY = "target"


class UnresolvableReceiptError(RuntimeError):
    """A receipt cannot be resolved because it lacks a replayable target.

    An uncertain side effect must be resolved with the provider before any
    retry. Without a durable target the retry cannot be dispatched safely, so
    this fails loudly rather than guessing.
    """


class EffectInFlight(RuntimeError):
    """The effect was claimed by another attempt that has not finished.

    A crash between claiming and completing leaves the receipt `pending`, and
    whether the action landed is unknown. Executing again risks a duplicate, and
    reporting success may be wrong. A person settles it with `agent-gateway receipts
    settle`, or `resolve_unknown()` asks a provider that can look it up.
    """


class OutcomeUnknown(Exception):
    """Raise this from a tool when the action may or may not have happened.

    For example: the request was sent and the answer never came. The effect's
    claim then stays unfinished, so the same action is refused until it is
    settled (`agent-gateway receipts settle`, or `resolve_unknown()`), instead
    of being retried blindly.
    """


#: Errors that can happen after a request was sent: it may have landed.
_AMBIGUOUS = (
    TimeoutError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    http.client.IncompleteRead,
    http.client.BadStatusLine,
)

# HTTP libraries raise their own classes, so they are recognised by class name.
# The package imports none of them.
#: The request never left: no connection was made.
_NOT_SENT_NAMES = frozenset(
    {"ConnectTimeout", "ConnectTimeoutError", "ConnectError", "NewConnectionError", "PoolTimeout"}
)
#: A dropped or broken exchange. "ConnectionError" here is a library's own class,
#: not Python's.
_DROPPED_NAMES = frozenset(
    {
        "ConnectionError",
        "ConnectionClosedError",
        "ChunkedEncodingError",
        "ProtocolError",
        "RemoteProtocolError",
        "ReadError",
        "WriteError",
        "ServerDisconnectedError",
    }
)


def outcome_is_unknown(exc: BaseException) -> bool:
    """Whether an error leaves it unknown if the action happened.

    Unknown: `OutcomeUnknown`; a timeout, reset or broken connection (the
    request may have arrived), including those raised by common HTTP libraries;
    an HTTP 5xx; and an interrupt (Ctrl-C, exit) in the middle of the call, also
    when one of these is the cause of another error (`raise ... from`).

    Everything else (a refused connection, a 4xx, an error in your own code)
    means the action did not happen, so a later attempt may run. A library error
    this function cannot recognise counts as that too: raise `OutcomeUnknown`
    from the tool when in doubt.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _one_is_unknown(current):
            return True
        current = current.__cause__
    return False


def _one_is_unknown(exc: BaseException) -> bool:
    if isinstance(exc, OutcomeUnknown):
        return True
    if not isinstance(exc, Exception):
        return True  # KeyboardInterrupt, SystemExit: stopped mid-call
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, _AMBIGUOUS)
    if isinstance(exc, _AMBIGUOUS):
        return True
    status = _http_status(exc)
    if status is not None:
        return status >= 500
    own = [c.__name__ for c in type(exc).__mro__ if c.__module__ != "builtins"]
    if _NOT_SENT_NAMES.intersection(own) or _never_connected(exc):
        return False
    return any(
        "Timeout" in name or "DeadlineExceeded" in name or name in _DROPPED_NAMES
        for name in own
    )


def _http_status(exc: BaseException) -> int | None:
    """The HTTP status a library error carries, if it carries one."""
    response = getattr(exc, "response", None)
    candidates = [getattr(exc, "status_code", None), getattr(response, "status_code", None)]
    if isinstance(response, dict):  # botocore
        candidates.append(response.get("ResponseMetadata", {}).get("HTTPStatusCode"))
    for value in candidates:
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    return None


def _never_connected(exc: BaseException) -> bool:
    """Whether the errors wrapped inside `exc` show that no connection was made."""
    pending: list[Any] = [exc]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, ConnectionRefusedError) or any(
            c.__name__ == "NewConnectionError" for c in type(item).__mro__
        ):
            return True
        pending += [item.__cause__, item.__context__, getattr(item, "reason", None), *item.args]
    return False


def claim_effect(
    store: TraceStore,
    run_id: str,
    step_id: str,
    action: str,
    arguments: dict[str, Any],
    *,
    scope: str = "",
    identity_fields: tuple[str, ...] = (),
    keep: tuple[str, ...] = (),
    approval_id: str | None = None,
) -> tuple[Any, bool]:
    """Claim an effect before executing it.

    Returns `(receipt, owned)`. `owned` is true only for the caller that created
    the receipt, which is the single caller permitted to execute the effect.

    This needs no provider. The effect key is derived from the action and its
    arguments, so two claims of the same effect collide in the database no
    matter which run, process or host they came from.
    """
    effect_key = fingerprint(
        action, arguments, scope=scope, identity_fields=identity_fields
    )
    return store.claim_receipt(
        effect_key, run_id, step_id, action, arguments, keep=keep, approval_id=approval_id
    )


def execute_side_effect(
    store: TraceStore,
    provider: ExternalActionProvider,
    run_id: str,
    step_id: str,
    arguments: dict[str, Any],
    target: str,
) -> str:
    # The replay target is persisted separately from the caller-supplied
    # arguments, so recovery never depends on the caller's payload shape.
    durable_arguments = dict(arguments)
    durable_arguments.setdefault(TARGET_KEY, target)
    receipt = store.create_receipt(
        run_id, step_id, "external_action", durable_arguments, keep=(TARGET_KEY,)
    )
    if receipt.state != "unknown":
        raise RuntimeError(f"unexpected receipt state: {receipt.state}")
    try:
        provider_ref = provider.execute(target, receipt.intent_key)
    except BaseException as exc:
        if not outcome_is_unknown(exc):
            store.mark_failed(receipt.intent_key)
        raise
    store.mark_done(receipt.intent_key, provider_ref)
    return provider_ref


def resolve_unknown(store: TraceStore, provider: ExternalActionProvider) -> int:
    """Settle held receipts by asking the provider. Returns how many were settled.

    An effect the provider finds is marked resolved. One it does not find is
    sent again only by a provider that sets `safe_to_resend = True`; otherwise
    it stays held for a person. A receipt with no target cannot be asked about:
    the others are settled first, then `UnresolvableReceiptError` names it.
    """
    resolved = 0
    without_target: list[str] = []
    for receipt in store.unknown_receipts():
        # The persisted target is checked before anything is asked of the
        # provider. Without it neither reconciliation nor a safe replay is
        # possible, so this is a manual-review condition, not a retry.
        target = receipt.arguments.get(TARGET_KEY)
        if not target:
            without_target.append(receipt.intent_key)
            continue
        # The target is passed through so a provider that reconciles by
        # replaying its idempotent request can be answered without a
        # lookup-by-key endpoint.
        provider_ref = provider.find(receipt.intent_key, target)
        if provider_ref is not None:
            store.mark_resolved(receipt.intent_key, provider_ref)
            resolved += 1
        elif getattr(provider, "safe_to_resend", False) is True:
            provider_ref = provider.execute(target, receipt.intent_key)
            store.mark_done(receipt.intent_key, provider_ref)
            resolved += 1
    if without_target:
        raise UnresolvableReceiptError(
            f"receipt {', '.join(without_target)} has no persisted {TARGET_KEY}; "
            "resolve it manually instead of retrying an uncertain side effect"
        )
    return resolved
