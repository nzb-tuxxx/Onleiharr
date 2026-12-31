from __future__ import annotations

import io
import logging
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx2
import onleiharr.cli as cli
import pytest
from onleiharr._vendor.onleihe import (
    MediaItem,
    OnleiheAPIError,
    OnleiheAuthError,
    OnleiheNotFoundError,
    ProductDetails,
    SearchResultPage,
)
from onleiharr._vendor.onleihe.parsers import parse_media_item
from onleiharr.notifications import format_message, send_notification
from onleiharr.cli import (
    WatchedMedia,
    build_apprise,
    fetch_all_watched_media,
    fetch_category_watch_media,
    fetch_product_watch_media,
    lend_failure_allows_reserve,
    matches_filter,
    maybe_lend_or_reserve,
    normalize_product_watch_ids,
    process_my_media_downloads,
)
from onleiharr.config import AppConfig, ExternalAuthConfig, NotificationConfig, WatchCategory


class TtyStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class FakeClient:
    host = "example.onleihe.de"
    last_search_body = None

    def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
        if product_id == "issue-with-container":
            return ProductDetails(
                id=product_id,
                product_id=product_id,
                title="Finanzen 04/2026",
                subtitle=None,
                media_type="E_MAGAZINE",
                raw={"product": {"isContainer": False, "containerIds": ["series-1"]}},
            )
        if product_id == "standalone":
            return ProductDetails(
                id=product_id,
                product_id=product_id,
                title="Single Book",
                subtitle=None,
                media_type="E_BOOK",
                raw={"product": {"isContainer": False, "containerIds": []}},
            )
        return ProductDetails(
            id=product_id,
            product_id=product_id,
            title="Finanzen Reihe",
            subtitle=None,
            media_type="SERIES",
            raw={"product": {"isContainer": True, "containerIds": []}},
            included_media=[
                MediaItem(
                    id="issue-1",
                    product_id="issue-1",
                    title="Finanzen 06/2026",
                    subtitle=None,
                    media_type="E_MAGAZINE",
                    authors=[],
                    availability={"isAvailable": True},
                    cover_url="https://static.example/cover.jpg",
                )
            ],
        )

    def search_category_elements(self, category_ids: list[str], *, require_login: bool = False) -> SearchResultPage:
        raise AssertionError("fetch_category_watch_media should build the body from watch options")

    def build_category_search_body(self, category_ids, *, sort):
        assert category_ids == ["cat-1", "cat-2"]
        return {
            "query": [{"query": "U", "fields": ["categories.id"], "operator": "OR"}],
            "postFilters": [],
            "sort": sort,
            "size": 50,
        }

    def search_media(self, *, raw_body, require_login: bool = False) -> SearchResultPage:
        assert require_login is False
        self.last_search_body = raw_body
        self.search_bodies = getattr(self, "search_bodies", [])
        self.search_bodies.append(raw_body)
        return SearchResultPage(
            items=[
                MediaItem(
                    id="book-1",
                    product_id="book-1",
                    title="Python fuer Profis",
                    subtitle="Praxiswissen",
                    media_type="E_BOOK",
                    authors=["Ada Lovelace"],
                    availability={"isAvailable": True},
                ),
                MediaItem(
                    id="book-2",
                    product_id="book-2",
                    title="Gartenratgeber",
                    subtitle=None,
                    media_type="E_BOOK",
                    authors=[],
                    availability={"isAvailable": True},
                ),
                MediaItem(
                    id="audio-1",
                    product_id="audio-1",
                    title="Python Hoerbuch",
                    subtitle=None,
                    media_type="E_AUDIO",
                    authors=["Ada Lovelace"],
                    availability={"isAvailable": True},
                ),
            ],
            total_items=3,
        )


def test_product_watch_expands_included_media_without_keyword_check():
    _, media = fetch_product_watch_media(FakeClient(), "series-1")

    assert len(media) == 1
    assert media[0].product_id == "issue-1"
    assert media[0].keyword_required is False
    assert media[0].keyword_matched is True
    assert media[0].url == "https://example.onleihe.de/mymedia/mediadetail?productId=issue-1"
    assert media[0].cover_url == "https://static.example/cover.jpg"


def test_product_watch_resolves_single_issue_container_ids():
    _, media = fetch_product_watch_media(FakeClient(), "issue-with-container")

    assert [item.product_id for item in media] == ["issue-1"]
    assert media[0].source == "product:issue-with-container"


def test_product_watch_rejects_container_without_included_media():
    class Client(FakeClient):
        def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
            return ProductDetails(
                id=product_id,
                product_id=product_id,
                title="Finanzen Reihe",
                subtitle=None,
                media_type="SERIES",
                raw={"product": {"isContainer": True, "containerIds": []}},
            )

    with pytest.raises(OnleiheAPIError, match="container.*no included media"):
        fetch_product_watch_media(Client(), "series-1")


def test_product_watch_rejects_incomplete_resolved_container():
    class Client(FakeClient):
        def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
            if product_id == "issue-1":
                return ProductDetails(
                    id=product_id,
                    product_id=product_id,
                    title="Finanzen 07/2026",
                    subtitle=None,
                    media_type="E_MAGAZINE",
                    raw={"product": {"isContainer": False, "containerIds": ["series-1"]}},
                )
            return ProductDetails(
                id=product_id,
                product_id=product_id,
                title="Finanzen Reihe",
                subtitle=None,
                media_type="SERIES",
                raw={"product": {"isContainer": True, "containerIds": []}},
            )

    with pytest.raises(OnleiheAPIError, match="resolved to container.*no included media"):
        fetch_product_watch_media(Client(), "issue-1")


def test_normalize_product_watch_ids_resolves_issue_ids_to_deduped_containers():
    class Client(FakeClient):
        def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
            if product_id in {"issue-a", "issue-b"}:
                return ProductDetails(
                    id=product_id,
                    product_id=product_id,
                    title="Finanzen",
                    subtitle="04/2026",
                    media_type="E_MAGAZINE",
                    raw={"product": {"isContainer": False, "containerIds": ["series-1"]}},
                )
            return super().get_product(product_id, include_user_context=include_user_context)

    normalized = normalize_product_watch_ids(Client(), ["issue-a", "issue-b", "series-1"])

    assert normalized == ["series-1"]


def test_normalize_product_watch_ids_keeps_single_product_and_warns(caplog):
    normalized = normalize_product_watch_ids(FakeClient(), ["standalone"])

    assert normalized == ["standalone"]
    assert "single product without container ids" in caplog.text


def test_normalize_product_watch_ids_drops_initial_not_found_ids(caplog):
    class Client(FakeClient):
        def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
            if product_id == "missing":
                raise OnleiheNotFoundError(
                    "not found",
                    status_code=500,
                    payload={"messageId": "no-such-element"},
                )
            return super().get_product(product_id, include_user_context=include_user_context)

    normalized = normalize_product_watch_ids(Client(), ["missing", "series-1"])

    assert normalized == ["series-1"]
    assert "disabling this watch target" in caplog.text


@pytest.mark.parametrize("status_code", [404, 500])
def test_fetch_all_watched_media_logs_not_found_without_traceback(
    caplog: pytest.LogCaptureFixture, status_code: int
) -> None:
    class Client(FakeClient):
        def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
            if product_id == "missing":
                raise OnleiheNotFoundError(
                    "not found",
                    status_code=status_code,
                    payload={"messageId": "no-such-element"},
                )
            return super().get_product(product_id, include_user_context=include_user_context)

    config = SimpleNamespace(
        general=SimpleNamespace(
            watch_product_ids=["missing"],
            watch_categories=[],
        )
    )

    result = fetch_all_watched_media(Client(), config)  # type: ignore[arg-type]

    assert result.media == []
    assert result.errors == 1
    assert (
        "onleiharr.cli",
        logging.WARNING,
        "Product watch missing not found; skipping this poll: not found",
    ) in caplog.record_tuples
    assert "Traceback" not in caplog.text


def test_format_message_includes_subtitle_in_display_title():
    media = watched_media(product_id="magazine-1", available=True)
    media = WatchedMedia(
        product_id=media.product_id,
        title="Stiftung Warentest Finanzen",
        url=media.url,
        media_type=media.media_type,
        authors=media.authors,
        subtitle="06/2026",
        publication_date=media.publication_date,
        available=media.available,
        availability_text=media.availability_text,
        acsm_url=media.acsm_url,
        source=media.source,
        keyword_required=media.keyword_required,
        keyword_matched=media.keyword_matched,
    )

    assert "Stiftung Warentest Finanzen (06/2026)" in format_message(media, "auto lent")


def test_notify_sends_cover_to_image_only_target_when_file_attachment_exists(tmp_path):
    class Server:
        attachment_support = True
        attach_supported_mime_type = "^image/.*"

        def __init__(self):
            self.calls = []

        def notify(self, **kwargs):
            self.calls.append(kwargs)

    class Apprise:
        def __init__(self, server):
            self.server = server

        def find(self):
            return [self.server]

        def notify(self, **kwargs):
            raise AssertionError("aggregate notify should not be used with attachments")

    attachment = tmp_path / "download.pdf"
    attachment.write_bytes(b"pdf")
    server = Server()
    apobj = Apprise(server)

    send_notification(
        apobj,
        "message",
        attachments=[attachment],
        image_urls=["https://static.example/cover.jpg"],
    )  # type: ignore[arg-type]

    assert server.calls == [
        {
            "title": "Onleihe: New media",
            "body": "message",
            "attach": ["https://static.example/cover.jpg"],
        }
    ]


def test_notify_preserves_file_attachment_for_general_attachment_target(tmp_path):
    class Server:
        attachment_support = True

        def __init__(self):
            self.calls = []

        def notify(self, **kwargs):
            self.calls.append(kwargs)

    class Apprise:
        def __init__(self, server):
            self.server = server

        def find(self):
            return [self.server]

        def notify(self, **kwargs):
            raise AssertionError("aggregate notify should not be used with attachments")

    attachment = tmp_path / "download.pdf"
    attachment.write_bytes(b"pdf")
    server = Server()
    apobj = Apprise(server)

    send_notification(
        apobj,
        "message",
        attachments=[attachment],
        image_urls=["https://static.example/cover.jpg"],
    )  # type: ignore[arg-type]

    assert server.calls == [
        {
            "title": "Onleihe: New media",
            "body": "message",
            "attach": [str(attachment)],
        }
    ]


def test_external_auth_notification_contains_renewal_commands(tmp_path):
    class Apprise:
        def __init__(self):
            self.calls = []

        def notify(self, **kwargs):
            self.calls.append(kwargs)

    apobj = Apprise()
    config = SimpleNamespace(config_path=tmp_path / "onleiharr.toml")

    with cli.forward_logs(apobj, "CRITICAL"):
        cli.notify_external_auth_required(apobj, config)

    assert apobj.calls[0]["title"] == "Onleiharr: Anmeldung erneuern"
    assert f"onleiharr --login -c {tmp_path / 'onleiharr.toml'}" in apobj.calls[0]["body"]
    assert "systemctl --user restart onleiharr" in apobj.calls[0]["body"]


def test_notify_uses_cover_for_general_target_when_no_file_attachment():
    class Server:
        attachment_support = True

        def __init__(self):
            self.calls = []

        def notify(self, **kwargs):
            self.calls.append(kwargs)

    class Apprise:
        def __init__(self, server):
            self.server = server

        def find(self):
            return [self.server]

        def notify(self, **kwargs):
            raise AssertionError("aggregate notify should not be used with attachments")

    server = Server()
    apobj = Apprise(server)

    send_notification(apobj, "message", image_urls=["https://static.example/cover.jpg"])  # type: ignore[arg-type]

    assert server.calls == [
        {
            "title": "Onleihe: New media",
            "body": "message",
            "attach": ["https://static.example/cover.jpg"],
        }
    ]


def test_notify_omits_cover_url_when_attachments_are_unsupported():
    class Server:
        attachment_support = False

        def __init__(self):
            self.calls = []

        def notify(self, **kwargs):
            self.calls.append(kwargs)

    class Apprise:
        def __init__(self, server):
            self.server = server

        def find(self):
            return [self.server]

        def notify(self, **kwargs):
            raise AssertionError("aggregate notify should not be used with image URLs")

    server = Server()
    apobj = Apprise(server)

    send_notification(apobj, "message", image_urls=["https://static.example/cover.jpg"])  # type: ignore[arg-type]

    assert server.calls == [{"title": "Onleihe: New media", "body": "message"}]


def test_notify_reports_failed_aggregate_delivery():
    class Apprise:
        def notify(self, **kwargs):
            return False

    assert send_notification(Apprise(), "message") is False  # type: ignore[arg-type]


def test_category_watch_filters_by_keywords():
    client = FakeClient()
    watch = WatchCategory(
        category_ids=["cat-1", "cat-2"],
        keywords=["python"],
        media_types=["E_BOOK", "E_AUDIO"],
        filters=[{"field": "language", "values": ["ger"]}],
        sort_field="licence.stockChangedTimestamp",
        sort_order="DESC",
    )

    result = fetch_category_watch_media(client, watch)

    assert [item.product_id for item in result.media] == ["book-1", "audio-1"]
    assert result.total == 3
    assert result.media[0].keyword_required is True
    assert result.media[0].keyword_matched is True
    assert len(client.search_bodies) == 1
    assert client.last_search_body["sort"] == [{"field": "licence.stockChangedTimestamp", "order": "DESC"}]
    assert client.last_search_body["postFilters"] == [
        {"field": "mediaType", "values": ["E_BOOK", "E_AUDIO"], "type": "TERMS", "operator": "OR"},
        {"field": "language", "values": ["ger"]},
    ]


def test_fetch_all_watched_media_uses_global_keyword_match_mode():
    class Client(FakeClient):
        def search_media(self, *, raw_body, require_login: bool = False) -> SearchResultPage:
            return SearchResultPage(
                items=[
                    MediaItem(
                        id="false-positive",
                        product_id="false-positive",
                        title="ICH-POWER",
                        subtitle="Wie du sie für dich entfaltest",
                        media_type="E_BOOK",
                    ),
                    MediaItem(
                        id="match",
                        product_id="match",
                        title="Test automation",
                        subtitle=None,
                        media_type="E_BOOK",
                    ),
                ]
            )

    watch = WatchCategory(category_ids=["cat-1", "cat-2"], keywords=["test"])
    config = SimpleNamespace(
        notification=NotificationConfig([], None, False),
        general=SimpleNamespace(
            watch_product_ids=[],
            watch_categories=[watch],
            keyword_match_mode="word_start",
        )
    )

    result = fetch_all_watched_media(Client(), config)  # type: ignore[arg-type]

    assert [item.product_id for item in result.media] == ["match"]


def test_fetch_all_watched_media_reports_target_errors():
    class Client(FakeClient):
        def get_product(self, product_id: str, *, include_user_context: bool = True) -> ProductDetails:
            if product_id == "broken":
                raise OnleiheAPIError("not found", status_code=404)
            return super().get_product(product_id, include_user_context=include_user_context)

    config = SimpleNamespace(
        general=SimpleNamespace(
            watch_product_ids=["series-1", "broken"],
            watch_categories=[],
        )
    )

    result = fetch_all_watched_media(Client(), config)  # type: ignore[arg-type]

    assert [item.product_id for item in result.media] == ["issue-1"]
    assert result.errors == 1
    assert result.successful_sources == frozenset({"product:series-1"})


def test_run_loop_checks_maintenance_after_poll_error_and_retries(monkeypatch):
    class Client:
        def __init__(self):
            self.maintenance_states = [True, False]
            self.closed = False

        def maintenance_active(self):
            return self.maintenance_states.pop(0)

        def close(self):
            self.closed = True

    client = Client()
    calls = []

    config = SimpleNamespace(
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(
        cli,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda secs: calls.append(("sleep", secs))),
    )
    monkeypatch.setattr(cli, "login", lambda client, config: calls.append(("login", None)))

    def fake_fetch_all_watched_media(client, config):
        calls.append(("fetch", None))
        errors = 1 if len([call for call in calls if call[0] == "fetch"]) == 1 else 0
        return cli.WatchPollResult(media=[], errors=errors)

    monkeypatch.setattr(cli, "fetch_all_watched_media", fake_fetch_all_watched_media)

    cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))

    assert calls == [("login", None), ("fetch", None), ("sleep", 300.0), ("fetch", None)]
    assert client.closed is True


def test_run_loop_retries_startup_error_during_maintenance(monkeypatch):
    class Client:
        def __init__(self):
            self.maintenance_states = [True, False]
            self.closed = False

        def maintenance_active(self):
            return self.maintenance_states.pop(0)

        def close(self):
            self.closed = True

    client = Client()
    calls = []

    config = SimpleNamespace(
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(
        cli,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda secs: calls.append(("sleep", secs))),
    )

    def fake_login(client, config):
        calls.append(("login", None))
        if len([call for call in calls if call[0] == "login"]) == 1:
            raise OnleiheAPIError("Server disconnected without sending a response.")

    monkeypatch.setattr(cli, "login", fake_login)

    def fake_fetch_all_watched_media(client, config):
        calls.append(("fetch", None))
        return cli.WatchPollResult(media=[], errors=0)

    monkeypatch.setattr(cli, "fetch_all_watched_media", fake_fetch_all_watched_media)

    cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))

    assert calls == [("login", None), ("sleep", 300.0), ("login", None), ("fetch", None)]
    assert client.closed is True


def test_run_loop_recovers_upa_authentication_once(monkeypatch):
    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()
    calls = []
    config = SimpleNamespace(
        credentials=SimpleNamespace(auth_type="upa"),
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: calls.append("login"))

    def fetch_media(client, config):
        calls.append("fetch")
        if calls.count("fetch") == 1:
            raise OnleiheAuthError("refresh rejected", status_code=401)
        return cli.WatchPollResult(media=[])

    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_media)

    cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))

    assert calls == ["login", "fetch", "login", "fetch"]
    assert client.closed is True


def test_run_loop_upa_exits_after_one_recovery_attempt(monkeypatch):
    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()
    calls = []
    config = SimpleNamespace(
        credentials=SimpleNamespace(auth_type="upa"),
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(max_login_attempts=99),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: calls.append("login"))

    def fetch_media(client, config):
        calls.append("fetch")
        raise OnleiheAuthError("refresh rejected", status_code=401)

    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_media)

    with pytest.raises(OnleiheAuthError):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))

    assert calls == ["login", "fetch", "login", "fetch"]
    assert client.closed is True


def test_run_loop_resets_auth_recovery_after_successful_cycle(monkeypatch):
    class EndTestLoop(Exception):
        pass

    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()
    calls = []
    fetch_results = iter(["auth", "success", "auth", "success"])
    config = SimpleNamespace(
        credentials=SimpleNamespace(auth_type="upa"),
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: calls.append("login"))
    monkeypatch.setattr(
        cli,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda secs: None),
    )

    def fetch_media(client, config):
        calls.append("fetch")
        try:
            result = next(fetch_results)
        except StopIteration:
            raise EndTestLoop from None
        if result == "auth":
            raise OnleiheAuthError("refresh rejected", status_code=401)
        return cli.WatchPollResult(media=[])

    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_media)

    with pytest.raises(EndTestLoop):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=False))

    assert calls == ["login", "fetch", "login", "fetch", "fetch", "login", "fetch", "fetch"]
    assert client.closed is True


def test_run_loop_propagates_failed_upa_relogin(monkeypatch):
    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()
    login_calls = 0
    config = SimpleNamespace(
        credentials=SimpleNamespace(auth_type="upa"),
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)

    def fake_login(client, config):
        nonlocal login_calls
        login_calls += 1
        if login_calls == 2:
            raise OnleiheAuthError("login rejected", status_code=401)

    monkeypatch.setattr(cli, "login", fake_login)
    monkeypatch.setattr(
        cli,
        "fetch_all_watched_media",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            OnleiheAuthError("refresh rejected", status_code=401)
        ),
    )

    with pytest.raises(OnleiheAuthError, match="login rejected"):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))

    assert login_calls == 2
    assert client.closed is True


def test_run_loop_keeps_open_id_manual_recovery(monkeypatch):
    class Client:
        closed = False
        session_callback = None

        def close(self):
            self.closed = True

    client = Client()
    notifications = []
    config = SimpleNamespace(
        credentials=SimpleNamespace(auth_type="open_id"),
        general=SimpleNamespace(
            poll_interval_secs=300.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )

    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(
        cli,
        "fetch_all_watched_media",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            OnleiheAuthError("refresh rejected", status_code=401)
        ),
    )
    monkeypatch.setattr(
        cli,
        "notify_external_auth_required",
        lambda apobj, config: notifications.append(config),
    )

    with pytest.raises(OnleiheAuthError):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))

    assert notifications == [config]
    assert client.closed is True


def test_run_loop_keeps_healthy_watches_active_and_primes_recovered_watch(monkeypatch):
    class EndTestLoop(Exception):
        pass

    class Client:
        closed = False

        def maintenance_active(self):
            return False

        def close(self):
            self.closed = True

    client = Client()
    healthy_source = "product:healthy"
    recovering_source = "category:0:recovering"
    healthy_existing = replace(
        watched_media(product_id="healthy-existing", available=True),
        source=healthy_source,
    )
    healthy_new = replace(
        watched_media(product_id="healthy-new", available=True),
        source=healthy_source,
    )
    recovered_existing = replace(
        watched_media(product_id="recovered-existing", available=True),
        source=recovering_source,
    )
    recovered_new = replace(
        watched_media(product_id="recovered-new", available=True),
        source=recovering_source,
    )
    poll_results = iter(
        [
            cli.WatchPollResult(
                media=[healthy_existing],
                errors=1,
                successful_sources=frozenset({healthy_source}),
            ),
            cli.WatchPollResult(
                media=[healthy_existing, healthy_new],
                errors=1,
                successful_sources=frozenset({healthy_source}),
            ),
            cli.WatchPollResult(
                media=[healthy_existing, healthy_new, recovered_existing],
                successful_sources=frozenset({healthy_source, recovering_source}),
            ),
            cli.WatchPollResult(
                media=[
                    healthy_existing,
                    healthy_new,
                    recovered_existing,
                    recovered_new,
                ],
                successful_sources=frozenset({healthy_source, recovering_source}),
            ),
        ]
    )
    handled_ids: list[str] = []

    def fetch_media(client, config):
        try:
            return next(poll_results)
        except StopIteration:
            raise EndTestLoop from None

    def handle_media(pending, *args, **kwargs):
        handled_ids.append(pending.media.product_id)
        return "handled", None

    config = SimpleNamespace(
        general=SimpleNamespace(
            poll_interval_secs=1.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )
    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_media)
    monkeypatch.setattr(cli, "maybe_lend_or_reserve", handle_media)
    monkeypatch.setattr(cli, "notify", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        cli,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda secs: None),
    )

    with pytest.raises(EndTestLoop):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=False))

    assert handled_ids == ["healthy-new", "recovered-new"]
    assert client.closed is True


def test_run_loop_retries_transient_media_handling_error(monkeypatch):
    class EndTestLoop(Exception):
        pass

    class Client:
        closed = False

        def maintenance_active(self):
            return False

        def close(self):
            self.closed = True

    client = Client()
    existing = watched_media(product_id="existing", available=True)
    new = watched_media(product_id="new", available=True)
    poll_results = iter(
        [
            cli.WatchPollResult(media=[existing]),
            cli.WatchPollResult(media=[existing, new]),
            cli.WatchPollResult(media=[existing, new]),
        ]
    )
    attempts = 0

    def fetch_media(client, config):
        try:
            return next(poll_results)
        except StopIteration:
            raise EndTestLoop from None

    def handle_media(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OnleiheAPIError("transient rejection", status_code=409)
        return "handled", None

    config = SimpleNamespace(
        general=SimpleNamespace(
            poll_interval_secs=1.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )
    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_media)
    monkeypatch.setattr(cli, "maybe_lend_or_reserve", handle_media)
    monkeypatch.setattr(cli, "notify", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        cli,
        "time",
        SimpleNamespace(monotonic=Mock(side_effect=[0, 900]), sleep=lambda secs: None),
    )

    with pytest.raises(EndTestLoop):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=False))

    assert attempts == 2
    assert client.closed is True


def test_run_loop_retries_notification_without_repeating_lend(monkeypatch):
    class EndTestLoop(Exception):
        pass

    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()
    existing = watched_media(product_id="existing", available=True)
    new = watched_media(product_id="new", available=True)
    poll_results = iter(
        [
            cli.WatchPollResult(media=[existing]),
            cli.WatchPollResult(media=[existing, new]),
            cli.WatchPollResult(media=[existing, new]),
        ]
    )
    lend_attempts = 0
    notification_results = iter([False, True])

    def fetch_media(client, config):
        try:
            return next(poll_results)
        except StopIteration:
            raise EndTestLoop from None

    def handle_media(
        pending,
        client,
        gourou_client,
        rented_media_ids,
        downloaded_media_ids,
    ):
        nonlocal lend_attempts
        media = pending.media
        if media.product_id in rented_media_ids:
            return "already handled this run", None
        lend_attempts += 1
        rented_media_ids.add(media.product_id)
        return "auto lent", None

    config = SimpleNamespace(
        general=SimpleNamespace(
            poll_interval_secs=1.0,
            watch_product_ids=[],
            watch_categories=[],
        ),
        notification=NotificationConfig([], None, False),
        gourou=SimpleNamespace(lendings_poll_interval_secs=0.0),
        external_auth=ExternalAuthConfig(),
    )
    monkeypatch.setattr(cli, "build_apprise", lambda config: object())
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_media)
    monkeypatch.setattr(cli, "maybe_lend_or_reserve", handle_media)
    monkeypatch.setattr(cli, "notify", lambda *args, **kwargs: next(notification_results))
    monkeypatch.setattr(
        cli,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda secs: None),
    )

    with pytest.raises(EndTestLoop):
        cli.run_loop(config, SimpleNamespace(test_notification=False, once=False))

    assert lend_attempts == 1
    assert client.closed is True


def test_matches_filter_uses_title_subtitle_and_authors():
    item = MediaItem(
        id="book-1",
        product_id="book-1",
        title="Neutral",
        subtitle="Praxiswissen",
        media_type="E_BOOK",
        authors=["Ada Lovelace"],
    )

    assert matches_filter(item, ["ada"])
    assert matches_filter(item, ["praxis"])
    assert not matches_filter(item, ["python"])


@pytest.mark.parametrize("mode", ["contains", "word_start"])
@pytest.mark.parametrize(
    ("title", "subtitle", "authors", "keyword"),
    [
        ("c´t 01/2027", None, [], "C'T"),
        ("Zeitschrift", "Sonderheft c't", [], "c’t"),
        ("Roman", None, ["Jane O’Connor"], "o'connor"),
        ("Roman", None, ["Jane O'Connor"], "O´Connor"),
    ],
)
def test_keyword_apostrophes(
    mode: str, title: str, subtitle: str | None, authors: list[str], keyword: str
) -> None:
    item = MediaItem("book", "book", title, subtitle, "E_BOOK", authors=authors)
    assert matches_filter(item, [keyword], mode=mode)
    assert not matches_filter(item, ["ct", "oconnor"], mode=mode)
    assert (item.title, item.subtitle, item.authors) == (title, subtitle, authors)


@pytest.mark.parametrize(
    ("title", "subtitle", "keyword"),
    [
        ("111 Orte", "komplett überarbeitete Neuauflage", "arbeit"),
        ("ICH-POWER", "Wie du sie für dich entfaltest", "test"),
        ("African Comfort Food", "Authentisches Streetfood", "etf"),
        ("cafe\N{COMBINING ACUTE ACCENT}test", None, "test"),
        ("İtest", None, "test"),
        ("abc´t", None, "c't"),
    ],
)
def test_word_start_mode_rejects_keyword_inside_word(title, subtitle, keyword):
    item = MediaItem(
        id="book-1",
        product_id="book-1",
        title=title,
        subtitle=subtitle,
        media_type="E_BOOK",
    )

    assert matches_filter(item, [keyword], mode="contains")
    assert not matches_filter(item, [keyword], mode="word_start")


@pytest.mark.parametrize(
    ("title", "keyword"),
    [
        ("Finanzen verstehen", "finanz"),
        ("Arbeitsrecht kompakt", "arbeit"),
        ("ETF-Sparplan", "etf"),
        ("Mein_ETF_Sparplan", "etf"),
        ("VERMÖGEN aufbauen", "vermögen"),
    ],
)
def test_word_start_mode_matches_prefixes_after_separators(title, keyword):
    item = MediaItem(
        id="book-1",
        product_id="book-1",
        title=title,
        subtitle=None,
        media_type="E_BOOK",
    )

    assert matches_filter(item, [keyword], mode="word_start")


def test_available_media_reserves_when_lend_fails_because_unavailable():
    class Client:
        host = "example.onleihe.de"
        lent = False
        reserved = False

        def lend(self, product_id: str):
            self.lent = True
            raise OnleiheAPIError(
                "lend failed",
                status_code=409,
                payload={"messageId": "no-available-licences"},
            )

        def reserve(self, product_id: str):
            self.reserved = True
            return {}

        def maintenance_active(self):
            return False

    client = Client()
    handled_ids: set[str] = set()
    message, download_path = maybe_lend_or_reserve(
        cli.PendingAction(watched_media(product_id="book-1", available=True)),
        client,  # type: ignore[arg-type]
        gourou_client=None,
        rented_media_ids=handled_ids,
        downloaded_media_ids=set(),
    )

    assert client.lent is True
    assert client.reserved is True
    assert handled_ids == {"book-1"}
    assert message == "auto reserved after lend failed"
    assert download_path is None


def test_available_media_does_not_reserve_during_maintenance():
    class Client:
        reserved = False

        def lend(self, product_id: str):
            raise OnleiheAPIError(
                "lend failed",
                status_code=409,
                payload={"messageId": "no-available-licences"},
            )

        def maintenance_active(self):
            return True

        def reserve(self, product_id: str):
            self.reserved = True

    client = Client()

    with pytest.raises(cli.MaintenanceDetectedError):
        maybe_lend_or_reserve(
            cli.PendingAction(watched_media(product_id="book-1", available=True)),
            client,  # type: ignore[arg-type]
            gourou_client=None,
            rented_media_ids=set(),
            downloaded_media_ids=set(),
        )

    assert client.reserved is False


def test_any_lend_api_error_checks_maintenance():
    class Client:
        maintenance_checks = 0

        def lend(self, product_id: str):
            raise OnleiheAPIError("service unavailable", status_code=503)

        def maintenance_active(self):
            self.maintenance_checks += 1
            return True

    client = Client()

    with pytest.raises(cli.MaintenanceDetectedError):
        maybe_lend_or_reserve(
            cli.PendingAction(watched_media(product_id="book-1", available=True)),
            client,  # type: ignore[arg-type]
            gourou_client=None,
            rented_media_ids=set(),
            downloaded_media_ids=set(),
        )

    assert client.maintenance_checks == 1


def test_available_media_does_not_reserve_after_auth_lend_error():
    class Client:
        reserved = False

        def lend(self, product_id: str):
            raise OnleiheAuthError("auth failed", status_code=401)

        def reserve(self, product_id: str):
            self.reserved = True

        def maintenance_active(self):
            return False

    client = Client()

    try:
        maybe_lend_or_reserve(
            cli.PendingAction(watched_media(product_id="book-1", available=True)),
            client,  # type: ignore[arg-type]
            gourou_client=None,
            rented_media_ids=set(),
            downloaded_media_ids=set(),
        )
    except OnleiheAuthError:
        pass
    else:
        raise AssertionError("auth lend errors must be propagated")

    assert client.reserved is False


def test_lend_failure_allows_reserve_only_for_availability_errors():
    assert lend_failure_allows_reserve(
        OnleiheAPIError(
            "lend failed",
            status_code=409,
            payload={"messageId": "no-available-licences"},
        )
    )
    assert not lend_failure_allows_reserve(
        OnleiheAPIError("lend failed", status_code=409, payload={"message": "no licence available maybe"})
    )


def test_my_media_seed_primes_all_lendings_without_keyword_filter():
    class Client:
        def get_my_media_items(self, *, include_player_licences: bool = True):
            return [
                MediaItem(
                    id="loan-1",
                    product_id="loan-1",
                    title="Unrelated Loan",
                    subtitle=None,
                    media_type="E_BOOK",
                    authors=[],
                    lend_id="lend-1",
                )
            ]

    downloaded_ids: set[str] = set()
    count = process_my_media_downloads(
        Client(),  # type: ignore[arg-type]
        config=None,  # type: ignore[arg-type]
        apobj=None,  # type: ignore[arg-type]
        gourou_client=object(),  # type: ignore[arg-type]
        downloaded_media_ids=downloaded_ids,
        seed_only=True,
    )

    assert count == 1
    assert downloaded_ids == {"loan-1"}


def test_build_apprise_returns_none_without_targets():
    config = SimpleNamespace(
        notification=NotificationConfig(
            urls=[],
            apprise_config_path=None,
            test_notification=False,
        )
    )

    assert build_apprise(config) is None  # type: ignore[arg-type]


def test_init_config_existing_interactive_decline_keeps_file(tmp_path, monkeypatch):
    config_path = tmp_path / "onleiharr.toml"
    config_path.write_text("existing", encoding="utf-8")
    called = False

    def fake_wizard(path, *, version):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(cli, "run_first_start_wizard", fake_wizard)
    monkeypatch.setattr(sys, "stdin", TtyStringIO("\n"))
    monkeypatch.setattr(sys, "stdout", TtyStringIO())

    assert cli.main(["--init-config", "-c", str(config_path)]) == 0
    assert called is False
    assert config_path.read_text(encoding="utf-8") == "existing"


def test_init_config_existing_interactive_accept_runs_wizard(tmp_path, monkeypatch):
    config_path = tmp_path / "onleiharr.toml"
    config_path.write_text("existing", encoding="utf-8")
    called_with = None

    def fake_wizard(path, *, version):
        nonlocal called_with
        called_with = path
        path.write_text("new", encoding="utf-8")
        return True

    monkeypatch.setattr(cli, "run_first_start_wizard", fake_wizard)
    monkeypatch.setattr(sys, "stdin", TtyStringIO("y\n"))
    monkeypatch.setattr(sys, "stdout", TtyStringIO())

    assert cli.main(["--init-config", "-c", str(config_path)]) == 0
    assert called_with == config_path
    assert config_path.read_text(encoding="utf-8") == "new"


def test_init_config_existing_non_interactive_refuses_overwrite(tmp_path, monkeypatch):
    config_path = tmp_path / "onleiharr.toml"
    config_path.write_text("existing", encoding="utf-8")
    called = False

    def fake_wizard(path, *, version):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(cli, "run_first_start_wizard", fake_wizard)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    assert cli.main(["--init-config", "-c", str(config_path)]) == 1
    assert called is False
    assert config_path.read_text(encoding="utf-8") == "existing"


def test_invalid_config_interactive_decline_keeps_file(tmp_path, monkeypatch):
    config_path = tmp_path / "onleiharr.toml"
    config_path.write_text("watch_product_ids = ['legacy-url']\n", encoding="utf-8")
    called = False

    def fake_wizard(path, *, version):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(cli, "run_first_start_wizard", fake_wizard)
    monkeypatch.setattr(sys, "stdin", TtyStringIO("\n"))
    monkeypatch.setattr(sys, "stdout", TtyStringIO())

    assert cli.main(["watch", "--once", "-c", str(config_path)]) == 1
    assert called is False
    assert config_path.exists()


def test_invalid_config_interactive_accept_deletes_and_runs_wizard(tmp_path, monkeypatch):
    config_path = tmp_path / "onleiharr.toml"
    config_path.write_text("watch_product_ids = ['legacy-url']\n", encoding="utf-8")
    run_called = False

    def fake_wizard(path, *, version):
        assert not path.exists()
        path.write_text(
            """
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
""",
            encoding="utf-8",
        )
        return True

    def fake_run_loop(config, args):
        nonlocal run_called
        run_called = True

    monkeypatch.setattr(cli, "run_first_start_wizard", fake_wizard)
    monkeypatch.setattr(cli, "run_loop", fake_run_loop)
    monkeypatch.setattr(sys, "stdin", TtyStringIO("y\n"))
    monkeypatch.setattr(sys, "stdout", TtyStringIO())

    assert cli.main(["watch", "--once", "-c", str(config_path)]) == 0
    assert run_called is True
    assert "watch_product_ids = []" in config_path.read_text(encoding="utf-8")


def test_invalid_config_non_interactive_does_not_delete(tmp_path, monkeypatch):
    config_path = tmp_path / "onleiharr.toml"
    config_path.write_text("watch_product_ids = ['legacy-url']\n", encoding="utf-8")
    called = False

    def fake_wizard(path, *, version):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(cli, "run_first_start_wizard", fake_wizard)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    assert cli.main(["watch", "--once", "-c", str(config_path)]) == 1
    assert called is False
    assert config_path.exists()


def watched_media(*, product_id: str, available: bool) -> WatchedMedia:
    return WatchedMedia(
        product_id=product_id,
        title="Test Book",
        url=f"https://example.onleihe.de/mymedia/mediadetail?productId={product_id}",
        media_type="E_AUDIO",
        authors=(),
        subtitle=None,
        publication_date=None,
        available=available,
        availability_text=None,
        acsm_url=None,
        source="test",
        keyword_required=False,
        keyword_matched=True,
    )


def test_parse_args_supports_explicit_watch_and_download_commands():
    parser = cli.build_parser()
    watch = parser.parse_args(["-c", "config.toml", "watch", "--once"])
    watch_with_leading_option = parser.parse_args(["--once", "watch"])
    download = parser.parse_args(["download", "a" * 24, "-c", "config.toml"])

    assert watch.command == "watch"
    assert watch.once is True
    assert watch.config_path.name == "config.toml"
    assert watch_with_leading_option.once is True
    assert download.command == "download"
    assert download.target == "a" * 24
    assert download.config_path.name == "config.toml"


def test_install_user_systemd_uses_explicit_watch_command(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: None)

    cli.install_user_systemd(tmp_path / "onleiharr.toml")

    unit = (tmp_path / ".config/systemd/user/onleiharr.service").read_text(encoding="utf-8")
    assert f"ExecStart=/usr/bin/onleiharr -c {tmp_path / 'onleiharr.toml'} watch" in unit


@pytest.mark.parametrize("argv", [[], ["-c", "config.toml"], ["--once"], ["--test-notification"]])
def test_missing_command_shows_help_before_config(argv, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "load_config", Mock(side_effect=AssertionError))
    monkeypatch.setattr(cli, "run_first_start_wizard", Mock(side_effect=AssertionError))

    assert cli.main(argv) == 0
    output = capsys.readouterr()
    assert "usage:" in output.out
    assert "watch" in output.out
    assert "download" in output.out
    assert output.err == ""


def test_bare_first_start_creates_config_then_shows_help(tmp_path, monkeypatch) -> None:
    path = tmp_path / "onleiharr.toml"
    monkeypatch.setenv("ONLEIHARR_CONFIG", str(path))
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(sys, "argv", ["onleiharr"])
    monkeypatch.setattr(sys, "stdin", TtyStringIO("2\n"))
    output = TtyStringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(cli, "load_config", Mock(side_effect=AssertionError))

    assert cli.main() == 0
    assert path.is_file()
    assert "Configuration successfully created." in output.getvalue()
    assert "onleiharr watch" in output.getvalue()
    assert "onleiharr download <PRODUCT_ID>" in output.getvalue()
    assert "onleiharr --help" in output.getvalue()

    help_output = TtyStringIO()
    monkeypatch.setattr(sys, "stdout", help_output)
    assert cli.main() == 0
    assert "usage:" in help_output.getvalue()


def test_explicit_help_skips_first_start(tmp_path, monkeypatch) -> None:
    path = tmp_path / "onleiharr.toml"
    monkeypatch.setenv("ONLEIHARR_CONFIG", str(path))
    monkeypatch.setattr(sys, "stdin", TtyStringIO())
    output = TtyStringIO()
    monkeypatch.setattr(sys, "stdout", output)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])

    assert exc.value.code == 0
    assert "usage:" in output.getvalue()
    assert not path.exists()


def test_parse_download_target_accepts_id_and_matching_url():
    product_id = "69b3ed6bc56755bf97cb3b9a"

    assert cli.parse_download_target(product_id.upper(), expected_host="example.onleihe.de") == product_id
    assert (
        cli.parse_download_target(
            f"https://example.onleihe.de/search/mediadetail?productId={product_id}",
            expected_host="example.onleihe.de",
        )
        == product_id
    )


def test_parse_download_target_rejects_other_host_and_ambiguous_id():
    product_id = "69b3ed6bc56755bf97cb3b9a"

    with pytest.raises(ValueError, match="does not match"):
        cli.parse_download_target(
            f"https://other.onleihe.de/search?productId={product_id}",
            expected_host="example.onleihe.de",
        )
    with pytest.raises(ValueError, match="exactly one"):
        cli.parse_download_target(
            f"https://example.onleihe.de/search?productId={product_id}&productId={'a' * 24}",
            expected_host="example.onleihe.de",
        )


def _download_config(tmp_path):
    return SimpleNamespace(
        credentials=SimpleNamespace(host="example.onleihe.de"),
        gourou=SimpleNamespace(
            remove_drm=False,
            remove_drm_ack=None,
            download_permissions=0o644,
        ),
    )


def _download_product(product_id: str = "69b3ed6bc56755bf97cb3b9a") -> ProductDetails:
    return ProductDetails(
        id=product_id,
        product_id=product_id,
        title="Test Book",
        subtitle=None,
        media_type="E_BOOK",
        availability={"isAvailable": True},
    )


class _ReadyGourou:
    def __init__(self, config):
        self.config = config

    def validate_download_readiness(self):
        return None


def test_download_existing_lending_is_not_returned(tmp_path, monkeypatch):
    product = _download_product()

    class Client:
        def __init__(self):
            self.lend_calls = 0
            self.return_calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get_product(self, product_id, *, include_user_context=True):
            return product

        def get_my_media_items(self, *, include_player_licences=True):
            return [
                MediaItem(
                    id=product.id,
                    product_id=product.product_id,
                    title=product.title,
                    subtitle=None,
                    media_type="E_BOOK",
                    lend_id="existing-lend",
                    acsm_url="https://download.invalid/book.acsm",
                )
            ]

        def lend(self, product_id):
            self.lend_calls += 1

        def return_lend(self, lend_id):
            self.return_calls += 1

    client = Client()
    monkeypatch.setattr(cli, "GourouClient", _ReadyGourou)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(cli, "download_acsm_with_gourou", lambda **kwargs: (True, tmp_path / "book.epub"))

    assert cli.run_download_command(_download_config(tmp_path), product.product_id) == 0
    assert client.lend_calls == 0
    assert client.return_calls == 0


@pytest.mark.parametrize("downloaded, expected_status", [(True, 0), (False, 1)])
def test_download_new_lending_is_returned_even_after_download_failure(
    tmp_path, monkeypatch, downloaded, expected_status
):
    product = _download_product()

    class Client:
        def __init__(self):
            self.lent = False
            self.returned = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get_product(self, product_id, *, include_user_context=True):
            return product

        def get_my_media_items(self, *, include_player_licences=True):
            if self.returned or not self.lent:
                return []
            return [
                MediaItem(
                    id=product.id,
                    product_id=product.product_id,
                    title=product.title,
                    subtitle=None,
                    media_type="E_BOOK",
                    lend_id="new-lend",
                )
            ]

        def lend(self, product_id):
            self.lent = True
            return {"lendId": "new-lend", "acsm_url": "https://download.invalid/book.acsm"}

        def return_lend(self, lend_id):
            assert lend_id == "new-lend"
            self.returned = True
            return {}

    client = Client()
    monkeypatch.setattr(cli, "GourouClient", _ReadyGourou)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(
        cli,
        "download_acsm_with_gourou",
        lambda **kwargs: (downloaded, tmp_path / "book.epub" if downloaded else None),
    )

    assert cli.run_download_command(_download_config(tmp_path), product.product_id) == expected_status
    assert client.returned is True


def test_download_readiness_failure_happens_before_login(tmp_path, monkeypatch):
    class NotReadyGourou(_ReadyGourou):
        def validate_download_readiness(self):
            raise cli.GourouError("not activated")

    monkeypatch.setattr(cli, "GourouClient", NotReadyGourou)
    monkeypatch.setattr(
        cli,
        "create_onleihe_client",
        lambda config: pytest.fail("client must not be created when Gourou is not ready"),
    )

    assert cli.run_download_command(_download_config(tmp_path), "69b3ed6bc56755bf97cb3b9a") == 1


def test_select_download_media_offers_interactive_container_choice(monkeypatch):
    first = _download_product("a" * 24)
    second = _download_product("b" * 24)
    container = _download_product("c" * 24)
    container.raw = {"product": {"isContainer": True}}
    container.included_media = [first, second]
    monkeypatch.setattr(sys, "stdin", TtyStringIO())
    monkeypatch.setattr(sys, "stdout", TtyStringIO())

    assert cli.select_download_media(container, input_func=lambda prompt: "2") is second


def test_download_without_lend_id_does_not_start_acsm_download(tmp_path, monkeypatch):
    product = _download_product()

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get_product(self, product_id, *, include_user_context=True):
            return product

        def get_my_media_items(self, *, include_player_licences=True):
            return []

        def lend(self, product_id):
            return {"acsm_url": "https://download.invalid/book.acsm"}

    monkeypatch.setattr(cli, "GourouClient", _ReadyGourou)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: Client())
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(cli.time, "sleep", lambda interval: None)
    monkeypatch.setattr(
        cli,
        "download_acsm_with_gourou",
        lambda **kwargs: pytest.fail("download must not start without a lending ID"),
    )

    assert cli.run_download_command(_download_config(tmp_path), product.product_id) == 1


def test_download_reports_failed_return_and_keeps_failed_status(tmp_path, monkeypatch):
    product = _download_product()

    class Client:
        def __init__(self):
            self.lent = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get_product(self, product_id, *, include_user_context=True):
            return product

        def get_my_media_items(self, *, include_player_licences=True):
            return []

        def lend(self, product_id):
            self.lent = True
            return {"lendId": "new-lend", "acsm_url": "https://download.invalid/book.acsm"}

        def return_lend(self, lend_id):
            raise OnleiheAPIError("return failed", status_code=500)

    monkeypatch.setattr(cli, "GourouClient", _ReadyGourou)
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: Client())
    monkeypatch.setattr(cli, "login", lambda client, config: None)
    monkeypatch.setattr(cli, "download_acsm_with_gourou", lambda **kwargs: (True, tmp_path / "book.epub"))

    assert cli.run_download_command(_download_config(tmp_path), product.product_id) == 1


@pytest.fixture
def oidc_config(tmp_path: Path) -> AppConfig:
    path = tmp_path / "onleiharr.toml"
    path.write_text("""
[general]
watch_product_ids = []
[notification]
urls = []
[credentials]
auth_type = "open_id"
session_path = "session.json"
host = "example.onleihe.de"
onleihe_id = "oid"
library_id = "lid"
[external_auth]
auto_login = true
username = "reader"
password = "dummy-secret"
""")
    return cli.load_config(path, env={})


@pytest.fixture
def watcher(monkeypatch: pytest.MonkeyPatch, oidc_config: AppConfig) -> Mock:
    client = Mock(spec=cli.OnleiheClient)
    client.maintenance_active.return_value = False
    client.session = cli.SessionState()
    client.onleihe_id = "oid"
    client.library_id = "lid"
    cli.save_session(
        oidc_config.credentials.session_path, cli.SessionState(refresh_token="valid")
    )
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "build_apprise", lambda config: None)
    monkeypatch.setattr(cli, "external_login_automated", Mock())
    monkeypatch.setattr(cli, "notify_external_auth_required", Mock())
    monkeypatch.setattr(
        cli, "fetch_all_watched_media", Mock(return_value=cli.WatchPollResult([]))
    )
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=Mock()))
    return client


@pytest.mark.parametrize("session", ["valid", "missing", "corrupt", "expired"])
def test_login_openid_session(
    oidc_config: AppConfig, watcher: Mock, session: str
) -> None:
    path = oidc_config.credentials.session_path
    if session == "missing":
        path.unlink()
    elif session == "corrupt":
        path.write_text("[broken")
    elif session == "expired":
        watcher.refresh.side_effect = OnleiheAuthError("expired")
    cli.login(watcher, oidc_config)
    if session == "valid":
        watcher.refresh.assert_called_once()
        cli.external_login_automated.assert_not_called()
    else:
        cli.external_login_automated.assert_called_once_with(
            watcher,
            username="reader",
            password="dummy-secret",
            headless=True,
            timeout_secs=120,
        )


@pytest.mark.parametrize("phase", ["startup", "poll", "media", "my-media", "seed"])
@pytest.mark.parametrize("limit", [1, 5])
def test_oidc_failed_logins_are_bounded(
    oidc_config: AppConfig,
    watcher: Mock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    phase: str,
    limit: int,
) -> None:
    oidc_config.external_auth.max_login_attempts = limit
    expired = OnleiheAuthError("expired")
    cli.external_login_automated.side_effect = OnleiheAuthError("dummy-secret")
    if phase == "startup":
        watcher.refresh.side_effect = expired
    elif phase == "poll":
        cli.fetch_all_watched_media.side_effect = expired
    elif phase == "media":
        cli.fetch_all_watched_media.side_effect = [
            cli.WatchPollResult([], successful_sources={"test"}),
            cli.WatchPollResult([watched_media(product_id="book", available=True)]),
        ]
        watcher.lend.side_effect = expired
    else:
        monkeypatch.setattr(cli, "build_gourou_client", lambda config: object())
        oidc_config.gourou.lendings_poll_interval_secs = 1
        cli.time.monotonic = Mock(side_effect=[0, 2])
        monkeypatch.setattr(
            cli,
            "process_my_media_downloads",
            Mock(side_effect=[expired] if phase == "seed" else [0, expired]),
        )
    with pytest.raises(OnleiheAuthError, match=f"after {limit} attempts"):
        cli.run_loop(
            oidc_config, SimpleNamespace(test_notification=False, once=phase != "media")
        )
    assert cli.external_login_automated.call_count == limit
    cli.notify_external_auth_required.assert_called_once_with(None, oidc_config)
    watcher.close.assert_called_once()
    assert "dummy-secret" not in caplog.text


@pytest.mark.parametrize("startup", [True, False])
def test_oidc_maintenance_does_not_consume_attempt(
    oidc_config: AppConfig, watcher: Mock, startup: bool
) -> None:
    oidc_config.external_auth.max_login_attempts = 1
    if startup:
        oidc_config.credentials.session_path.unlink()
    else:
        cli.fetch_all_watched_media.side_effect = [
            OnleiheAuthError("expired"),
            cli.WatchPollResult([]),
        ]
    cli.external_login_automated.side_effect = [OnleiheAuthError("maintenance"), None]
    watcher.maintenance_active.side_effect = [True, False]
    cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=True))
    assert cli.external_login_automated.call_count == 2
    cli.notify_external_auth_required.assert_not_called()


def test_oidc_recovery_shares_limit_until_complete_cycle(
    oidc_config: AppConfig, watcher: Mock
) -> None:
    oidc_config.external_auth.max_login_attempts = 2
    expired = OnleiheAuthError("expired")
    cli.fetch_all_watched_media.side_effect = [
        expired,
        cli.WatchPollResult([], successful_sources={"test"}),
        cli.WatchPollResult([watched_media(product_id="book", available=True)]),
        expired,
        expired,
    ]
    watcher.lend.side_effect = expired
    with pytest.raises(OnleiheAuthError, match="after 2 attempts"):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    assert cli.external_login_automated.call_count == 3
    watcher.lend.assert_called_once_with("book")


def test_oidc_last_attempt_can_succeed(oidc_config: AppConfig, watcher: Mock) -> None:
    oidc_config.external_auth.headless = False
    oidc_config.external_auth.timeout_secs = 60
    cli.external_login_automated.side_effect = [OnleiheAuthError("expired"), None]
    count = cli.recover_authentication(
        watcher, oidc_config, failed_operation="poll", login_attempts=3
    )
    assert count == 5
    cli.external_login_automated.assert_called_with(
        watcher,
        username="reader",
        password="dummy-secret",
        headless=False,
        timeout_secs=60,
    )


def test_automatic_login_disabled(oidc_config: AppConfig, watcher: Mock) -> None:
    oidc_config.external_auth.auto_login = False
    watcher.refresh.side_effect = OnleiheAuthError("expired")
    with pytest.raises(OnleiheAuthError, match="expired"):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=True))
    cli.external_login_automated.assert_not_called()
    cli.notify_external_auth_required.assert_called_once()


@pytest.mark.parametrize("missing", ["username", "password"])
def test_missing_credentials_only_block_automated_login(
    oidc_config: AppConfig, watcher: Mock, missing: str
) -> None:
    setattr(oidc_config.external_auth, missing, None)
    cli.login(watcher, oidc_config)
    watcher.refresh.assert_called_once()
    watcher.refresh.side_effect = OnleiheAuthError("expired")
    with pytest.raises(cli.ConfigError, match="requires library credentials"):
        cli.login(watcher, oidc_config)
    cli.external_login_automated.assert_not_called()


@pytest.mark.parametrize("browser", [False, True])
def test_explicit_login_never_uses_automatic_flow(
    oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, browser: bool
) -> None:
    monkeypatch.delenv("ONLEIHARR_EXTERNAL_USERNAME", raising=False)
    monkeypatch.delenv("ONLEIHARR_EXTERNAL_PASSWORD", raising=False)
    path = oidc_config.config_path
    original = path.read_text().split("auto_login = true")[0] + "auto_login = true\n"
    path.write_text(original)
    monkeypatch.setattr(cli, "recover_invalid_config_or_exit", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sys, "stdin", TtyStringIO())
    monkeypatch.setattr(sys, "stdout", TtyStringIO())
    monkeypatch.setattr(cli, "external_login_automated", Mock())
    save = Mock(wraps=cli.save_session)
    monkeypatch.setattr(cli, "save_session", save)
    monkeypatch.setattr(
        cli.OnleiheClient, "_post_auth", lambda *a, **kw: {"accessToken": "token"}
    )

    def exchange(client: cli.OnleiheClient) -> cli.SessionState:
        return client.login_open_id("dummy", redirect_url="https://example.onleihe.de")

    manual = Mock(side_effect=exchange)
    managed = Mock(side_effect=exchange)
    monkeypatch.setattr(cli, "external_login_manual", manual)
    monkeypatch.setattr(cli, "external_login_browser", managed)
    args = ["--login", "-c", str(oidc_config.config_path)]
    if browser:
        args.append("--login-browser")
    assert cli.main(args) == 0
    assert path.read_text() == original
    save.assert_called_once()
    assert (
        cli.load_session(oidc_config.credentials.session_path).access_token == "token"
    )
    assert (manual.call_count, managed.call_count) == ((0, 1) if browser else (1, 0))
    cli.external_login_automated.assert_not_called()


def test_upa_startup_does_not_import_playwright(
    oidc_config: AppConfig, watcher: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    original_import = builtins.__import__

    def check_import(name, *args, **kwargs):
        if name.split(".")[0] == "playwright":
            pytest.fail("UPA tried to import Playwright")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", check_import)
    config = oidc_config
    config.credentials.auth_type = "upa"
    config.credentials.username = "upauser"
    config.credentials.password = "upapass"
    cli.run_loop(config, SimpleNamespace(test_notification=False, once=True))
    watcher.login.assert_called_once_with(
        "upauser",
        "upapass",
        onleihe_id="oid",
        library_id="lid",
        onleihe_name=None,
        library_name=None,
    )
    cli.external_login_automated.assert_not_called()


@pytest.mark.parametrize("available", [True, False])
def test_oidc_recovery_never_repeats_completed_account_actions(
    watcher: Mock,
    oidc_config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
) -> None:
    item = watched_media(product_id="book", available=available)
    cli.fetch_all_watched_media.side_effect = [
        cli.WatchPollResult([], successful_sources={"test"}),
        cli.WatchPollResult([item]),
        cli.WatchPollResult([item]),
    ]
    watcher.lend.return_value = {}
    notify = Mock(side_effect=[OnleiheAuthError("expired"), True])
    monkeypatch.setattr(cli, "notify", notify)

    class Done(Exception):
        pass

    cli.time.sleep.side_effect = [None, Done]
    with pytest.raises(Done):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    assert (watcher.lend.call_count, watcher.reserve.call_count) == (
        (1, 0) if available else (0, 1)
    )
    cli.external_login_automated.assert_called_once()
    assert notify.call_count == 2


@pytest.mark.parametrize("runtime", [False, True])
def test_automated_session_saved_once_and_reused(
    oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, runtime: bool
) -> None:
    save = Mock(wraps=cli.save_session)
    monkeypatch.setattr(cli, "save_session", save)
    post = Mock(
        side_effect=[
            {"accessToken": "new", "refreshToken": "refresh"},
            {"accessToken": "renewed"},
        ]
    )
    monkeypatch.setattr(cli.OnleiheClient, "_post_auth", post)

    def exchange(client: cli.OnleiheClient, **kwargs: object) -> cli.SessionState:
        return client.login_open_id("dummy", redirect_url="https://example.onleihe.de")

    automated = Mock(side_effect=exchange)
    monkeypatch.setattr(cli, "external_login_automated", automated)
    with cli.create_onleihe_client(oidc_config) as client:
        if runtime:
            assert (
                cli.recover_authentication(
                    client, oidc_config, failed_operation="poll", login_attempts=0
                )
                == 1
            )
        else:
            cli.login(client, oidc_config)
        save.assert_called_once_with(
            oidc_config.credentials.session_path, client.session
        )
    with cli.create_onleihe_client(oidc_config) as client:
        cli.login(client, oidc_config)
        assert client.session.access_token == "renewed"
    automated.assert_called_once()
    assert save.call_count == 2
    assert (
        cli.load_session(oidc_config.credentials.session_path).access_token == "renewed"
    )


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("limit", [1, 3])
def test_watch_rejections_are_bounded(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch,
    available: bool, limit: int,
) -> None:
    oidc_config.general.max_action_attempts = limit
    media = watched_media(product_id="book", available=available)
    action = watcher.lend if available else watcher.reserve
    action.side_effect = OnleiheAPIError("private", status_code=409)
    clock = Mock(return_value=0)
    monkeypatch.setattr(cli.time, "monotonic", clock)
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(media)
    for now, attempts in [(0, 1), (899, 1), (900, 2), (4499, 2), (4500, 3)]:
        clock.return_value = now
        done = cli.process_watch_action(
            pending, watcher, oidc_config, None, None, set(), set(), listed=True
        )
        assert action.call_count == attempts
        assert done == (attempts == limit)
        if done:
            break
    assert notify.call_count == (1 if limit == 1 else 2)
    assert "private" not in str(notify.call_args_list)
    assert "check manually" in notify.call_args.args[4]


@pytest.mark.parametrize("confirmed", [True, False])
def test_uncertain_action_only_retries_delivery(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    item = watched_media(product_id="book", available=True)
    watcher.lend.side_effect = OnleiheAPIError("timeout")
    watcher.get_my_media_items.return_value = [
        SimpleNamespace(product_id="book", lend_id="loan", acsm_url=None)
    ] if confirmed else []
    notify = Mock(side_effect=[False, True])
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(item)
    args = (pending, watcher, oidc_config, None, None, set(), set())
    checks = 1 if confirmed else 3
    for _ in range(checks):
        notify.assert_not_called()
        assert not cli.process_watch_action(*args, listed=True)
    assert cli.process_watch_action(*args, listed=False)
    watcher.lend.assert_called_once()
    assert watcher.get_my_media_items.call_count == checks
    assert notify.call_args_list[0] == notify.call_args_list[1]
    assert ("confirmed" if confirmed else "check manually") in notify.call_args.args[4]


def test_retry_success_preserves_download_on_delivery_failure(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "book.epub"
    action = Mock(side_effect=[OnleiheAPIError("busy", status_code=409), ("lent", path)])
    monkeypatch.setattr(cli, "maybe_lend_or_reserve", action)
    monkeypatch.setattr(cli.time, "monotonic", Mock(side_effect=[0, 900]))
    notify = Mock(side_effect=[True, False, True])
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(watched_media(product_id="book", available=True))
    args = (pending, watcher, oidc_config, None, None, set(), set())
    assert not cli.process_watch_action(*args, listed=True)
    assert not cli.process_watch_action(*args, listed=True)
    assert cli.process_watch_action(*args, listed=True)
    assert action.call_count == 2
    assert "will retry" in notify.call_args_list[0].args[4]
    assert notify.call_args_list[1] == notify.call_args_list[2]
    assert notify.call_args.args[4:] == ("lent", path)


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize(
    "failure",
    ["refresh", "refresh_401", "connect", "connect_timeout", "pool", "read", "write", "server"],
)
def test_retry_depends_on_submission(
    available: bool, failure: str, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[str] = []
    errors = {
        "connect": httpx2.ConnectError,
        "connect_timeout": httpx2.ConnectTimeout,
        "pool": httpx2.PoolTimeout,
        "read": httpx2.ReadTimeout,
        "write": httpx2.WriteTimeout,
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.url.path)
        if request.url.path.endswith("/refresh"):
            if failure == "refresh":
                raise httpx2.ReadTimeout("refresh timeout")
            return httpx2.Response(503)
        if failure == "refresh_401":
            return httpx2.Response(401)
        if failure in errors:
            raise errors[failure]("transport error")
        return httpx2.Response(503)

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as transport:
        client = cli.OnleiheClient(onleihe_id="oid", library_id="lid", client=transport)
        client.session = cli.SessionState(
            access_token="dummy", refresh_token="dummy", user_id="uid",
            expires_at=1 if failure == "refresh" else None,
        )
        check = Mock(return_value=[])
        monkeypatch.setattr(client, "get_my_media_items", check)
        monkeypatch.setattr(client, "maintenance_active", Mock(return_value=False))
        monkeypatch.setattr(cli, "notify", Mock(return_value=True))
        pending = cli.PendingAction(watched_media(product_id="book", available=available))
        args = (pending, client, oidc_config, None, None, set(), set())
        settled = cli.process_watch_action(*args, listed=True)
        assert len(requests) == (2 if failure == "refresh_401" else 1)
        if failure in errors:
            assert errors[failure].__name__ in caplog.text
            assert "HTTP None" not in caplog.text
            assert "transport error" not in caplog.text
        if failure in {"read", "write", "server"}:
            checks = 3 if available else 1
            for _ in range(checks - 1):
                assert not settled
                settled = cli.process_watch_action(*args, listed=False)
            assert settled
            assert check.call_count == checks
            assert len(requests) == 1
            assert pending.retry_at is None
        else:
            assert not settled
            check.assert_not_called()
            assert pending.retry_at is not None
            client.session.expires_at = None
            action = Mock(return_value={})
            monkeypatch.setattr(client, "lend" if available else "reserve", action)
            monkeypatch.setattr(cli.time, "monotonic", Mock(return_value=pending.retry_at))
            assert cli.process_watch_action(*args, listed=True)
            action.assert_called_once_with("book")


def test_auth_recovery_after_accepted_lend_only_checks_account(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = watched_media(product_id="book", available=True)
    expired = OnleiheAuthError("expired")
    expired.after_lend = True
    watcher.lend.side_effect = expired
    watcher.get_my_media_items.return_value = []
    cli.fetch_all_watched_media.side_effect = [
        cli.WatchPollResult([], successful_sources={"test"}),
        cli.WatchPollResult([media]),
        *[cli.WatchPollResult([])] * 3,
        KeyboardInterrupt,
    ]
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    watcher.lend.assert_called_once()
    assert watcher.get_my_media_items.call_count == 3
    cli.external_login_automated.assert_called_once()
    assert "check manually" in notify.call_args.args[4]


def test_thema_hierarchy_preserves_filters_and_keyword_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch = WatchCategory(
        category_ids=[], thema_codes=["U", "F"], keywords=["python"],
        media_types=["E_MAGAZINE"], filters=[{"field": "language", "values": ["ger"]}],
    )
    with cli.OnleiheClient(onleihe_id="oid") as client:
        client.session = cli.SessionState(access_token="dummy")
        post = Mock(return_value={"content": [
            {"product": {"id": "1", "title": "Python", "mediaType": "E_MAGAZINE"}},
            {"product": {"id": "2", "title": "Other", "mediaType": "E_MAGAZINE"}},
        ]})
        monkeypatch.setattr(client, "_post", post)
        result = fetch_category_watch_media(client, watch)
        assert [media.product_id for media in result.media] == ["1"]
        body = post.call_args.kwargs["json"]
        assert body["size"] == 50
        assert body["sort"] == [{"field": watch.sort_field, "order": "DESC"}]
        assert body["postFilters"] == [
            {"field": "themaCategories.id", "values": ["U", "F"], "type": "HIERARCHY", "operator": "OR"},
            {"field": "mediaType", "values": ["E_MAGAZINE"]},
            {"field": "language", "values": ["ger"]},
        ]
        with pytest.raises(ValueError):
            client.search_thema_categories([], sort=[], post_filters=[])
        post.assert_called_once()


def test_unconfirmed_job_checks_account_before_reporting(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher.lend.return_value = {"lend_unconfirmed": True}
    watcher.get_my_media_items.return_value = []
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(watched_media(product_id="book", available=True))
    args = (pending, watcher, oidc_config, None, None, set(), set())
    for _ in range(2):
        assert not cli.process_watch_action(*args, listed=True)
        notify.assert_not_called()
    assert cli.process_watch_action(*args, listed=True)
    watcher.lend.assert_called_once()
    assert watcher.get_my_media_items.call_count == 3
    watcher.reserve.assert_not_called()
    assert "outcome unknown" in notify.call_args.args[4]


def test_undelivered_notice_survives_another_rejection(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher.reserve.side_effect = OnleiheAPIError("rejected", status_code=409)
    monkeypatch.setattr(cli.time, "monotonic", Mock(side_effect=[0, 900, 900, 1000]))
    notify = Mock(side_effect=[False, True])
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(watched_media(product_id="book", available=False))
    args = (pending, watcher, oidc_config, None, None, set(), set())
    for _ in range(3):
        assert not cli.process_watch_action(*args, listed=True)
    assert watcher.reserve.call_count == 2
    assert notify.call_count == 2
    assert notify.call_args_list[0] == notify.call_args_list[1]


@pytest.mark.parametrize("interrupt", ["auth", "maintenance"])
def test_retry_notice_survives_recovery(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    rejected = OnleiheAPIError("limit", status_code=409)
    interruption = OnleiheAuthError("expired") if interrupt == "auth" else rejected
    watcher.reserve.side_effect = [rejected, interruption, rejected, {}]
    if interrupt == "maintenance":
        watcher.maintenance_active.side_effect = [False, True, False]
    clock = Mock(return_value=0)
    monkeypatch.setattr(cli.time, "monotonic", clock)
    notify = Mock(side_effect=[False, True, True])
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(watched_media(product_id="book", available=False))
    args = (pending, watcher, oidc_config, None, None, set(), set())
    assert not cli.process_watch_action(*args, listed=True)
    clock.return_value = 900
    with pytest.raises(OnleiheAuthError if interrupt == "auth" else cli.MaintenanceDetectedError):
        cli.process_watch_action(*args, listed=True)
    assert pending.failures == 1
    assert not cli.process_watch_action(*args, listed=True)
    assert pending.failures == 2
    assert notify.call_count == 2
    assert notify.call_args_list[0] == notify.call_args_list[1]
    clock.return_value = 4500
    assert cli.process_watch_action(*args, listed=True)
    assert "auto reserved" in notify.call_args.args[4]
    assert watcher.reserve.call_count == 4


@pytest.mark.parametrize("enabled, allowed", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("thema", [False, True])
def test_unmatched_category_filter(
    oidc_config: AppConfig, enabled: bool, allowed: bool, thema: bool
) -> None:
    client = Mock(host=FakeClient.host)
    page = FakeClient().search_media(raw_body={})
    client.search_thema_categories.return_value = page
    client.build_category_search_body.return_value = {}
    client.search_media.return_value = page
    oidc_config.general.watch_categories = [
        WatchCategory(
            category_ids=[] if thema else ["cat"],
            thema_codes=["WT"] if thema else [],
            keywords=["Python"],
            notify_unmatched=allowed,
        )
    ]
    oidc_config.notification.events = frozenset({"unmatched_media"} if enabled else set())
    result = fetch_all_watched_media(client, oidc_config)
    assert [m.product_id for m in result.media] == ["book-1", "audio-1"]
    expected = ["book-2"] if enabled and allowed else []
    assert [m.product_id for m in result.unmatched] == expected
    assert all(not m.keyword_matched for m in result.unmatched)


@pytest.mark.parametrize("available", [True, False])
def test_unmatched_delivery_is_independent_of_actions(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, available: bool
) -> None:
    oidc_config.notification.events = frozenset({"unmatched_media"})
    target = Mock()
    target.notify.side_effect = [False, True]
    monkeypatch.setattr(cli, "build_apprise", lambda config: target)
    download = Mock()
    monkeypatch.setattr(cli, "download_acsm_with_gourou", download)
    item = replace(
        watched_media(product_id="book", available=available),
        keyword_required=True, keyword_matched=False, media_type="E_BOOK",
    )
    old = replace(item, product_id="old", title="Old")
    other = replace(item, source="other")
    sources = frozenset({"test", "other"})
    cli.fetch_all_watched_media.side_effect = [
        cli.WatchPollResult([], successful_sources=sources, unmatched=[old]),
        cli.WatchPollResult([], successful_sources=sources, unmatched=[old, item, other]),
        cli.WatchPollResult([], successful_sources=sources),
        cli.WatchPollResult([], successful_sources=sources, unmatched=[item]),
        KeyboardInterrupt,
    ]
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    assert target.notify.call_count == 2
    assert target.notify.call_args_list[0] == target.notify.call_args_list[1]
    body = target.notify.call_args.kwargs["body"]
    assert item.title in body and cli.availability_text(item) in body
    watcher.lend.assert_not_called()
    watcher.reserve.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("product", [False, True])
@pytest.mark.parametrize("send_match", [False, True])
def test_match_supersedes_unmatched_delivery(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch,
    product: bool, send_match: bool,
) -> None:
    oidc_config.notification.events = frozenset(
        {"unmatched_media", "new_media"} if send_match else {"unmatched_media"}
    )
    target = Mock()
    monkeypatch.setattr(cli, "build_apprise", lambda config: target)
    match = replace(watched_media(product_id="book", available=True), keyword_required=not product)
    other = replace(match, source="other", keyword_required=True, keyword_matched=False)
    sources = frozenset({"test", "other"})
    watcher.lend.return_value = {}
    cli.fetch_all_watched_media.side_effect = [
        cli.WatchPollResult([], successful_sources=sources),
        cli.WatchPollResult([match], successful_sources=sources, unmatched=[other]),
        cli.WatchPollResult([], successful_sources=sources, unmatched=[other]),
        KeyboardInterrupt,
    ]
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    watcher.lend.assert_called_once_with("book")
    assert target.notify.call_count == int(send_match)
    if send_match:
        assert "auto lent" in target.notify.call_args.kwargs["body"]


def test_unmatched_notice_does_not_block_later_keyword_match(
    oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Mock(host=FakeClient.host)
    client.maintenance_active.return_value = False
    client.build_category_search_body.return_value = {}
    client.lend.return_value = {}
    target = Mock()
    monkeypatch.setattr(cli, "create_onleihe_client", lambda config: client)
    monkeypatch.setattr(cli, "login", Mock())
    monkeypatch.setattr(cli, "build_gourou_client", lambda config: None)
    monkeypatch.setattr(cli, "build_apprise", lambda config: target)
    monkeypatch.setattr(cli.time, "sleep", Mock())
    oidc_config.external_auth.auto_login = False
    oidc_config.notification.events = frozenset({"new_media", "unmatched_media"})
    oidc_config.general.watch_categories = [WatchCategory(category_ids=["cat"], keywords=["Japan"])]
    old = MediaItem("old", "old", "Old", None, "E_AUDIO")
    item = MediaItem("id", "id", "Travel", None, "E_AUDIO", availability={"isAvailable": True})
    client.search_media.side_effect = [
        OnleiheAPIError("temporary"),
        SearchResultPage(items=[old]),
        SearchResultPage(items=[old, item]),
        SearchResultPage(items=[replace(item, subtitle="Japan")]),
        SearchResultPage(items=[item]),
        KeyboardInterrupt,
    ]
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    client.lend.assert_called_once_with("id")
    client.reserve.assert_not_called()
    messages = [call.kwargs["body"] for call in target.notify.call_args_list]
    assert len(messages) == 2
    assert "Travel" in messages[0] and "available" in messages[0]
    assert "Japan" in messages[1] and "auto lent" in messages[1]


@pytest.mark.parametrize("checks", [2, 3])
def test_delayed_loan_confirmation_after_title_disappears(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, checks: int
) -> None:
    watcher.lend.side_effect = OnleiheAPIError("timeout")
    loan = SimpleNamespace(product_id="book", lend_id="loan", acsm_url=None)
    watcher.get_my_media_items.side_effect = [OnleiheAPIError("temporary")] + [
        [] for _ in range(checks - 2)
    ] + [[loan]]
    media = watched_media(product_id="book", available=True)
    cli.fetch_all_watched_media.side_effect = [
        cli.WatchPollResult([], successful_sources={"test"}),
        cli.WatchPollResult([media]),
        *[cli.WatchPollResult([])] * 3,
        KeyboardInterrupt,
    ]
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    watcher.lend.assert_called_once_with("book")
    watcher.reserve.assert_not_called()
    assert watcher.get_my_media_items.call_count == checks
    notify.assert_called_once()
    assert "confirmed" in notify.call_args.args[4]


def test_uncertain_fallback_reservation_gets_one_check(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher.lend.side_effect = OnleiheAPIError(
        "gone", status_code=409, payload={"messageId": "no-available-licences"}
    )
    watcher.reserve.side_effect = OnleiheAPIError("timeout")
    watcher.get_my_media_items.return_value = []
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(watched_media(product_id="book", available=True))
    assert cli.process_watch_action(
        pending, watcher, oidc_config, None, None, set(), set(), listed=True
    )
    watcher.lend.assert_called_once_with("book")
    watcher.reserve.assert_called_once_with("book")
    watcher.get_my_media_items.assert_called_once()
    assert pending.action == "reserve"
    assert "check manually" in notify.call_args.args[4]


@pytest.mark.parametrize("maintenance", [True, False])
def test_interrupted_account_check_preserves_budget(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, maintenance: bool
) -> None:
    watcher.lend.side_effect = OnleiheAPIError("timeout")
    if maintenance:
        watcher.maintenance_active.side_effect = [False, False, True]
        failure = OnleiheAPIError("maintenance")
    else:
        failure = OnleiheAuthError("expired")
    watcher.get_my_media_items.side_effect = [[], failure, [], []]
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    pending = cli.PendingAction(watched_media(product_id="book", available=True))
    args = (pending, watcher, oidc_config, None, None, set(), set())
    assert not cli.process_watch_action(*args, listed=True)
    with pytest.raises(cli.MaintenanceDetectedError if maintenance else OnleiheAuthError):
        cli.process_watch_action(*args, listed=True)
    assert pending.checks == 1
    assert not cli.process_watch_action(*args, listed=True)
    notify.assert_not_called()
    assert cli.process_watch_action(*args, listed=True)
    notify.assert_called_once()
    watcher.lend.assert_called_once()


def test_rejection_diagnostics_are_redacted_for_apprise(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    watcher.lend.side_effect = OnleiheAPIError(
        "private server text", status_code=409,
        payload={"messageId": "limit-reached", "token": "private token"},
    )
    target = Mock()
    monkeypatch.setattr(cli, "notify", Mock(return_value=True))
    pending = cli.PendingAction(watched_media(product_id="book", available=True))
    with cli.forward_logs(target, "ERROR"):
        assert not cli.process_watch_action(
            pending, watcher, oidc_config, None, None, set(), set(), listed=True
        )
    assert "Auto lend for 'Test Book' (attempt 1/3)" in caplog.text
    assert "HTTP 409, messageId limit-reached" in caplog.text
    assert "private" not in caplog.text
    assert "Traceback" not in caplog.text
    target.notify.assert_called_once()
    body = target.notify.call_args.kwargs["body"]
    assert "409" in body and "1/3" in body
    assert all(value not in body for value in ("Test Book", "limit-reached", "private"))


@pytest.mark.parametrize("checking", [False, True])
def test_unexpected_failure_logs_only_safe_frame_locations(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, checking: bool,
) -> None:
    def fail_with_secret(*args: object, **kwargs: object) -> None:
        raise RuntimeError("https://example.org/private?token=secret")

    if checking:
        watcher.reserve.side_effect = OnleiheAPIError("private")
        watcher.get_my_media_items.side_effect = fail_with_secret
    else:
        watcher.reserve.side_effect = fail_with_secret
    monkeypatch.setattr(cli, "notify", Mock(return_value=True))
    pending = cli.PendingAction(watched_media(product_id="book", available=False))
    assert cli.process_watch_action(
        pending, watcher, oidc_config, None, None, set(), set(), listed=True
    )
    assert "reserve" in caplog.text and "Test Book" in caplog.text
    assert "RuntimeError" in caplog.text and "fail_with_secret" in caplog.text
    assert "private" not in caplog.text and "token=secret" not in caplog.text
    assert "HTTP None" not in caplog.text
    assert ("My Media check 1/1" if checking else "attempt 1/3") in caplog.text


def stock_item(timestamp: object, title: str | None = None) -> MediaItem:
    return parse_media_item(
        {
            "productId": uuid4().hex,
            "product": {"title": title or uuid4().hex, "mediaType": "E_BOOK"},
            "lastInStockDate": timestamp,
            "status": {"availabilityInformation": {"isAvailable": True}},
        }
    )


@pytest.mark.parametrize("matched", [False, True])
def test_old_title_entering_slot_50_is_not_new(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, matched: bool
) -> None:
    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_all_watched_media)
    notify = Mock(return_value=True)
    monkeypatch.setattr(cli, "notify", notify)
    watcher.host = FakeClient.host
    watcher.build_category_search_body.return_value = {}
    watcher.lend.return_value = {}
    keyword = uuid4().hex
    oidc_config.general.watch_categories = [
        WatchCategory(category_ids=[uuid4().hex], keywords=[keyword])
    ]
    oidc_config.notification.events = frozenset({"new_media"} if matched else {"unmatched_media"})
    title = keyword if matched else None
    newest = "2021-03-10T12:00:00Z"
    older = "2021-02-01T12:00:00Z"
    initial = [stock_item(newest)] + [stock_item(older) for _ in range(49)]
    shifted = initial[:-1] + [stock_item(older, title)]
    arrivals = [
        stock_item("2021-03-12T12:00:00Z", title),
        stock_item("2021-03-11T12:00:00Z", title),  # Indexed late.
        stock_item("2021-03-10T13:00:00+01:00", title),  # Same instant as newest.
    ]
    watcher.search_media.side_effect = [
        OnleiheAPIError("temporary"),
        SearchResultPage(items=initial),
        SearchResultPage(items=shifted),
        *(SearchResultPage(items=[item]) for item in arrivals),
        KeyboardInterrupt,
    ]
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    expected = [item.product_id for item in arrivals]
    assert [call.args[3].product_id for call in notify.call_args_list] == expected
    assert [call.args[0] for call in watcher.lend.call_args_list] == (expected if matched else [])
    watcher.reserve.assert_not_called()


@pytest.mark.parametrize("missing", [None, "invalid", "2021-03-01", 123])
def test_stock_filter_respects_source_missing_dates_and_retries(
    oidc_config: AppConfig, missing: object
) -> None:
    client = Mock(host=FakeClient.host)
    client.build_category_search_body.return_value = {}
    title = uuid4().hex
    oidc_config.general.watch_categories = [
        WatchCategory(category_ids=[uuid4().hex], keywords=[title]),
        WatchCategory(category_ids=[uuid4().hex], keywords=[title], sort_field="publicationDate"),
        WatchCategory(category_ids=[], thema_codes=[uuid4().hex], keywords=[title]),
    ]
    recent = stock_item("2021-03-10T12:00:00Z", title)
    old = stock_item("2021-02-01T12:00:00Z", title)
    unknown = stock_item(missing, title)
    assert unknown.last_in_stock is None
    client.search_media.return_value = SearchResultPage(items=[recent])
    client.search_thema_categories.return_value = SearchResultPage(items=[old])
    first = fetch_all_watched_media(client, oidc_config)
    baselines = {}
    cli.filter_category_backfill(first, baselines, set(), {})
    assert len(baselines) == 2

    client.search_media.return_value = SearchResultPage(items=[old, unknown])
    client.search_thema_categories.return_value = SearchResultPage(items=[old])
    poll = fetch_all_watched_media(client, oidc_config)
    primed = set(first.successful_sources)
    filtered = cli.filter_category_backfill(poll, baselines, primed, {})
    assert filtered.media == poll.media[1:]
    pending = {poll.media[0].product_id: cli.PendingAction(poll.media[0])}
    assert cli.filter_category_backfill(poll, baselines, primed, pending).media == poll.media


@pytest.mark.parametrize("interrupt", ["auth", "maintenance"])
def test_interrupted_submission_uses_latest_availability(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    media = replace(watched_media(product_id=uuid4().hex, available=False), title=uuid4().hex)
    available = replace(media, available=True)
    if interrupt == "auth":
        watcher.reserve.side_effect = OnleiheAuthError("expired")
    else:
        watcher.reserve.side_effect = cli.MaintenanceDetectedError("maintenance")
    watcher.lend.return_value = {}
    cli.fetch_all_watched_media.side_effect = [
        cli.WatchPollResult([], successful_sources={media.source}),
        cli.WatchPollResult([media]),
        cli.WatchPollResult([available]),
        cli.WatchPollResult([media]),
        KeyboardInterrupt,
    ]
    notify = Mock(side_effect=[False, True])
    monkeypatch.setattr(cli, "notify", notify)
    with pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    watcher.reserve.assert_called_once_with(media.product_id)
    watcher.lend.assert_called_once_with(media.product_id)
    assert [call.args[3] for call in notify.call_args_list] == [available, available]


@pytest.mark.parametrize("lookup", [False, True])
def test_reconciled_loan_download_survives_delivery_retry(
    watcher: Mock,
    oidc_config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lookup: bool,
) -> None:
    media = replace(
        watched_media(product_id=uuid4().hex, available=True),
        title=uuid4().hex,
        media_type="E_BOOK",
    )
    url = f"https://example.invalid/{uuid4().hex}"
    loan = MediaItem(
        id=media.product_id,
        product_id=media.product_id,
        title=media.title,
        subtitle=None,
        media_type=media.media_type,
        lend_id=uuid4().hex,
        acsm_url=None if lookup else url,
    )
    watcher.lend.side_effect = OnleiheAPIError("timeout")
    watcher.get_my_media_items.side_effect = [[], [], [loan]]
    path = tmp_path / f"{uuid4().hex}.epub"
    download = Mock(return_value=(True, path))
    notify = Mock(side_effect=[False, True])
    monkeypatch.setattr(cli, "download_acsm_with_gourou", download)
    monkeypatch.setattr(cli, "notify", notify)
    rented: set[str] = set()
    downloaded: set[str] = set()
    args = (cli.PendingAction(media), watcher, oidc_config, None, Mock(), rented, downloaded)
    assert not cli.process_watch_action(*args, listed=True)
    assert not cli.process_watch_action(*args, listed=False)
    if lookup:
        watcher.get_player_licence.side_effect = [OnleiheAuthError("expired"), {"acsm_url": url}]
        with pytest.raises(OnleiheAuthError):
            cli.process_watch_action(*args, listed=False)
        notify.assert_not_called()
    assert not cli.process_watch_action(*args, listed=False)
    assert rented == downloaded == {media.product_id}
    assert cli.process_watch_action(*args, listed=False)
    assert watcher.get_my_media_items.call_count == 3
    assert watcher.get_player_licence.call_count == (2 if lookup else 0)
    watcher.lend.assert_called_once_with(media.product_id)
    download.assert_called_once()
    assert download.call_args.kwargs["acsm_url"] == url
    assert [call.args[5] for call in notify.call_args_list] == [path, path]


@pytest.mark.parametrize("enabled", [False, True])
def test_watch_journal_priming_recovery_and_new_items(
    watcher: Mock, oidc_config: AppConfig, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, enabled: bool,
) -> None:
    monkeypatch.setattr(cli, "fetch_all_watched_media", fetch_all_watched_media)
    monkeypatch.setattr(cli, "normalize_product_watch_ids", lambda client, ids: ids)
    notify = Mock(return_value=False)
    monkeypatch.setattr(cli, "notify", notify)
    watcher.host = FakeClient.host
    watcher.build_category_search_body.return_value = {}
    watcher.reserve.return_value = {}
    title, label, keyword = uuid4().hex, uuid4().hex, uuid4().hex
    series = ProductDetails(uuid4().hex, uuid4().hex, title, None, "SERIES")
    issue, extra = stock_item(None), stock_item(None)
    initial = replace(series, included_media=[issue])
    expanded = replace(series, included_media=[issue, extra])
    watcher.get_product.side_effect = [initial, initial, expanded, expanded]
    old = stock_item("2021-01-02T00:00:00Z")
    page = SearchResultPage(items=[
        old, stock_item(None, keyword), stock_item(None), stock_item("2021-01-01T00:00:00Z"),
    ])
    watcher.search_media.side_effect = [
        OnleiheAPIError("temporary"), SearchResultPage(items=[old]), page, page,
    ]
    oidc_config.general.watch_product_ids = [series.product_id]
    oidc_config.general.watch_categories = [
        WatchCategory(category_ids=[uuid4().hex], keywords=[keyword], description=label)
    ]
    oidc_config.notification.events = frozenset({"unmatched_media"} if enabled else set())
    cli.time.sleep.side_effect = [None, None, None, KeyboardInterrupt]
    with caplog.at_level(logging.INFO), pytest.raises(KeyboardInterrupt):
        cli.run_loop(oidc_config, SimpleNamespace(test_notification=False, once=False))
    summaries = [r for r in caplog.records if "watch '" in r.getMessage()]
    assert all(r.levelno == logging.INFO and r.local_only for r in summaries)
    assert [r.getMessage() for r in summaries] == [
        f"Primed product watch '{title}': 1 item.",
        f"Product watch '{title}': 1 item, 0 new.",
        f"Primed category watch '{label}': 1 item, 0 matched, 1 unmatched.",
        f"Product watch '{title}': 2 items, 1 new.",
        f"Category watch '{label}': 4 items, 1 matched, 3 unmatched, 2 new (1 matched, 1 unmatched).",
        f"Product watch '{title}': 2 items, 0 new.",
        f"Category watch '{label}': 4 items, 1 matched, 3 unmatched, 0 new.",
    ]
