"""Just enough of a browser to use the dashboard as a person does."""

from __future__ import annotations

import http.client
import re
import urllib.parse

TOKEN = "dashboard-test-token"


class Browser:
    """Just enough of a browser: a cookie jar, an Origin, no auth header."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.origin = f"http://127.0.0.1:{port}"
        self.cookie = ""

    def request(self, method: str, path: str, body: str = "") -> http.client.HTTPResponse:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Cookie": self.cookie} if self.cookie else {}
        if method == "POST":
            headers["Origin"] = self.origin
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        connection.request(method, path, body=body.encode(), headers=headers)
        response = connection.getresponse()
        cookie = response.getheader("Set-Cookie")
        if cookie:
            self.cookie = cookie.split(";", 1)[0]
        response.body = response.read().decode()  # type: ignore[attr-defined]
        connection.close()
        return response

    def open(self) -> str:
        first = self.request("GET", f"/?token={TOKEN}")
        assert first.status == 303, first.status
        page = self.request("GET", "/")
        assert page.status == 200, page.status
        return page.body  # type: ignore[attr-defined,no-any-return]

    def submit(self, page: str, action: str, **fields: str) -> http.client.HTTPResponse:
        csrf = re.search(r"name='csrf_token' value='([^']+)'", page).group(1)  # type: ignore[union-attr]
        body = urllib.parse.urlencode({"csrf_token": csrf, **fields})
        return self.request("POST", action, body)
