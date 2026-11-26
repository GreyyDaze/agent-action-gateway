"""Outbound HTTP that never follows a redirect.

urllib follows a redirect and sends the same headers again, so a key meant for
one host would go on to whatever host that one names. A request that carries a
key goes through here: a 3xx answer is raised as `HTTPError` instead.
"""

from __future__ import annotations

import urllib.request
from typing import Any


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        return None


def open_without_redirects(request: urllib.request.Request, *, timeout: float) -> Any:
    """`urlopen`, except that a redirect is an error and is never followed."""
    return urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)
