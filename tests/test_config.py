from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from onleiharr.config import (
    ConfigError,
    KEYWORD_MATCH_CONTAINS,
    KEYWORD_MATCH_WORD_START,
    ensure_default_config,
    extract_category_ids_from_url,
    load_config,
)


def write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "onleiharr.toml"
    path.write_text(body, encoding="utf-8")
    return path


def base_config() -> str:
    return """
[general]
poll_interval_secs = 300.0
watch_product_ids = ["product-1", "product-2"]

[[watch_categories]]
description = "Sachbuch"
category_ids = ["cat-1"]
category_urls = [
  "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%2C%22cat-1%22%5D",
]
keywords = ["python"]

[notification]
urls = ["json://localhost"]

[credentials]
host = "niedersachsen.onleihe.de"
onleihe_name = "Onleihe Niedersachsen"
library_name = "Stadtbibliothek Achim"
username = "user"
password = "secret"
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not available")
def test_ensure_default_config_uses_private_permissions(tmp_path: Path):
    path = tmp_path / "onleiharr.toml"
    previous_umask = os.umask(0)
    try:
        ensure_default_config(path)
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    config = load_config(path, env={})
    assert config.general.watch_categories[0].sort_field == "licence.stockChangedTimestamp"
    assert config.general.keyword_match_mode == KEYWORD_MATCH_WORD_START


def test_load_config_supports_product_ids_category_urls_and_name_credentials(tmp_path: Path):
    config = load_config(write_config(tmp_path, base_config()))

    assert config.general.watch_product_ids == ["product-1", "product-2"]
    assert len(config.general.watch_categories) == 1
    assert config.general.watch_categories[0].category_ids == ["cat-1", "cat-2"]
    assert config.general.watch_categories[0].keywords == ["python"]
    assert config.general.watch_categories[0].sort_field == "licence.stockChangedTimestamp"
    assert config.general.keyword_match_mode == KEYWORD_MATCH_CONTAINS
    assert config.credentials.host == "niedersachsen.onleihe.de"
    assert config.credentials.onleihe_name == "Onleihe Niedersachsen"
    assert config.credentials.library_name == "Stadtbibliothek Achim"
    assert config.gourou.download_permissions == 0o644


@pytest.mark.parametrize("mode", [KEYWORD_MATCH_CONTAINS, KEYWORD_MATCH_WORD_START])
def test_load_config_accepts_keyword_match_modes(tmp_path: Path, mode: str):
    body = base_config().replace(
        "poll_interval_secs = 300.0",
        f'poll_interval_secs = 300.0\nkeyword_match_mode = "{mode}"',
    )

    config = load_config(write_config(tmp_path, body), env={})

    assert config.general.keyword_match_mode == mode


def test_load_config_rejects_invalid_keyword_match_mode(tmp_path: Path):
    body = base_config().replace(
        "poll_interval_secs = 300.0",
        'poll_interval_secs = 300.0\nkeyword_match_mode = "whole_word"',
    )

    with pytest.raises(ConfigError, match="general.keyword_match_mode"):
        load_config(write_config(tmp_path, body), env={})


def test_gourou_download_permissions_can_be_overridden_by_config(tmp_path: Path):
    body = base_config() + """
[gourou]
download_permissions = "0600"
"""

    config = load_config(write_config(tmp_path, body))

    assert config.gourou.download_permissions == 0o600


def test_gourou_download_permissions_can_be_overridden_by_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    body = base_config() + """
[gourou]
download_permissions = "0600"
"""
    monkeypatch.setenv("ONLEIHARR_GOUROU_DOWNLOAD_PERMISSIONS", "0640")

    config = load_config(write_config(tmp_path, body))

    assert config.gourou.download_permissions == 0o640


@pytest.mark.parametrize(
    ("settings", "env", "expected"),
    [
        ("", {}, {"new_media", "my_media_download"}),
        ("events = []", {}, set()),
        ('events = ["my_media_download"]', {}, {"my_media_download"}),
        ("", {"ONLEIHARR_NOTIFICATION_EVENTS": ""}, set()),
        (
            "events = []",
            {"ONLEIHARR_NOTIFICATION_EVENTS": "new_media,my_media_download"},
            {"new_media", "my_media_download"},
        ),
        ("[gourou]\nlendings_notify = false", {}, {"new_media"}),
        ("", {"ONLEIHARR_GOUROU_LENDINGS_NOTIFY": "false"}, {"new_media"}),
        (
            'events = ["my_media_download"]\n[gourou]\nlendings_notify = false',
            {"ONLEIHARR_GOUROU_LENDINGS_NOTIFY": "false"},
            {"my_media_download"},
        ),
    ],
)
def test_notification_events(
    tmp_path: Path, settings: str, env: dict, expected: set
) -> None:
    body = base_config().replace('urls = ["json://localhost"]', settings)
    config = load_config(write_config(tmp_path, body), env=env)
    assert config.notification.events == expected
    assert config.notification.log_level == "CRITICAL"


@pytest.mark.parametrize(
    "setting", ['events = ["typo"]', 'events = "new_media"', 'log_level = "ALL"']
)
def test_invalid_notification_settings(tmp_path: Path, setting: str) -> None:
    body = base_config().replace("[notification]", "[notification]\n" + setting)
    with pytest.raises(ConfigError, match="notification"):
        load_config(write_config(tmp_path, body), env={})


def test_notification_migration(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    body = base_config().replace(
        "[notification]", '[notification]\nlog_level = "OFF"\nemail = ""'
    )
    path = write_config(tmp_path, body)
    assert load_config(path, env={}).notification.log_level == "OFF"
    assert "notification.email" not in caplog.text
    env = {
        "ONLEIHARR_EMAIL": "private@example.org",
        "ONLEIHARR_GOUROU_LENDINGS_NOTIFY": "false",
        "ONLEIHARR_NOTIFICATION_LOG_LEVEL": "warning",
    }
    assert load_config(path, env=env).notification.log_level == "WARNING"
    assert "notification.email" in caplog.text
    assert "private@example.org" not in caplog.text
    assert "gourou.lendings_notify" in caplog.text


def test_load_config_allows_no_notification_targets_and_no_watches(tmp_path: Path):
    body = """
[general]
poll_interval_secs = 300.0
watch_product_ids = []

[notification]
urls = []

[credentials]
host = "niedersachsen.onleihe.de"
onleihe_name = "Onleihe Niedersachsen"
library_name = "Stadtbibliothek Achim"
username = "user"
password = "secret"
"""

    config = load_config(write_config(tmp_path, body))

    assert config.notification.urls == []
    assert config.general.watch_product_ids == []
    assert config.general.watch_categories == []


def test_load_config_accepts_external_auth_without_username_or_password(tmp_path: Path):
    body = """
[general]
watch_product_ids = []
[notification]
urls = []
[credentials]
host = "muenchen.onleihe.de"
onleihe_id = "onleihe-id"
library_id = "library-id"
auth_type = "open_id"
session_path = "private/session.json"
"""
    config = load_config(write_config(tmp_path, body), env={})
    assert config.credentials.auth_type == "open_id"
    assert config.credentials.username is None
    assert config.credentials.password is None
    assert config.credentials.session_path == tmp_path / "private/session.json"


def test_load_config_accepts_id_credentials_and_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ONLEIHARR_USERNAME", "env-user")
    monkeypatch.setenv("ONLEIHARR_PASSWORD", "env-secret")
    monkeypatch.setenv("ONLEIHARR_HOST", "env.onleihe.de")
    monkeypatch.setenv("ONLEIHARR_ONLEIHE_ID", "onleihe-id")
    monkeypatch.setenv("ONLEIHARR_LIBRARY_ID", "library-id")

    config = load_config(write_config(tmp_path, base_config()))

    assert config.credentials.username == "env-user"
    assert config.credentials.password == "env-secret"
    assert config.credentials.host == "env.onleihe.de"
    assert config.credentials.onleihe_id == "onleihe-id"
    assert config.credentials.library_id == "library-id"


def test_extract_category_ids_from_url_decodes_browser_categories():
    ids = extract_category_ids_from_url(
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-a%22%2C%22cat-b%22%5D"
    )

    assert ids == ["cat-a", "cat-b"]


def test_load_config_derives_media_type_and_sort_from_category_url(tmp_path: Path):
    body = base_config().replace(
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%2C%22cat-1%22%5D",
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%5D&mediaType=E_BOOK%2CE_AUDIO&language=ger&authors_fullName=Ada&publisher.name=Pub&rating.value=4&licence.isAvailable=true&sortField=publicationDate&sortType=ascending",
    )

    config = load_config(write_config(tmp_path, body))
    watch = config.general.watch_categories[0]

    assert watch.media_types == ["E_BOOK", "E_AUDIO"]
    assert watch.filters == [
        {"field": "language", "values": ["ger"]},
        {"field": "authors_fullName", "values": ["Ada"]},
        {"field": "publisher.name", "values": ["Pub"]},
        {"field": "rating.value", "values": ["4"]},
        {"field": "licence.isAvailable", "values": ["true"]},
    ]
    assert watch.sort_field == "publicationDate"
    assert watch.sort_order == "DESC"


def test_explicit_category_sort_field_overrides_url(tmp_path: Path):
    body = base_config().replace(
        'keywords = ["python"]',
        'sort_field = "licence.stockChangedTimestamp"\nkeywords = ["python"]',
    ).replace(
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%2C%22cat-1%22%5D",
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%5D&sortField=publicationDate",
    )

    config = load_config(write_config(tmp_path, body))

    assert config.general.watch_categories[0].sort_field == "licence.stockChangedTimestamp"


def test_category_watch_requires_keywords(tmp_path: Path):
    body = base_config().replace('keywords = ["python"]', "keywords = []")

    with pytest.raises(ConfigError, match="needs at least one keyword"):
        load_config(write_config(tmp_path, body))


def test_root_watch_product_ids_is_rejected(tmp_path: Path):
    body = base_config().replace(
        "[general]\npoll_interval_secs = 300.0\nwatch_product_ids = [\"product-1\", \"product-2\"]",
        'watch_product_ids = ["product-1"]\n\n[general]\npoll_interval_secs = 300.0',
    )

    with pytest.raises(ConfigError, match=r"watch_product_ids must be configured under \[general\]"):
        load_config(write_config(tmp_path, body))


def test_watch_product_ids_inside_category_is_rejected(tmp_path: Path):
    body = base_config().replace(
        'keywords = ["python"]',
        'keywords = ["python"]\nwatch_product_ids = ["product-1"]',
    )

    with pytest.raises(ConfigError, match=r"move it to \[general\]"):
        load_config(write_config(tmp_path, body))
