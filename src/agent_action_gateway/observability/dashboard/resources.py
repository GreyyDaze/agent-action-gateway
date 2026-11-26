"""The files the pages are made from, shipped in `static/`.

Nothing is loaded from outside: Bootstrap is the published file, unchanged, and
`theme.css` and `refresh.js` are this dashboard's own.
"""

from __future__ import annotations

import base64
import hashlib
from importlib.resources import files

#: The shipped stylesheet. It is public library code, so it needs no token.
BOOTSTRAP_PATH = "/assets/bootstrap-5.3.3.min.css"


def _static(name: str) -> bytes:
    package = files("agent_action_gateway.observability.dashboard")
    return (package / "static" / name).read_bytes()


def bootstrap_css() -> bytes:
    return _static("bootstrap-5.3.3.min.css")


#: The theme over Bootstrap, put in every page.
STYLE = _static("theme.css").decode("utf-8")

#: The one script a page may run, and the hash that allows it. Line endings are
#: made the same everywhere, so the hash matches what the browser receives.
REFRESH_JS = _static("refresh.js").decode("utf-8").replace("\r\n", "\n")
REFRESH_HASH = base64.b64encode(hashlib.sha256(REFRESH_JS.encode()).digest()).decode()
