from __future__ import annotations

import stat
from collections.abc import Callable
from unittest.mock import MagicMock, Mock

import pytest

from onleiharr import auth
from onleiharr._vendor.onleihe import OnleiheAuthError, SessionState
from onleiharr.auth import (
    _run_external_login_browser,
    external_login_browser,
    external_login_manual,
    load_session,
    save_session,
)


def test_session_round_trip_uses_private_file(tmp_path):
    path = tmp_path / "session.json"
    session = SessionState(
        access_token="access",
        refresh_token="refresh",
        user_id="user-id",
        profile_id="master",
        library_id="library-id",
        onleihe_id="onleihe-id",
    )

    save_session(path, session)

    assert load_session(path) == session
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_manual_external_login_validates_pasted_callback(monkeypatch):
    class FakeClient:
        host = "muenchen.onleihe.de"

        def get_login_method(self):
            return {"loginType": "OPEN_ID"}

        def build_open_id_authorization_url(self, method, *, redirect_url, state):
            assert redirect_url == "https://muenchen.onleihe.de"
            return f"https://provider.invalid/authorize?state={state}"

        def login_open_id(self, code, *, redirect_url):
            assert code == "authorization-code"
            assert redirect_url == "https://muenchen.onleihe.de"
            return SessionState(access_token="access")

    monkeypatch.setattr(
        "onleiharr.auth.secrets.token_urlsafe", lambda size: "expected-state"
    )
    session = external_login_manual(
        FakeClient(),  # type: ignore[arg-type]
        input_func=lambda prompt: (
            "https://muenchen.onleihe.de/?code=authorization-code&state=expected-state"
        ),
    )
    assert session.access_token == "access"


def test_external_login_browser_wrapper_is_headless_false_without_handler(monkeypatch):
    called_kwargs = {}

    def fake_run(
        authorization_url,
        redirect_url,
        expected_state,
        headless,
        timeout_secs,
        login_handler,
        *,
        client=None,
    ):
        called_kwargs["headless"] = headless
        called_kwargs["login_handler"] = login_handler
        return SessionState(access_token="tok")

    monkeypatch.setattr("onleiharr.auth._run_external_login_browser", fake_run)
    monkeypatch.setattr(
        "onleiharr.auth._external_login_request",
        lambda client: ("auth-url", "https://example.com", "state"),
    )

    class FakeClient:
        host = "example.com"

    external_login_browser(FakeClient())  # type: ignore[arg-type]

    assert called_kwargs["headless"] is False
    assert called_kwargs["login_handler"] is None


PROVIDER = "https://ssl.muenchen.de/login"
REDIRECT = "https://library.invalid"
CALLBACK = REDIRECT + "/?code=one-time&state=state"


BrowserLogin = tuple[Callable, MagicMock, MagicMock, Mock]


@pytest.fixture
def browser_login(monkeypatch: pytest.MonkeyPatch) -> BrowserLogin:
    context = MagicMock()
    launch = context.__enter__.return_value.chromium.launch
    browser = launch.return_value
    page = browser.new_page.return_value
    page.url = PROVIDER
    monkeypatch.setattr(auth, "_load_sync_playwright", lambda: lambda: context)
    client = Mock(host="library.invalid")
    client.login_open_id.return_value = SessionState(access_token="ok")

    def login(handler: Callable | None = None, timeout: float = 1) -> SessionState:
        return _run_external_login_browser(
            PROVIDER, REDIRECT, "state", True, timeout, handler, client=client
        )

    return login, launch, page, client


@pytest.mark.parametrize("executable", [None, "/usr/bin/chromium"])
def test_browser_intercepts_only_correct_callback(
    browser_login: BrowserLogin, monkeypatch: pytest.MonkeyPatch, executable: str | None
) -> None:
    login, launch, page, client = browser_login
    monkeypatch.setattr(auth, "_find_system_browser", lambda: executable)

    def handle(current: MagicMock, remaining: Callable, received: Callable) -> None:
        current.goto.assert_called_once()
        session = current.context.new_cdp_session.return_value
        intercept = session.on.call_args.args[1]
        for url in (
            "https://other.invalid/?code=unrelated",
            REDIRECT + "/asset?error=irrelevant",
            REDIRECT + ":444/?code=wrong-port",
            "http://library.invalid/?code=insecure",
            REDIRECT + ":invalid/?code=invalid",
        ):
            intercept({"requestId": "other", "request": {"url": url}})
            session.send.assert_called_with(
                "Fetch.continueRequest", {"requestId": "other"}
            )
        intercept({"requestId": "callback", "request": {"url": CALLBACK}})
        session.send.assert_called_with(
            "Fetch.fulfillRequest",
            {"requestId": "callback", "responseCode": 200, "body": ""},
        )

    handler = Mock(side_effect=handle)
    assert login(handler).access_token == "ok"
    handler.assert_called_once()
    assert handler.call_args.args[0] is page
    assert launch.call_args.kwargs["executable_path"] == executable
    assert launch.call_args.kwargs["headless"]
    client.login_open_id.assert_called_once_with("one-time", redirect_url=REDIRECT)
    launch.return_value.close.assert_called_once()


def test_browser_ignores_unrelated_page_until_redirect(
    browser_login: BrowserLogin,
) -> None:
    login, _, page, client = browser_login
    page.url = "https://other.invalid/?error=unrelated"
    page.wait_for_timeout.side_effect = lambda ms: setattr(page, "url", CALLBACK)
    login()
    client.login_open_id.assert_called_once_with("one-time", redirect_url=REDIRECT)


def test_navigation_redirect_observed_before_page_changes(
    browser_login: BrowserLogin,
) -> None:
    login, _, page, client = browser_login

    def redirect(url: str, **kwargs: object) -> None:
        session = page.context.new_cdp_session.return_value
        session.on.call_args.args[1](
            {"requestId": "redirect", "request": {"url": CALLBACK}}
        )

    page.goto.side_effect = redirect
    handler = Mock()
    login(handler)
    handler.assert_not_called()
    client.login_open_id.assert_called_once()


def test_origin_change_stops_before_credentials(browser_login: BrowserLogin) -> None:
    login, launch, page, client = browser_login
    page.url = "https://other.invalid/login"
    handler = Mock()
    with pytest.raises(OnleiheAuthError, match="unexpected origin"):
        login(handler)
    handler.assert_not_called()
    client.login_open_id.assert_not_called()
    launch.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    "url",
    [
        "https://wrong.invalid/?code=dummy&state=state",
        REDIRECT + "/other?code=dummy&state=state",
        REDIRECT + "/?code=dummy&state=wrong",
        REDIRECT + "/?error=dummy&state=state&error_description=private",
    ],
)
def test_bad_callbacks_never_exchange_codes(url: str) -> None:
    client = Mock(host="library.invalid")
    with pytest.raises(OnleiheAuthError) as exc:
        auth._complete_external_login(
            client, callback_url=url, expected_state="state", redirect_url=REDIRECT
        )
    assert "private" not in str(exc.value)
    client.login_open_id.assert_not_called()


def test_missing_playwright(
    browser_login: BrowserLogin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "_load_sync_playwright", lambda: None)
    with pytest.raises(OnleiheAuthError, match="Playwright"):
        browser_login[0]()


@pytest.mark.parametrize("phase", ["launch", "goto", "handler", "timeout"])
def test_browser_failure_closes_resources(
    browser_login: BrowserLogin, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    login, launch, page, client = browser_login
    handler = Mock()
    if phase == "timeout":
        ticks = iter([0, 0, 0, 0, 2])
        monkeypatch.setattr(auth, "time", Mock(monotonic=lambda: next(ticks)))
    else:
        {"launch": launch, "goto": page.goto, "handler": handler}[phase].side_effect = (
            RuntimeError("private")
        )
    with pytest.raises(OnleiheAuthError) as exc:
        login(handler)
    assert "private" not in str(exc.value)
    if phase == "timeout":
        assert "Timed out" in str(exc.value)
    if phase != "launch":
        launch.return_value.close.assert_called_once()
    client.login_open_id.assert_not_called()


def test_deadline_before_navigation_is_preserved(
    browser_login: BrowserLogin, monkeypatch: pytest.MonkeyPatch
) -> None:
    login, _, page, _ = browser_login
    monkeypatch.setattr(auth, "time", Mock(monotonic=Mock(side_effect=[0, 0, 2])))
    with pytest.raises(OnleiheAuthError, match="Timed out waiting"):
        login()
    page.goto.assert_not_called()


def test_navigation_error_is_sanitized(
    browser_login: BrowserLogin, monkeypatch: pytest.MonkeyPatch
) -> None:
    login, _, page, _ = browser_login
    monkeypatch.setattr(auth, "time", Mock(monotonic=Mock(side_effect=[0, 0, 0.25])))
    page.goto.side_effect = RuntimeError(
        "net::ERR_CONNECTION_REFUSED at https://library.invalid/?code=private"
    )
    with pytest.raises(OnleiheAuthError, match="connection refused") as error:
        login()
    assert "750 ms remaining" in str(error.value)
    assert "private" not in str(error.value)
    assert "library.invalid" not in str(error.value)
