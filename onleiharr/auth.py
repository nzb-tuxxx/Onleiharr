from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qs, urlsplit

from onleiharr._vendor.onleihe import OnleiheAuthError, OnleiheClient, SessionState
from onleiharr.external_auth import get_login_handler, login_origin

if TYPE_CHECKING:
    from playwright.sync_api import Page, PlaywrightContextManager


def _load_sync_playwright() -> Callable[[], PlaywrightContextManager] | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    return sync_playwright


def _find_system_browser() -> str | None:
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    return None


def _matches_redirect(url: str, redirect_url: str) -> bool:
    origin = login_origin(redirect_url)
    if origin is None or login_origin(url) != origin:
        return False
    return (urlsplit(url).path or "/") == (urlsplit(redirect_url).path or "/")


def _is_callback(url: str, redirect_url: str) -> bool:
    if not _matches_redirect(url, redirect_url):
        return False
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    return "code" in query or "error" in query


def default_session_path(config_path: Path) -> Path:
    return config_path.with_name("session.json")


def load_session(path: Path) -> SessionState:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OnleiheAuthError(
            f"Could not load external login session from {path}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise OnleiheAuthError("Invalid external login session")
    allowed = set(SessionState.__dataclass_fields__)
    return SessionState(**{key: value for key, value in data.items() if key in allowed})


def save_session(path: Path, session: SessionState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(asdict(session), handle, separators=(",", ":"))
        if os.name != "nt":
            temporary_path.chmod(0o600)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _complete_external_login(
    client: OnleiheClient,
    *,
    callback_url: str,
    expected_state: str,
    redirect_url: str,
) -> SessionState:
    if not _matches_redirect(callback_url, redirect_url) or not _matches_redirect(
        redirect_url, f"https://{client.host}"
    ):
        raise OnleiheAuthError(
            "Redirect URL does not belong to the configured Onleihe host"
        )
    query = parse_qs(urlsplit(callback_url).query, keep_blank_values=True)
    if query.get("state") != [expected_state]:
        raise OnleiheAuthError("OpenID redirect state does not match")
    codes = query.get("code", [])
    if "error" in query or len(codes) != 1 or not codes[0]:
        raise OnleiheAuthError("OpenID authorization failed")
    code = codes[0]
    return client.login_open_id(code, redirect_url=redirect_url)


def _external_login_request(client: OnleiheClient) -> tuple[str, str, str]:
    method = client.get_login_method()
    if method.get("loginType") != "OPEN_ID":
        raise OnleiheAuthError(
            f"Library login type is {method.get('loginType')!r}, not OPEN_ID"
        )
    redirect_url = f"https://{client.host}"
    expected_state = secrets.token_urlsafe(24)
    authorization_url = client.build_open_id_authorization_url(
        method, redirect_url=redirect_url, state=expected_state
    )
    return authorization_url, redirect_url, expected_state


def _navigation_failure(exc: Exception) -> str:
    """Expose only fixed categories. Browser messages can contain credentials."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    except ImportError:
        PlaywrightTimeoutError = TimeoutError

    if isinstance(exc, PlaywrightTimeoutError):
        return "navigation timed out"
    for code, reason in (
        ("net::ERR_CONNECTION_REFUSED", "connection refused"),
        ("net::ERR_NAME_NOT_RESOLVED", "DNS resolution failed"),
        ("net::ERR_CONNECTION_RESET", "connection reset"),
        ("net::ERR_ABORTED", "navigation aborted"),
        ("net::ERR_CERT_", "certificate error"),
    ):
        if code in str(exc):
            return reason
    return "browser error"


def _run_external_login_browser(
    authorization_url: str,
    redirect_url: str,
    expected_state: str,
    headless: bool,
    timeout_secs: float,
    login_handler: (
        Callable[[Page, Callable[[], float], Callable[[], bool]], None] | None
    ) = None,
    *,
    client: OnleiheClient,
) -> SessionState:
    sync_pw = _load_sync_playwright()
    if sync_pw is None:
        raise OnleiheAuthError(
            "External login needs Playwright. Install with: pipx inject onleiharr playwright"
        )

    callback_url: str | None = None

    def intercept(event: dict[str, Any]) -> None:
        nonlocal callback_url
        request_id = event["requestId"]
        candidate = event["request"]["url"]
        if not _is_callback(candidate, redirect_url):
            session.send("Fetch.continueRequest", {"requestId": request_id})
            return
        # A local empty response lets navigation finish without sending the
        # one-time code to the web app or running its JavaScript.
        if callback_url is None:
            callback_url = candidate
        session.send(
            "Fetch.fulfillRequest",
            {"requestId": request_id, "responseCode": 200, "body": ""},
        )

    deadline = time.monotonic() + timeout_secs

    def remaining_ms() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OnleiheAuthError("Timed out waiting for the external login callback")
        return remaining * 1000

    try:
        with sync_pw() as playwright:
            launch_timeout = remaining_ms()
            try:
                browser = playwright.chromium.launch(
                    executable_path=_find_system_browser(),
                    headless=headless,
                    timeout=launch_timeout,
                )
            except Exception:
                raise OnleiheAuthError(
                    "Failed to launch browser. Install Chromium or Google Chrome "
                    "or run 'python -m playwright install chromium'."
                ) from None
            try:
                page = browser.new_page(service_workers="block")
                # Unlike page.route(), Chromium Fetch pauses each HTTP redirect.
                session = page.context.new_cdp_session(page)
                session.on("Fetch.requestPaused", intercept)
                session.send(
                    "Fetch.enable",
                    {
                        "patterns": [
                            {"resourceType": "Document", "requestStage": "Request"}
                        ]
                    },
                )
                navigation_timeout = remaining_ms()
                try:
                    page.goto(authorization_url, timeout=navigation_timeout)
                except Exception as exc:
                    if callback_url is None:
                        raise OnleiheAuthError(
                            f"Failed to navigate to authorization URL: {_navigation_failure(exc)} "
                            f"({navigation_timeout:.0f} ms remaining at navigation start)"
                        ) from None

                if login_handler is not None and callback_url is None:
                    origin = login_origin(authorization_url)
                    if origin is None or login_origin(page.url) != origin:
                        raise OnleiheAuthError(
                            "Login page redirected to an unexpected origin"
                        )

                    def callback_received() -> bool:
                        return callback_url is not None or _is_callback(
                            page.url, redirect_url
                        )

                    login_handler(page, remaining_ms, callback_received)

                while callback_url is None:
                    if _is_callback(page.url, redirect_url):
                        callback_url = page.url
                        break
                    page.wait_for_timeout(min(200, remaining_ms()))
            finally:
                browser.close()
    except OnleiheAuthError:
        raise
    except Exception:
        # Playwright errors can include credentials, URL parameters and page text.
        raise OnleiheAuthError("External browser login failed") from None

    return _complete_external_login(
        client,
        callback_url=callback_url,
        expected_state=expected_state,
        redirect_url=redirect_url,
    )


def external_login_manual(client: OnleiheClient, *, input_func=input) -> SessionState:
    authorization_url, redirect_url, expected_state = _external_login_request(client)
    print("Open the following URL in a browser on your local workstation.")
    print(
        "Before logging in, disable JavaScript for this browser tab (for example through DevTools)."
    )
    print(
        "This prevents the Onleihe web app from consuming the one-time authorization code."
    )
    print(authorization_url)
    callback_url = input_func(
        "After the redirect, paste the complete https://...onleihe.de/?code=... URL: "
    ).strip()
    return _complete_external_login(
        client,
        callback_url=callback_url,
        expected_state=expected_state,
        redirect_url=redirect_url,
    )


def external_login_browser(
    client: OnleiheClient,
    *,
    timeout_secs: float = 300.0,
) -> SessionState:
    authorization_url, redirect_url, expected_state = _external_login_request(client)
    print("Open this URL in a browser and complete the library login:")
    print(authorization_url)
    return _run_external_login_browser(
        authorization_url,
        redirect_url,
        expected_state,
        headless=False,
        timeout_secs=timeout_secs,
        login_handler=None,
        client=client,
    )


def external_login_automated(
    client: OnleiheClient,
    *,
    username: str,
    password: str,
    headless: bool = True,
    timeout_secs: float = 120.0,
) -> SessionState:
    """Perform exactly one unattended OIDC login for a supported provider.

    Selects a handler by HTTPS origin.  If no handler exists for the
    provider, raises ``OnleiheAuthError`` before launching a browser.
    """
    authorization_url, redirect_url, expected_state = _external_login_request(client)

    handler = get_login_handler(authorization_url)
    if handler is None:
        raise OnleiheAuthError(
            "Automated login is not supported for this unknown provider"
        )

    def _handler(
        page: Page,
        remaining_ms: Callable[[], float],
        callback_received: Callable[[], bool],
    ) -> None:
        handler(
            page, remaining_ms, callback_received, username=username, password=password
        )

    return _run_external_login_browser(
        authorization_url,
        redirect_url,
        expected_state,
        headless=headless,
        timeout_secs=timeout_secs,
        login_handler=_handler,
        client=client,
    )
