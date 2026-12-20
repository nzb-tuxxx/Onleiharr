import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-browser",
        action="store_true",
        default=False,
        help="Run tests marked with @pytest.mark.browser",
    )
    parser.addoption(
        "--system-browser",
        action="store_true",
        help="Use installed Chromium or Chrome instead of Playwright Chromium",
    )
    parser.addoption(
        "--run-private-live",
        action="store_true",
        default=False,
        help="Run tests marked with @pytest.mark.private_live",
    )
    parser.addoption(
        "--run-invasive-live",
        action="store_true",
        default=False,
        help="Run tests marked with @pytest.mark.invasive_live",
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    marker_names = {m.name for m in item.iter_markers()}

    if "browser" in marker_names:
        if not item.config.getoption("--run-browser"):
            pytest.skip("Use --run-browser to run browser tests")

    if "private_live" in marker_names:
        if not item.config.getoption("--run-private-live"):
            pytest.skip("Use --run-private-live to run private live tests")

    if "invasive_live" in marker_names:
        if not item.config.getoption("--run-invasive-live"):
            pytest.skip("Use --run-invasive-live to run invasive live tests")


@pytest.fixture(autouse=True)
def browser_executable(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.node.get_closest_marker("browser") is None:
        return

    from onleiharr import auth

    if request.config.getoption("--system-browser"):
        if auth._find_system_browser() is None:
            pytest.fail("--system-browser requires a system Chromium or Chrome")
    else:
        monkeypatch.setattr(auth, "_find_system_browser", lambda: None)
