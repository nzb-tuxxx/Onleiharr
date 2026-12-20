from unittest.mock import Mock, call

import pytest

from onleiharr._vendor.onleihe import OnleiheAuthError
from onleiharr.external_auth import get_login_handler, munich_login_handler


@pytest.fixture
def form() -> Mock:
    page = Mock(url="https://ssl.muenchen.de/login")
    page.wait_for_selector.side_effect = [page.username, page.password, page.submit]
    page.submit.evaluate.return_value = page.url
    page.query_selector_all.return_value = []
    return page


def test_munich_form_fields(form: Mock) -> None:
    munich_login_handler(
        form, lambda: 1000, lambda: True, username="reader", password="dummy"
    )
    assert form.wait_for_selector.call_args_list == [
        call('input[name="L#AUSW"]', timeout=1000, strict=True),
        call('input[name="LPASSW"]', timeout=1000, strict=True),
        call('input[name="LLOGIN"][type="submit"]', timeout=1000, strict=True),
    ]
    form.username.fill.assert_called_once_with("reader", timeout=1000)
    form.password.fill.assert_called_once_with("dummy", timeout=1000)
    form.submit.click.assert_called_once()


def test_only_first_recognized_consent_is_clicked(form: Mock) -> None:
    help_link, consent, other = Mock(), Mock(), Mock()
    help_link.text_content.return_value = "Hilfe"
    consent.text_content.return_value = " zUSTIMMEN "
    other.text_content.return_value = "Weiter"
    form.query_selector_all.return_value = [help_link, consent, other]
    munich_login_handler(
        form, lambda: 1000, lambda: False, username="reader", password="dummy"
    )
    consent.click.assert_called_once()
    help_link.click.assert_not_called()
    other.click.assert_not_called()


def test_redirect_during_form_load_prevents_fill(form: Mock) -> None:
    def redirect(selector: str, **kwargs: object) -> Mock:
        form.url = "https://other.invalid"
        return form.submit

    form.wait_for_selector.side_effect = redirect
    with pytest.raises(OnleiheAuthError, match="origin"):
        munich_login_handler(
            form, lambda: 1000, lambda: True, username="reader", password="dummy"
        )
    form.username.fill.assert_not_called()


@pytest.mark.parametrize("position", range(3))
def test_missing_field(form: Mock, position: int) -> None:
    form.wait_for_selector.side_effect = [Mock() for _ in range(position)] + [
        TimeoutError()
    ]
    with pytest.raises(OnleiheAuthError, match="missing"):
        munich_login_handler(
            form, lambda: 1000, lambda: True, username="reader", password="dummy"
        )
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


def test_foreign_submission_rejected_before_fill(form: Mock) -> None:
    form.submit.evaluate.return_value = "https://other.invalid/login"
    with pytest.raises(OnleiheAuthError, match="origin"):
        munich_login_handler(
            form, lambda: 1000, lambda: False, username="reader", password="dummy"
        )
    form.username.fill.assert_not_called()
    form.password.fill.assert_not_called()
    form.submit.click.assert_not_called()


def test_remaining_time_is_recomputed_for_each_operation(form: Mock) -> None:
    consent = Mock()
    consent.text_content.return_value = "Weiter"
    form.query_selector_all.return_value = [consent]
    remaining = Mock(side_effect=[900, 800, 700, 600, 500, 400, 300, 200])
    munich_login_handler(
        form, remaining, lambda: False, username="reader", password="dummy"
    )
    assert [
        args.kwargs["timeout"] for args in form.wait_for_selector.call_args_list
    ] == [900, 800, 700]
    form.username.fill.assert_called_once_with("reader", timeout=600)
    form.password.fill.assert_called_once_with("dummy", timeout=500)
    form.submit.click.assert_called_once_with(timeout=400)
    consent.click.assert_called_once_with(timeout=200)


def test_consent_wait_stops_on_callback(form: Mock) -> None:
    callback = Mock(side_effect=[False, True])
    munich_login_handler(
        form, lambda: 50, callback, username="reader", password="dummy"
    )
    form.wait_for_timeout.assert_called_once_with(50)
    form.query_selector_all.assert_called_once()


def test_expired_deadline_stops_before_password(form: Mock) -> None:
    remaining = Mock(side_effect=[900, 800, 700, 600, OnleiheAuthError("Timed out")])
    with pytest.raises(OnleiheAuthError, match="Timed out"):
        munich_login_handler(
            form, remaining, lambda: False, username="reader", password="dummy"
        )
    form.password.fill.assert_not_called()
    form.submit.click.assert_not_called()
