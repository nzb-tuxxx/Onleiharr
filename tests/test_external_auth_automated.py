from unittest.mock import Mock

import pytest

from onleiharr import auth
from onleiharr._vendor.onleihe import OnleiheAuthError, OnleiheClient, SessionState


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://unknown.example.com",
        "http://ssl.muenchen.de",
        "https://ssl.muenchen.de:444",
        "https://ssl.muenchen.de.attacker.invalid",
        "https://user@ssl.muenchen.de",
    ],
)
def test_unsupported_provider_never_launches_browser(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    browser = Mock()
    monkeypatch.setattr(auth, "_run_external_login_browser", browser)
    monkeypatch.setattr(
        auth,
        "_external_login_request",
        lambda client: (endpoint, "https://library.invalid", "state"),
    )
    with pytest.raises(OnleiheAuthError, match="not supported"):
        auth.external_login_automated(Mock(), username="reader", password="dummy")
    browser.assert_not_called()


@pytest.mark.parametrize("success", [True, False])
def test_auto_login_passes_credentials_only_to_handler(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    success: bool,
) -> None:
    client = Mock(spec=OnleiheClient, host="library.invalid")
    client.get_login_method.return_value = {"loginType": "OPEN_ID"}
    client.build_open_id_authorization_url.return_value = (
        "https://ssl.muenchen.de/login?state=sensitive"
    )
    handler = Mock()
    browser = Mock(return_value=SessionState(access_token="ok"))
    if not success:
        browser.side_effect = OnleiheAuthError("browser failed")
    monkeypatch.setattr(auth, "get_login_handler", lambda url: handler)
    monkeypatch.setattr(auth, "_run_external_login_browser", browser)
    options = dict(
        username="reader", password="dummy-secret", headless=False, timeout_secs=60
    )
    if success:
        assert auth.external_login_automated(client, **options).access_token == "ok"
    else:
        with pytest.raises(OnleiheAuthError, match="browser failed"):
            auth.external_login_automated(client, **options)
    browser.assert_called_once()
    kwargs = browser.call_args.kwargs
    assert kwargs["client"] is client
    assert kwargs["headless"] is False
    assert kwargs["timeout_secs"] == 60
    assert "username" not in kwargs and "password" not in kwargs
    page = Mock()
    remaining, received = Mock(), Mock()
    kwargs["login_handler"](page, remaining, received)
    handler.assert_called_once_with(
        page, remaining, received, username="reader", password="dummy-secret"
    )
    stdout, stderr = capsys.readouterr()
    for secret in ("reader", "dummy-secret", "sensitive"):
        assert secret not in stdout + stderr + caplog.text
