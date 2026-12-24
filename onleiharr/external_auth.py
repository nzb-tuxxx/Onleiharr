from __future__ import annotations

from typing import TYPE_CHECKING, Callable
from urllib.parse import urlsplit

from onleiharr._vendor.onleihe import OnleiheAuthError

if TYPE_CHECKING:
    from playwright.sync_api import ElementHandle, Page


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
    remaining_ms: Callable[[], float],
    callback_received: Callable[[], bool],
    *,
    username: str,
    password: str,
) -> None:
    """Submit the Munich form and at most one optional consent action."""
    origin = login_origin(page.url)

    def field(selector: str, label: str) -> ElementHandle:
        timeout = remaining_ms()
        try:
            element = page.wait_for_selector(selector, timeout=timeout, strict=True)
        except Exception:
            raise OnleiheAuthError(
                f"Munich login form is missing the {label}"
            ) from None
        if element is None:
            raise OnleiheAuthError(f"Munich login form is missing the {label}")
        return element

    user = field(_SELECTOR_USERNAME, "username field")
    secret = field(_SELECTOR_PASSWORD, "password field")
    submit = field(_SELECTOR_SUBMIT, "submit button")

    def check_destination() -> None:
        # Use the browser-resolved URLs (including <base> and formaction).
        # Recheck after each fill because input handlers may change the form.
        try:
            target = submit.evaluate(
                """(button, [user, secret]) => {
                    const form = button.form;
                    if (!form || user.form !== form || secret.form !== form) return null;
                    return button.hasAttribute("formaction") ? button.formAction : form.action;
                }""",
                [user, secret],
            )
        except Exception:
            raise OnleiheAuthError(
                "Could not verify the login form destination"
            ) from None
        if (
            origin is None
            or login_origin(page.url) != origin
            or not target
            or login_origin(target) != origin
        ):
            raise OnleiheAuthError("Login form has an unexpected origin")

    for element, value, label in (
        (user, username, "username"),
        (secret, password, "password"),
    ):
        check_destination()
        timeout = remaining_ms()
        try:
            element.fill(value, timeout=timeout)
        except Exception:
            raise OnleiheAuthError(
                f"Munich login form: could not fill {label} field"
            ) from None

    check_destination()
    timeout = remaining_ms()
    try:
        submit.click(timeout=timeout)
    except Exception:
        raise OnleiheAuthError(
            "Munich login form: could not submit the login form"
        ) from None

    # Consent can arrive asynchronously. Return immediately on a direct callback.
    while not callback_received() and login_origin(page.url) == origin:
        remaining_ms()
        for button in page.query_selector_all('input[type="submit"], button, a'):
            if not button.is_visible():
                continue
            label = button.text_content() or button.get_attribute("value")
            if label and label.strip().casefold() in _CONSENT_LABELS:
                if callback_received() or login_origin(page.url) != origin:
                    return
                timeout = remaining_ms()
                try:
                    button.click(timeout=timeout)
                except Exception:
                    raise OnleiheAuthError("Could not confirm login consent") from None
                return
        page.wait_for_timeout(min(100, remaining_ms()))


def get_login_handler(authorization_url: str) -> Callable[..., None] | None:
    """Return a login handler if the URL matches a supported provider.

    Currently only ``ssl.muenchen.de`` (exact match, case-insensitive)
    is supported.  Subdomain tricks and suffix injections are rejected.
    """
    if login_origin(authorization_url) == ("https", _MUNCHEN_HOST, 443):
        return munich_login_handler
    return None
