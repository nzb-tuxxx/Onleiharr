from __future__ import annotations

import ast
import inspect
import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

from onleiharr import cli, gourou, notifications
from onleiharr._vendor.onleihe import MediaItem, OnleiheAPIError, OnleiheAuthError
from onleiharr.config import LOG_LEVELS, AppConfig, load_config
from onleiharr.notifications import forward_logs


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    path = tmp_path / "watch.toml"
    path.write_text("""
[credentials]
host = "example.onleihe.de"
onleihe_id = "oid"
library_id = "lid"
username = "user"
password = "secret"
""")
    return load_config(path, env={})


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> Mock:
    apobj = Mock()
    monkeypatch.setattr(cli, "build_apprise", lambda config: apobj)
    return apobj


@pytest.mark.parametrize("threshold", [*LOG_LEVELS, "OFF"])
def test_threshold_and_cleanup(threshold: str, target: Mock) -> None:
    package = logging.getLogger("onleiharr")
    before = package.level, package.handlers.copy()
    with forward_logs(target, threshold):
        for level in LOG_LEVELS:
            cli.logger.log(getattr(logging, level), "Watcher status")
    expected = [] if threshold == "OFF" else LOG_LEVELS[LOG_LEVELS.index(threshold) :]
    assert [call.kwargs["title"] for call in target.notify.call_args_list] == [
        f"Onleiharr: {level}" for level in expected
    ]
    assert (package.level, package.handlers) == before


def test_independent_console_level(
    target: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    cli.setup_logging("ERROR")
    with forward_logs(target, "DEBUG"):
        cli.logger.debug("Polling")
        cli.logger.error("Failed")
    assert target.notify.call_count == 2
    output = capsys.readouterr().err
    assert "Polling" not in output
    assert "Failed" in output


def test_diagnostics_are_redacted_and_deduplicated(
    target: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = Mock(return_value=10)
    monkeypatch.setattr(notifications, "time", Mock(monotonic=now))
    with forward_logs(target, "DEBUG"):
        logging.getLogger("apprise").error("external")
        notifications.logger.error("internal")
        cli.logger.error("delivery problem", extra={"local_only": True})
        for instant in (10, 909, 910):
            now.return_value = instant
            try:
                raise ValueError("private traceback")
            except ValueError as exc:
                cli.logger.exception(
                    "Failure %d < %d for %s: %s", 1, 2, "https://secret", exc
                )
        cli.logger.critical("Stopped")
        cli.logger.critical("Stopped")
    assert [call.kwargs["body"] for call in target.notify.call_args_list] == [
        "Failure 1 &lt; 2 for …: …",
        "Failure 1 &lt; 2 for …: …",
        "Stopped",
        "Stopped",
    ]


def test_delivery_failure_is_local(
    target: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(**kwargs: str) -> None:
        cli.logger.error("Nested log")
        raise RuntimeError("private destination")

    target.notify.side_effect = fail
    with forward_logs(target, "DEBUG"):
        cli.logger.error("Failed")
    target.notify.assert_called_once()
    assert "private destination" not in caplog.text
    assert "Apprise delivery failed" in caplog.text


@pytest.mark.parametrize("auth", ["open_id", "upa"])
def test_final_auth_failure(
    config: AppConfig, target: Mock, monkeypatch: pytest.MonkeyPatch, auth: str
) -> None:
    config.credentials.auth_type = auth
    config.notification.events = frozenset()
    client = Mock()
    client.maintenance_active.return_value = False
    client.login.side_effect = OnleiheAuthError("private token")
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    with pytest.raises(OnleiheAuthError):
        cli.run_loop(config, cli.build_parser().parse_args(["watch", "--once"]))
    target.notify.assert_called_once()
    body = target.notify.call_args.kwargs["body"]
    assert "private token" not in body
    assert ("--login" if auth == "open_id" else "UPA") in body
    client.close.assert_called_once()


@pytest.mark.parametrize("error", [RuntimeError, OnleiheAPIError, cli.ConfigError])
def test_fatal_error_preserved(
    config: AppConfig,
    target: Mock,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    monkeypatch.setattr(cli, "_watch", Mock(side_effect=error("private")))
    with pytest.raises(error, match="private"):
        cli.run_loop(config, cli.build_parser().parse_args(["watch"]))
    target.notify.assert_called_once()
    assert target.notify.call_args.kwargs["title"] == "Onleiharr: CRITICAL"
    assert "private" not in target.notify.call_args.kwargs["body"]


@pytest.mark.parametrize("use_cli", [True, False])
def test_startup_test_before_login(
    config: AppConfig, target: Mock, monkeypatch: pytest.MonkeyPatch, use_cli: bool
) -> None:
    config.notification.log_level = "OFF"
    config.notification.events = frozenset()
    config.notification.test_notification = not use_cli
    args = cli.build_parser().parse_args(["watch", "--test-notification"] if use_cli else ["watch"])

    def login(*args: object) -> None:
        target.notify.assert_called_once()
        raise OnleiheAuthError("expired")

    monkeypatch.setattr(cli, "_watch", login)
    with pytest.raises(OnleiheAuthError):
        cli.run_loop(config, args)
    target.notify.assert_called_once()
    assert target.notify.call_args.kwargs["title"] == "Onleiharr: Test"


@pytest.mark.parametrize("enabled", [False, True])
def test_my_media_download_is_independent(
    config: AppConfig, target: Mock, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    config.notification.events = frozenset(
        {"my_media_download"} if enabled else {"new_media"}
    )
    client = Mock(host="example.org")
    client.get_my_media_items.return_value = [
        MediaItem("id", "id", "Title", None, "E_BOOK", acsm_url="private")
    ]
    downloaded: set[str] = set()
    monkeypatch.setattr(
        cli, "download_acsm_with_gourou", Mock(return_value=(True, None))
    )
    for _ in range(2):
        cli.process_my_media_downloads(
            client, config, target, Mock(), downloaded, seed_only=False
        )
    assert downloaded == {"id"}
    assert target.notify.call_count == int(enabled)


def test_failed_seed_and_acsm_propagate_auth(
    config: AppConfig, target: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Mock()
    client.maintenance_active.return_value = False
    client.get_my_media_items.side_effect = OnleiheAuthError("expired")
    client.download_acsm.side_effect = OnleiheAuthError("expired")
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: Mock())
    with pytest.raises(OnleiheAuthError):
        cli.run_loop(config, cli.build_parser().parse_args(["watch", "--once"]))
    target.notify.assert_called_once()
    with pytest.raises(OnleiheAuthError):
        cli.download_acsm_with_gourou(
            product_id="id",
            title="Title",
            acsm_url="private",
            client=client,
            gourou_client=Mock(),
        )


def test_silent_media_and_recovered_login(
    config: AppConfig, target: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.notification.events = frozenset()
    client = Mock(host="example.org")
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "time", Mock())
    item = cli.media_from_item(
        MediaItem(
            "id", "id", "Title", None, "E_AUDIO", availability={"isAvailable": True}
        ),
        host=client.host,
        source="test",
        keyword_required=False,
        keyword_matched=True,
    )
    poll = cli.WatchPollResult([item])
    fetch = Mock(
        side_effect=[
            OnleiheAuthError("expired"),
            cli.WatchPollResult([], successful_sources={"test"}),
            poll,
            poll,
            KeyboardInterrupt,
        ]
    )
    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch)
    handle = Mock(wraps=cli.maybe_lend_or_reserve)
    monkeypatch.setattr(cli, "maybe_lend_or_reserve", handle)
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(config, cli.build_parser().parse_args(["watch"]))
    assert client.login.call_count == 2
    client.lend.assert_called_once_with("id")
    handle.assert_called_once()
    target.notify.assert_not_called()


@pytest.mark.parametrize("module", [cli, gourou])
def test_forwarded_log_templates_are_literals(module: object) -> None:
    """Prevent interpolation of credentials or exception data before redaction."""
    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if not isinstance(node.func.value, ast.Name) or node.func.value.id != "logger":
            continue
        if node.func.attr in {
            "debug",
            "info",
            "warning",
            "error",
            "exception",
            "critical",
        }:
            assert isinstance(node.args[0], ast.Constant), (
                f"Dynamic log template at line {node.lineno}"
            )


@pytest.mark.parametrize(
    ("level", "recover", "expected"),
    [
        ("CRITICAL", True, []),
        ("CRITICAL", False, ["Onleiharr: Anmeldung erneuern"]),
        ("ERROR", False, ["Onleiharr: ERROR", "Onleiharr: Anmeldung erneuern"]),
        ("OFF", False, []),
    ],
)
def test_oidc_alert_after_last_attempt(
    config: AppConfig,
    target: Mock,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    recover: bool,
    expected: list[str],
) -> None:
    config.credentials.auth_type = "open_id"
    config.external_auth.auto_login = True
    config.external_auth.max_login_attempts = 2
    config.notification.events = frozenset()
    config.notification.log_level = level
    client = Mock()
    client.maintenance_active.return_value = False
    failure = OnleiheAuthError("private token")
    login = Mock(side_effect=[failure, None if recover else failure])
    monkeypatch.setattr(cli, "_automatic_login", login)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    args = cli.build_parser().parse_args(["watch", "--once"])
    if recover:
        cli.run_loop(config, args)
    else:
        with pytest.raises(OnleiheAuthError, match="after 2 attempts"):
            cli.run_loop(config, args)
    assert login.call_count == 2
    assert [call.kwargs["title"] for call in target.notify.call_args_list] == expected
    assert "private token" not in str(target.notify.call_args_list)


@pytest.mark.parametrize("event", ["new_media", "my_media_download"])
@pytest.mark.parametrize("attach", [True, False])
def test_file_attachment_switch(
    config: AppConfig, target: Mock, tmp_path: Path, event: str, attach: bool
) -> None:
    file = tmp_path / "book.epub"
    file.touch()
    server = Mock(attachment_support=True)
    target.find.return_value = [server]
    media = Mock(title="Book", authors=[], cover_url="https://example.org/cover")
    config.notification.attach_downloads = attach
    assert notifications.notify(target, config.notification, event, media, "ok", file)
    assert server.notify.call_args.kwargs["attach"] == [str(file) if attach else media.cover_url]
    assert file.exists()


@pytest.mark.parametrize(
    ("event", "title"),
    [
        ("new_media", "Onleihe: New media"),
        ("my_media_download", "Onleihe: New media"),
        ("unmatched_media", "Onleihe: Unmatched media"),
    ],
)
def test_media_notification_title(
    config: AppConfig, target: Mock, event: str, title: str
) -> None:
    config.notification.events = frozenset({event})
    media = Mock(title="Book", authors=[], cover_url=None)
    assert notifications.notify(target, config.notification, event, media, "available", None)
    assert target.notify.call_args.kwargs["title"] == title


@pytest.mark.parametrize("event", ["new_media", "my_media_download", "unmatched_media"])
def test_media_delivery_logged_locally(
    config: AppConfig, target: Mock, caplog: pytest.LogCaptureFixture, event: str
) -> None:
    config.notification.events = frozenset({event})
    media = Mock(title="Book", product_id="book-1", authors=[], cover_url=None)
    with caplog.at_level(logging.INFO), forward_logs(target, "INFO"):
        assert notifications.notify(target, config.notification, event, media, "available", None)
    target.notify.assert_called_once()
    assert caplog.messages == [f"Sent {event} notification for 'Book' (product_id='book-1')."]
    assert caplog.records[0].levelno == logging.INFO


def test_skipped_or_failed_media_delivery_never_logged_as_sent(
    config: AppConfig, target: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    media = Mock(title="Book", product_id="book-1", authors=[], cover_url=None)
    settings = config.notification
    with caplog.at_level(logging.INFO):
        assert notifications.notify(target, settings, "unmatched_media", media, "available", None)
        target.notify.assert_not_called()
        assert notifications.notify(None, settings, "new_media", media, "available", None)
        target.notify.return_value = False
        assert not notifications.notify(target, settings, "new_media", media, "available", None)
    assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.ERROR]


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_http_request_lines_require_debug(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, level: str
) -> None:
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    http = logging.getLogger("httpx2")
    monkeypatch.setattr(http, "filters", [])
    cli.setup_logging(level)
    http.info("HTTP Request: %s %s", "GET", "https://example.invalid/")
    http.warning("Transport warning")
    output = capsys.readouterr().err
    assert ("HTTP Request:" in output) == (level == "DEBUG")
    assert "Transport warning" in output


@pytest.mark.parametrize(
    ("configured", "environment", "options", "expected"),
    [
        (None, None, [], "INFO"),
        ("debug", None, [], "DEBUG"),
        ("WARNING", None, [], "WARNING"),
        ("WARNING", "debug", [], "DEBUG"),
        ("DEBUG", "WARNING", ["--log-level", "INFO"], "INFO"),
    ],
)
def test_console_level_precedence(
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    configured: str | None,
    environment: str | None,
    options: list[str],
    expected: str,
) -> None:
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.delenv("ONLEIHARR_LOG_LEVEL", raising=False)
    monkeypatch.setenv("ONLEIHARR_NOTIFICATION_LOG_LEVEL", "ERROR")
    if environment:
        monkeypatch.setenv("ONLEIHARR_LOG_LEVEL", environment)
    if configured:
        with config.config_path.open("a") as stream:
            stream.write(f'\n[general]\nlog_level = "{configured}"\n')
    run = Mock()
    monkeypatch.setattr(cli, "run_loop", run)
    assert cli.main(["-c", str(config.config_path), "watch", *options]) == 0
    loaded = run.call_args.args[0]
    assert loaded.general.log_level == expected
    assert loaded.notification.log_level == "ERROR"
    output = capsys.readouterr().err
    assert ("Configured product watch ids" in output) == (expected == "DEBUG")
    assert ("Loaded config" in output) == (expected != "WARNING")


def test_invalid_console_level(config: AppConfig) -> None:
    with config.config_path.open("a") as stream:
        stream.write('\n[general]\nlog_level = "OFF"\n')
    with pytest.raises(cli.ConfigError, match="general.log_level"):
        load_config(config.config_path, env={})
    assert load_config(config.config_path, env={"ONLEIHARR_LOG_LEVEL": "INFO"}).general.log_level == "INFO"
