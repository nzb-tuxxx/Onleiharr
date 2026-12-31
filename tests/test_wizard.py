from __future__ import annotations

import stat
from pathlib import Path
from unittest.mock import Mock

import pytest

import onleiharr.wizard as wizard
from onleiharr._vendor.onleihe import Library
from onleiharr.config import load_config
from onleiharr.wizard import (
    FirstStartWizard,
    WizardConfig,
    build_config_text,
    extract_product_id,
    normalize_host,
    write_config_atomic,
)


def test_extract_product_id_accepts_ids_and_urls():
    assert extract_product_id("69b3ed6bc56755bf97cb3b9a") == "69b3ed6bc56755bf97cb3b9a"
    assert (
        extract_product_id("https://niedersachsen.onleihe.de/mymedia/mediadetail?productId=69B3ED6BC56755BF97CB3B9A")
        == "69B3ED6BC56755BF97CB3B9A"
    )


def test_build_config_text_loads_without_notifications_or_watches(tmp_path):
    path = tmp_path / "onleiharr.toml"
    write_config_atomic(
        path,
        WizardConfig(
            host="niedersachsen.onleihe.de",
            onleihe_name="Onleihe Niedersachsen",
            library_name="Stadtbibliothek Achim",
            onleihe_id="onleihe-id",
            library_id="library-id",
            username="user",
            password="secret",
        ),
    )

    config = load_config(path, env={})

    assert "# attach_downloads = true" in path.read_text().splitlines()
    assert config.notification.attach_downloads
    assert config.notification.urls == []
    assert config.notification.events == {"new_media", "my_media_download"}
    assert config.notification.log_level == "CRITICAL"
    assert "lendings_notify" not in path.read_text()
    assert "email =" not in path.read_text()
    assert config.general.watch_product_ids == []
    assert config.general.watch_categories == []
    assert config.credentials.library_name == "Stadtbibliothek Achim"
    assert config.gourou.download_permissions == 0o644
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_build_config_text_writes_product_and_category_watches(tmp_path):
    path = tmp_path / "onleiharr.toml"
    text = build_config_text(
        WizardConfig(
            host="niedersachsen.onleihe.de",
            onleihe_name="Onleihe Niedersachsen",
            library_name="Stadtbibliothek Achim",
            username="user",
            password="secret",
            watch_product_ids=["product-1"],
            watch_categories=[
                {
                    "description": "Sachbuch",
                    "category_urls": [
                        "https://niedersachsen.onleihe.de/search?categories=%5B%22cat-1%22%5D",
                    ],
                    "keywords": ["python"],
                }
            ],
        )
    )
    path.write_text(text, encoding="utf-8")

    config = load_config(path, env={})

    assert "# notify_unmatched = true" in text
    assert '"unmatched_media"' in text
    assert config.general.watch_categories[0].notify_unmatched
    assert "unmatched_media" not in config.notification.events
    assert '# bin_dir = "~/bin"' in text
    assert 'download_permissions = "0644"' in text
    assert config.general.watch_product_ids == ["product-1"]
    assert config.general.watch_categories[0].category_ids == ["cat-1"]
    assert config.general.watch_categories[0].keywords == ["python"]
    assert config.general.watch_categories[0].sort_field == "licence.stockChangedTimestamp"
    assert config.general.keyword_match_mode == "word_start"
    assert 'keyword_match_mode = "word_start"' in text
    assert '# sort_field = "licence.stockChangedTimestamp"' in text
    assert '# sort_field = "publicationDate"' in text


def test_normalize_host_accepts_urls_and_hosts():
    assert normalize_host("niedersachsen.onleihe.de") == "niedersachsen.onleihe.de"
    assert normalize_host("https://niedersachsen.onleihe.de/search") == "niedersachsen.onleihe.de"
    assert normalize_host("HTTP://NIEDERSACHSEN.ONLEIHE.DE/") == "niedersachsen.onleihe.de"


def test_curses_library_selection_loads_host_libraries_before_typing(tmp_path, monkeypatch):
    munich = Library(
        id="696652cb9d468a92eb935dd8",
        onleihe_id="696652cb9d468a92eb935dd7",
        name="Münchner Stadtbibliothek",
        city="München",
    )

    class Client:
        def __init__(self, *, host):
            assert host == "muenchen.onleihe.de"

        def resolve_onleihe_id(self):
            return munich.onleihe_id

        def list_libraries(self, *, search_value, page, size):
            assert search_value is None
            return type("Page", (), {"libraries": [munich]})()

    class Screen:
        def __init__(self):
            self.lines = []

        def clear(self):
            pass

        def addstr(self, row, column, text):
            self.lines.append(text)

        def refresh(self):
            pass

        def getch(self):
            return 10

    monkeypatch.setattr(wizard, "OnleiheClient", Client)
    monkeypatch.setattr(wizard.curses, "COLS", 120, raising=False)
    monkeypatch.setattr(wizard.curses, "LINES", 30, raising=False)
    screen = Screen()

    selected = FirstStartWizard(tmp_path / "config.toml", version="test")._curses_select_library(
        screen, "muenchen.onleihe.de"
    )

    assert selected == munich
    assert any("Münchner Stadtbibliothek" in line for line in screen.lines)


@pytest.mark.parametrize("curses_mode", [False, True])
def test_category_wizard_rejects_mixed_watch_then_accepts_thema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, curses_mode: bool
) -> None:
    instance = FirstStartWizard(tmp_path / "test.toml", version="test")
    thema = "https://niedersachsen.onleihe.de/search?categoryId=U"
    answers = Mock(side_effect=[True, True, False])
    entries = Mock(side_effect=[[thema, wizard.CATEGORY_EXAMPLE], [thema], ["Python"]])
    if curses_mode:
        monkeypatch.setattr(instance, "_curses_confirm", answers)
        monkeypatch.setattr(instance, "_curses_input", Mock(return_value="Books"))
        monkeypatch.setattr(instance, "_curses_multiline", entries)
        monkeypatch.setattr(instance, "_curses_page", Mock())
        watches = instance._curses_category_watches(Mock())
    else:
        monkeypatch.setattr(wizard, "_prompt_bool", answers)
        monkeypatch.setattr(wizard, "_prompt", Mock(return_value="Books"))
        monkeypatch.setattr(instance, "_line_list", entries)
        watches = instance._line_category_watches()
    assert watches == [
        {"description": "Books", "category_urls": [thema], "keywords": ["Python"]}
    ]
