"""The interface every external action adapter implements."""
import json
from typing import Protocol
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class ExternalActionProvider(Protocol):
    """Adapter for whatever external system a proposed action targets.

    A provider may also set `safe_to_resend = True`. It says that when `find`
    returns None, sending the effect again cannot make it happen twice: the
    lookup is exact, or the provider ignores a repeated intent key. Without it,
    `resolve_unknown` never sends anything again.

    Named generically on purpose: the safety layer guards any irreversible
    side effect. `target` is whatever the action acts on: a deployment, a file
    path for a delete tool, a row id for a database write.
    """

    def execute(self, target: str, intent_key: str) -> str: ...

    def find(self, intent_key: str, target: str | None = None) -> str | None:
        """Report whether the effect already happened for this intent key.

        Return None only when it certainly did not: the effect may then be sent
        again. When the lookup itself fails, raise.

        `target` is the target the receipt persisted, passed so providers
        whose reconciliation needs it (for example one that replays an
        idempotent request) can be queried without a lookup-by-key endpoint.
        Providers that reconcile by key alone may ignore it.
        """


class HttpExternalActionProvider:
    """Generic HTTP boundary to an external tool.

    Expects a service that accepts `POST /effects` with a JSON body
    `{"target": ..., "intent_key": ...}` and exposes a lookup-by-key endpoint,
    `GET /effects/{intent_key}`. Services without a lookup endpoint reconcile
    differently; see docs/receipt-guarantees.md.
    """

    #: Its lookup says "not found" only for a 404, and it sends the intent key
    #: as `Idempotency-Key`.
    safe_to_resend = True

    def __init__(self, base_url: str, timeout: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def execute(self, target: str, intent_key: str) -> str:
        payload = json.dumps({"target": target, "intent_key": intent_key}).encode()
        request = Request(
            f"{self.base_url}/effects",
            data=payload,
            headers={"Content-Type": "application/json", "Idempotency-Key": intent_key},
            method="POST",
        )
        with urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())["provider_ref"]

    def find(self, intent_key: str, target: str | None = None) -> str | None:
        request = Request(f"{self.base_url}/effects/{intent_key}", method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())["provider_ref"]
        except HTTPError as exc:
            # Only "no such effect" means it did not happen. Any other failure is
            # raised, so nothing is sent again on a guess.
            if exc.code == 404:
                return None
            raise
