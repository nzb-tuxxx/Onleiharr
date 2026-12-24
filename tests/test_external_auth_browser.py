"""Exercise a local HTML login and consent redirect with real Chromium."""

from __future__ import annotations

import json
import threading
import traceback
from collections.abc import Iterator
from functools import partial
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx2
import pytest

from onleiharr._vendor.onleihe import OnleiheAuthError, OnleiheClient
from onleiharr.auth import _run_external_login_browser
from onleiharr.external_auth import munich_login_handler

pytestmark = pytest.mark.browser

FORM = b"""
<form method="post" action="/login">
  <input name="L#AUSW" type="text" />
  <input name="LPASSW" type="password" />
  <input name="LLOGIN" type="submit" value="Einloggen" />
</form>
"""
REDIRECT = "https://library.invalid"


@pytest.fixture
def provider() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            pages = {
                "/login?code=unrelated": FORM,
                "/readonly": FORM.replace(
                    b'type="password"', b'type="password" readonly'
                ),
                "/foreign": FORM.replace(
                    b'action="/login"', b'action="http://127.0.0.1:1/login"'
                ),
                "/override": FORM.replace(
                    b'name="LLOGIN"',
                    b'name="LLOGIN" formaction="http://127.0.0.1:1/login"',
                ),
                "/changed": FORM.replace(
                    b'name="LPASSW"',
                    b'''name="LPASSW" oninput="this.form.action='http://127.0.0.1:1/'"''',
                ),
                "/unknown": b"<form><input name='other'></form>",
                "/consent": b"""
                    <a href="/help">Hilfe</a>
                    <form action="https://library.invalid/" method="get">
                        <input type="hidden" name="code" value="one-time-code">
                        <input type="hidden" name="state" value="test-state">
                        <script>
                            setTimeout(() => {
                                const button = document.createElement('input');
                                button.type = 'submit';
                                button.value = 'Zustimmen';
                                document.forms[0].appendChild(button);
                            }, 350);
                        </script>
                    </form>""",
            }
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(pages.get(self.path, b""))

        def do_POST(self) -> None:
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if parse_qs(data.decode()) != {
                "L#AUSW": ["reader"],
                "LPASSW": ["dummy-secret"],
                "LLOGIN": ["Einloggen"],
            }:
                self.send_error(400)
                return
            self.send_response(302)
            self.send_header("Location", "/consent")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Exercise the actual HTTP listener before starting the browser clock.
            probe = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                probe.request("GET", "/login?code=unrelated")
                with probe.getresponse() as response:
                    assert response.status == 200
                    assert response.read() == FORM
            finally:
                probe.close()
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("state", ["test-state", "wrong-state"])
def test_oidc_exchange(provider: str, state: str) -> None:
    sessions = []
    exchanges = []

    def exchange(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/user-application/v1/auth/login"
        exchanges.append(json.loads(request.content))
        return httpx2.Response(
            200, json={"accessToken": "token", "refreshToken": "refresh"}
        )

    with httpx2.Client(transport=httpx2.MockTransport(exchange)) as http:
        client = OnleiheClient(
            host="library.invalid",
            library_id="lib",
            onleihe_id="oid",
            client=http,
            session_callback=sessions.append,
        )
        run = partial(
            _run_external_login_browser,
            authorization_url=provider + "/login?code=unrelated",
            redirect_url=REDIRECT,
            expected_state=state,
            headless=True,
            timeout_secs=30,
            login_handler=partial(
                munich_login_handler, username="reader", password="dummy-secret"
            ),
            client=client,
        )
        if state == "wrong-state":
            with pytest.raises(OnleiheAuthError, match="state"):
                run()
            assert not sessions and not exchanges
        else:
            assert run().access_token == "token"
            assert sessions == [client.session]
            assert exchanges == [
                {
                    "openIdCode": "one-time-code",
                    "openIdRedirectURL": REDIRECT,
                    "libraryId": "lib",
                    "onleiheId": "oid",
                }
            ]


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("/readonly", "fill password"),
        ("/unknown", "missing the username"),
        ("/foreign", "unexpected origin"),
        ("/override", "unexpected origin"),
        ("/changed", "unexpected origin"),
    ],
)
def test_bad_form(
    provider: str, path: str, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    with OnleiheClient(host="library.invalid") as client:
        with pytest.raises(OnleiheAuthError, match=message) as error:
            _run_external_login_browser(
                authorization_url=provider + path,
                redirect_url=REDIRECT,
                expected_state="test-state",
                headless=True,
                timeout_secs=5,
                login_handler=partial(
                    munich_login_handler, username="reader", password="dummy-secret"
                ),
                client=client,
            )
    assert (
        "dummy-secret"
        not in "".join(traceback.format_exception(error.value)) + caplog.text
    )


def test_http_redirect_cannot_consume_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real 302 must be intercepted before the callback server sees the code."""
    from onleiharr import auth

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/?code=one-time&state=test-state")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<script>fetch('/redeem')</script>")

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"

        def exchange(
            client: OnleiheClient, *, callback_url: str, **kwargs: str
        ) -> auth.SessionState:
            assert callback_url == origin + "/?code=one-time&state=test-state"
            return auth.SessionState(access_token="ok")

        # Only the final exchange is simulated because real Onleihe requires HTTPS.
        monkeypatch.setattr(auth, "_complete_external_login", exchange)
        try:
            with OnleiheClient(host="library.invalid") as client:
                session = _run_external_login_browser(
                    origin + "/start", origin, "test-state", True, 10, client=client
                )
            assert session.access_token == "ok"
        finally:
            server.shutdown()
            thread.join()
    assert [path for path in requests if path != "/favicon.ico"] == ["/start"]
