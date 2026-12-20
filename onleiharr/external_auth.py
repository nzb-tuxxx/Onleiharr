from __future__ import annotations

from typing import TYPE_CHECKING, Callable
from urllib.parse import urlsplit

from onleiharr._vendor.onleihe import OnleiheAuthError

if TYPE_CHECKING:
    from playwright.sync_api import Page


# Stable selectors for the Munich library login form.
_SELECTOR_USERNAME = 'input[name="L#AUSW"]'
_SELECTOR_PASSWORD = 'input[name="LPASSW"]'
_SELECTOR_SUBMIT = 'input[name="LLOGIN"][type="submit"]'

# Recognized consent/allow labels (German), case-insensitive.
_CONSENT_LABELS = frozenset(
    {
        "zustimmen",
        "erlauben",
        "weiter",
    }
)

_MUNCHEN_HOST = "ssl.muenchen.de"


def login_origin(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
        ):
            return None
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        return parsed.scheme, parsed.hostname, port
    except ValueError:
        return None


def munich_login_handler(
    page: Page,
    *,
    username: str,
    password: str,
) -> None:
    """Fill and submit the Munich library login form.

    Supports at most one optional consent action using an explicit
    allowlist of German labels.
    """

    origin = login_origin(page.url)
    try:
        username_el = page.wait_for_selector(_SELECTOR_USERNAME)
    except Exception:
        raise OnleiheAuthError(
            "Munich login form is missing the username field"
        ) from None

    try:
        password_el = page.wait_for_selector(_SELECTOR_PASSWORD)
    except Exception:
        raise OnleiheAuthError(
            "Munich login form is missing the password field"
        ) from None

    try:
        submit_el = page.wait_for_selector(_SELECTOR_SUBMIT)
    except Exception:
        raise OnleiheAuthError(
            "Munich login form is missing the submit button"
        ) from None

    # The page can navigate while waiting for the form to appear.
    if origin is None or login_origin(page.url) != origin:
        raise OnleiheAuthError("Login page redirected to an unexpected origin")
    try:
        username_el.fill(username)
    except Exception:
        raise OnleiheAuthError(
            "Munich login form: could not fill username field"
        ) from None

    try:
        password_el.fill(password)
    except Exception:
        raise OnleiheAuthError(
            "Munich login form: could not fill password field"
        ) from None

    try:
        submit_el.click()
    except Exception:
        raise OnleiheAuthError(
            "Munich login form: could not submit the login form"
        ) from None

    if login_origin(page.url) != origin:
        return

    # Optional consent page: check all candidate buttons, click at most one.
    consent_buttons = page.query_selector_all('input[type="submit"], button, a')
    for btn in consent_buttons:
        try:
            label = btn.text_content()
            if not label:
                label = btn.get_attribute("value") or ""
            label = label.strip().casefold()
        except Exception:
            raise OnleiheAuthError("Could not inspect login consent") from None
        if label in _CONSENT_LABELS:
            try:
                btn.click()
            except Exception:
                raise OnleiheAuthError("Could not confirm login consent") from None
            break


def get_login_handler(authorization_url: str) -> Callable[..., None] | None:
    """Return a login handler if the URL matches a supported provider.

    Currently only ``ssl.muenchen.de`` (exact match, case-insensitive)
    is supported.  Subdomain tricks and suffix injections are rejected.
    """
    if login_origin(authorization_url) == ("https", _MUNCHEN_HOST, 443):
        return munich_login_handler
    return None
