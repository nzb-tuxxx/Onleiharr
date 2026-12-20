from unittest.mock import Mock, call

import pytest

from onleiharr._vendor.onleihe import OnleiheAuthError
from onleiharr.external_auth import get_login_handler, munich_login_handler


@pytest.fixture
def form() -> Mock:
    page = Mock(url="https://ssl.muenchen.de/login")
    page.wait_for_selector.side_effect = [page.username, page.password, page.submit]
    page.query_selector_all.return_value = []
    return page


def test_munich_form_fields(form: Mock) -> None:
    munich_login_handler(form, username="reader", password="dummy")
    assert form.wait_for_selector.call_args_list == [
        call('input[name="L#AUSW"]'),
        call('input[name="LPASSW"]'),
        call('input[name="LLOGIN"][type="submit"]'),
    ]
    form.username.fill.assert_called_once_with("reader")
    form.password.fill.assert_called_once_with("dummy")
    form.submit.click.assert_called_once()


def test_only_first_recognized_consent_is_clicked(form: Mock) -> None:
    help_link, consent, other = Mock(), Mock(), Mock()
    help_link.text_content.return_value = "Hilfe"
    consent.text_content.return_value = " zUSTIMMEN "
    other.text_content.return_value = "Weiter"
    form.query_selector_all.return_value = [help_link, consent, other]
    munich_login_handler(form, username="reader", password="dummy")
    consent.click.assert_called_once()
    help_link.click.assert_not_called()
    other.click.assert_not_called()


def test_redirect_during_form_load_prevents_fill(form: Mock) -> None:
    def redirect(selector: str) -> Mock:
        form.url = "https://other.invalid"
        return form.username

    form.wait_for_selector.side_effect = redirect
    with pytest.raises(OnleiheAuthError, match="origin"):
        munich_login_handler(form, username="reader", password="dummy")
    form.username.fill.assert_not_called()


@pytest.mark.parametrize("position", range(3))
def test_missing_field(form: Mock, position: int) -> None:
    form.wait_for_selector.side_effect = [Mock() for _ in range(position)] + [
        TimeoutError()
    ]
    with pytest.raises(OnleiheAuthError, match="missing"):
        munich_login_handler(form, username="reader", password="dummy")
    form.username.fill.assert_not_called()


@pytest.mark.parametrize(
    "url", ["https://ssl.muenchen.de", "https://SSL.MUENCHEN.DE:443/login"]
)
def test_munich_provider(url: str) -> None:
    assert get_login_handler(url) is munich_login_handler


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///tmp/provider",
        "about:blank",
        "https://ssl.muenchen.de:bad",
        "https://evil-ssl.muenchen.de",
    ],
)
def test_registry_rejects_invalid_origins(url: str) -> None:
    assert get_login_handler(url) is None
