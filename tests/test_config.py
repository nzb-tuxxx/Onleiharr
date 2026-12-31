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


@pytest.fixture(autouse=True)
def isolate_external_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ONLEIHARR_EXTERNAL_USERNAME", raising=False)
    monkeypatch.delenv("ONLEIHARR_EXTERNAL_PASSWORD", raising=False)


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
        ('events = ["unmatched_media"]', {}, {"unmatched_media"}),
        ("events = []", {"ONLEIHARR_NOTIFICATION_EVENTS": "unmatched_media"}, {"unmatched_media"}),
        ("[gourou]\nlendings_notify = true", {}, {"new_media", "my_media_download"}),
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


def test_category_url_preserves_filters_but_ignores_sorting(tmp_path: Path) -> None:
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
    assert watch.sort_field == "licence.stockChangedTimestamp"
    assert watch.sort_order == "DESC"


def test_explicit_category_sort_field_overrides_url(tmp_path: Path) -> None:
    body = base_config().replace(
        'keywords = ["python"]',
        'sort_field = "publicationDate"\nkeywords = ["python"]',
    ).replace(
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%2C%22cat-1%22%5D",
        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-2%22%5D&sortField=licence.stockChangedTimestamp",
    )

    config = load_config(write_config(tmp_path, body))

    assert config.general.watch_categories[0].sort_field == "publicationDate"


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


# ---- external_auth configuration tests ----


def _open_id_config():
    return """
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


def test_external_auth_defaults_when_section_absent(tmp_path: Path):
    config = load_config(write_config(tmp_path, _open_id_config()))
    assert config.external_auth.auto_login is False
    assert config.external_auth.headless is True
    assert config.external_auth.timeout_secs == 120.0
    assert config.external_auth.username is None
    assert config.external_auth.password is None


def test_external_auth_enabled_with_direct_env_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ONLEIHARR_EXTERNAL_USERNAME", "ext-user")
    monkeypatch.setenv("ONLEIHARR_EXTERNAL_PASSWORD", "ext-pass")

    body = _open_id_config() + """
[external_auth]
auto_login = true
"""
    config = load_config(write_config(tmp_path, body))

    assert config.external_auth.auto_login is True
    assert config.external_auth.headless is True
    assert config.external_auth.timeout_secs == 120.0
    assert config.external_auth.username == "ext-user"
    assert config.external_auth.password == "ext-pass"


def test_external_auth_enabled_with_direct_strings(tmp_path: Path):
    body = _open_id_config() + """
[external_auth]
auto_login = true
username = "file-user"
password = "file-pass"
"""
    config = load_config(write_config(tmp_path, body))

    assert config.external_auth.auto_login is True
    assert config.external_auth.username == "file-user"
    assert config.external_auth.password == "file-pass"


def test_external_auth_env_overrides_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ONLEIHARR_EXTERNAL_USERNAME", "env-user")
    monkeypatch.setenv("ONLEIHARR_EXTERNAL_PASSWORD", "env-pass")

    body = _open_id_config() + """
[external_auth]
auto_login = true
username = "toml-user"
password = "toml-pass"
"""
    config = load_config(write_config(tmp_path, body))

    assert config.external_auth.username == "env-user"
    assert config.external_auth.password == "env-pass"


def test_external_auth_partial_env_uses_toml_for_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ONLEIHARR_EXTERNAL_USERNAME", "env-user")

    body = _open_id_config() + """
[external_auth]
auto_login = true
username = "toml-user"
password = "toml-pass"
"""
    config = load_config(write_config(tmp_path, body))

    assert config.external_auth.username == "env-user"
    assert config.external_auth.password == "toml-pass"


@pytest.mark.parametrize("entry", ["", 'username = "reader"', 'password = "dummy"'])
def test_external_credentials_optional_when_loading_config(tmp_path: Path, entry: str) -> None:
    body = _open_id_config() + f"\n[external_auth]\nauto_login = true\n{entry}\n"
    assert load_config(write_config(tmp_path, body)).external_auth.auto_login


def test_external_auth_empty_strings_ignored(tmp_path: Path):
    body = _open_id_config() + """
[external_auth]
auto_login = false
username = ""
password = "  "
"""
    config = load_config(write_config(tmp_path, body))

    assert config.external_auth.username is None
    assert config.external_auth.password is None


def test_external_auth_timeout_zero_raises(tmp_path: Path):
    body = _open_id_config() + """
[external_auth]
auto_login = false
timeout_secs = 0
"""
    with pytest.raises(ConfigError, match="timeout"):
        load_config(write_config(tmp_path, body))


def test_external_auth_timeout_negative_raises(tmp_path: Path):
    body = _open_id_config() + """
[external_auth]
auto_login = false
timeout_secs = -5.0
"""
    with pytest.raises(ConfigError, match="timeout"):
        load_config(write_config(tmp_path, body))


def test_external_auth_unknown_key_raises(tmp_path: Path):
    body = _open_id_config() + """
[external_auth]
auto_login = false
some_unknown_key = "value"
"""
    with pytest.raises(ConfigError, match="Unknown.*external_auth"):
        load_config(write_config(tmp_path, body))


def test_external_auth_disabled_openid_stays_valid(tmp_path: Path):
    body = _open_id_config() + """
[external_auth]
auto_login = false
"""
    config = load_config(write_config(tmp_path, body))
    assert config.external_auth.auto_login is False
    assert config.external_auth.username is None
    assert config.credentials.auth_type == "open_id"


@pytest.mark.parametrize(
    "setting",
    [
        'auto_login = "false"',
        "headless = 0",
        'timeout_secs = "120"',
        "timeout_secs = nan",
        "timeout_secs = inf",
        "timeout_secs = true",
        "max_login_attempts = false",
        "max_login_attempts = 0",
        "max_login_attempts = 1.5",
        "username = 123",
        "password = []",
    ],
)
def test_external_auth_rejects_invalid_values(tmp_path: Path, setting: str) -> None:
    path = write_config(tmp_path, _open_id_config() + f"\n[external_auth]\n{setting}\n")
    with pytest.raises(ConfigError, match="external_auth"):
        load_config(path, env={})


def test_external_password_preserves_significant_spaces(tmp_path: Path) -> None:
    path = write_config(
        tmp_path, _open_id_config() + '\n[external_auth]\npassword = " test "\n'
    )
    assert load_config(path, env={}).external_auth.password == " test "


def test_attach_downloads(tmp_path: Path) -> None:
    path = tmp_path / "onleiharr.toml"
    ensure_default_config(path)
    assert "# attach_downloads = true" in path.read_text().splitlines()
    assert load_config(write_config(tmp_path, base_config()), env={}).notification.attach_downloads
    for value in ("true", "false", '"false"'):
        body = base_config().replace("[notification]", f"[notification]\nattach_downloads = {value}")
        write_config(tmp_path, body)
        if value.startswith('"'):
            with pytest.raises(ConfigError, match="attach_downloads"):
                load_config(path, env={})
            continue
        assert load_config(path, env={}).notification.attach_downloads == (value == "true")
        key = "ONLEIHARR_NOTIFICATION_ATTACH_DOWNLOADS"
        assert not load_config(path, env={key: "off"}).notification.attach_downloads
        assert load_config(path, env={key: "yes"}).notification.attach_downloads
        with pytest.raises(ConfigError, match=key):
            load_config(path, env={key: "maybe"})


@pytest.mark.parametrize("value", ["false", "0", "-1", "1.5", '"3"'])
def test_invalid_action_limit(tmp_path: Path, value: str) -> None:
    body = base_config().replace("[general]", f"[general]\nmax_action_attempts = {value}")
    with pytest.raises(ConfigError, match="max_action_attempts"):
        load_config(write_config(tmp_path, body), env={})


@pytest.mark.parametrize(
    "query",
    [
        "categoryId=", "categoryId=U,", "categoryId=%20", "categoryId=U&categories=[]",
        "categoryId=U&themaCategory=F", "categories=broken", "categories=[]",
        "categories=[null]", "mediaType=E_MAGAZINE",
    ],
)
def test_invalid_category_urls(tmp_path: Path, query: str) -> None:
    body = base_config().replace('category_ids = ["cat-1"]', "").replace(
        "categories=%5B%22cat-2%22%2C%22cat-1%22%5D", query
    )
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, body), env={})


def test_thema_watch_is_separate_from_tree_ids(tmp_path: Path) -> None:
    body = base_config().replace(
        "categories=%5B%22cat-2%22%2C%22cat-1%22%5D",
        "categoryId=U,F&categoryId=U&sortField=publicationDate&mediaType=E_MAGAZINE",
    )
    with pytest.raises(ConfigError, match="separate"):
        load_config(write_config(tmp_path, body), env={})
    body = body.replace('category_ids = ["cat-1"]', "")
    watch = load_config(write_config(tmp_path, body), env={}).general.watch_categories[0]
    assert watch.category_ids == []
    assert watch.thema_codes == ["U", "F"]
    assert watch.media_types == ["E_MAGAZINE"]
    assert watch.sort_field == "licence.stockChangedTimestamp"


def test_notify_unmatched_category_override(tmp_path: Path) -> None:
    path = write_config(tmp_path, base_config())
    assert load_config(path, env={}).general.watch_categories[0].notify_unmatched
    body = base_config().replace("[[watch_categories]]", "[[watch_categories]]\nnotify_unmatched = false")
    assert not load_config(write_config(tmp_path, body), env={}).general.watch_categories[0].notify_unmatched
    with pytest.raises(ConfigError, match="notify_unmatched"):
        load_config(write_config(tmp_path, body.replace("false", '"false"')), env={})


def test_http_category_is_parsed_locally(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    body = base_config().replace("https://", "http://").replace("?categories=", "?secret=x&categories=")
    watch = load_config(write_config(tmp_path, body), env={}).general.watch_categories[0]
    assert watch.category_ids == ["cat-1", "cat-2"]
    assert "entry 1" in caplog.text and "HTTPS" in caplog.text
    assert "secret=x" not in caplog.text


@pytest.mark.parametrize("source", ["ids", "categories=%5B%22cat%22%5D", "categoryId=WT"])
def test_supplemental_category_urls(tmp_path: Path, source: str) -> None:
    prefix = "https://niedersachsen.onleihe.de/search?"
    body = base_config().replace(
        "categories=%5B%22cat-2%22%2C%22cat-1%22%5D", "language=ger"
    )
    if source != "ids":
        body = body.replace('category_ids = ["cat-1"]', "")
        body = body.replace("category_urls = [", f'category_urls = ["{prefix}{source}",')
    body = body.replace("category_urls = [", f'category_urls = ["{prefix}sortField=publicationDate",')
    watch = load_config(write_config(tmp_path, body), env={}).general.watch_categories[0]
    assert watch.filters == [{"field": "language", "values": ["ger"]}]
    assert watch.sort_field == "licence.stockChangedTimestamp"


@pytest.mark.parametrize("url", [
    "ftp://example.org/?categoryId=WT", "?categoryId=WT", "https:///search?language=ger",
    "https://example.org/?unknown=1", "https://example.org/?categories=broken",
])
def test_bad_supplemental_url_names_watch(tmp_path: Path, url: str) -> None:
    body = base_config() + f"""
[[watch_categories]]
category_ids = ["cat"]
category_urls = ["{url}"]
keywords = ["Japan"]
"""
    with pytest.raises(ConfigError, match="watch_categories entry 2:"):
        load_config(write_config(tmp_path, body), env={})


@pytest.mark.parametrize("value", ['"lastInStockDate"', '""', 'false', '["publicationDate"]'])
def test_invalid_category_sort_field_names_watch(tmp_path: Path, value: str) -> None:
    body = base_config().replace("[[watch_categories]]", f"[[watch_categories]]\nsort_field = {value}")
    with pytest.raises(
        ConfigError, match=r"entry 1: sort_field.*licence.stockChangedTimestamp.*publicationDate"
    ):
        load_config(write_config(tmp_path, body), env={})


@pytest.mark.parametrize(
    ("query", "warnings"),
    [
        ("sortField=licence.stockChangedTimestamp&sortType=descending", 0),
        ("sortType=ascending", 1),
        ("sortField=publicationDate", 1),
        ("sortField=licence.stockChangedTimestamp&sortField=private-value", 1),
    ],
)
def test_url_sort_warning_once_per_watch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, query: str, warnings: int
) -> None:
    body = base_config().replace(
        "category_urls = [",
        f'category_urls = ["https://example.invalid/search?language=ger&{query}",',
    ).replace("?categories=", f"?{query}&categories=")
    watch = load_config(write_config(tmp_path, body), env={}).general.watch_categories[0]
    assert watch.sort_field == "licence.stockChangedTimestamp"
    assert watch.sort_order == "DESC"
    assert caplog.text.count("entry 1: ignoring conflicting URL sorting") == warnings
    assert "private-value" not in caplog.text
