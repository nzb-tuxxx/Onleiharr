import pytest


@pytest.mark.browser
def test_playwright_chromium_smoke() -> None:
    from importlib.metadata import version

    from playwright.sync_api import sync_playwright

    from onleiharr.auth import _find_system_browser

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, executable_path=_find_system_browser()
        )
        print(f"Playwright {version('playwright')}, Chromium {browser.version}")
        page = browser.new_page()
        page.set_content("<html><head><title>Smoke Test</title></head><body>ok</body></html>")
        assert page.title() == "Smoke Test"
        browser.close()


@pytest.mark.browser
def test_playwright_navigation_timeout_is_sanitized() -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    from onleiharr.auth import _navigation_failure

    error = PlaywrightTimeoutError("Timeout at https://library.invalid/?code=private")
    assert _navigation_failure(error) == "navigation timed out"
