from __future__ import annotations

import gzip
from typing import Any
from uuid import uuid4

import httpx2
import pytest

from onleiharr._vendor.onleihe.client import DEFAULT_USER_AGENT
from onleiharr._vendor.onleihe.client import OnleiheClient
from onleiharr._vendor.onleihe.exceptions import OnleiheAPIError
from onleiharr._vendor.onleihe.exceptions import OnleiheAuthError
from onleiharr._vendor.onleihe.exceptions import OnleiheNotFoundError
from onleiharr._vendor.onleihe.models import JobStatus
from onleiharr._vendor.onleihe.models import SessionState
from onleiharr._vendor.onleihe.parsers import parse_job_status
from onleiharr._vendor.onleihe.parsers import parse_product_details
from onleiharr._vendor.onleihe.parsers import parse_session


def test_product_details_include_container_product_includes():
    product = parse_product_details(
        {
            "productId": "series-root",
            "product": {
                "id": "series-root",
                "title": "Stiftung Warentest Finanzen",
                "mediaType": "E_MAGAZINE",
                "includes": [
                    {
                        "productId": "issue-1",
                        "product": {
                            "id": "issue-1",
                            "title": "Stiftung Warentest Finanzen 06/2026",
                            "mediaType": "E_MAGAZINE",
                            "publicationDate": "2026-05-20T03:30:00Z",
                            "covers": [
                                {
                                    "type": "TEASER_LARGE",
                                    "size": 37,
                                    "uri": "https://static.example/teaser-large.jpg",
                                },
                                {
                                    "type": "IMAGE_SMALL",
                                    "size": 115,
                                    "uri": "https://static.example/image-small.jpg",
                                },
                            ],
                        },
                        "status": {"availabilityInformation": {"isAvailable": True}},
                    },
                    {
                        "productId": "issue-2",
                        "product": {
                            "id": "issue-2",
                            "title": "Stiftung Warentest Finanzen 05/2026",
                            "mediaType": "E_MAGAZINE",
                        },
                    },
                ],
            },
        }
    )

    assert [item.product_id for item in product.included_media] == ["issue-1", "issue-2"]
    assert product.included_media[0].publication_date == "2026-05-20T03:30:00Z"
    assert product.included_media[0].availability == {"isAvailable": True}
    assert product.included_media[0].cover_url == "https://static.example/image-small.jpg"


def test_parse_session_accepts_refresh_token_response_shape():
    session = parse_session({"token": "not-a-jwt"}, username="user")

    assert session.access_token == "not-a-jwt"
    assert session.username == "user"


def test_build_open_id_authorization_url_uses_discovered_provider_parameters():
    client = OnleiheClient(host="muenchen.onleihe.de")
    url = client.build_open_id_authorization_url(
        {
            "authorizationEndpoint": "https://ssl.muenchen.de/oidcp/authorize",
            "standardParams": {"client_id": "onleihe001", "response_type": "code"},
            "additionalParams": {"unused": None},
        },
        redirect_url="https://muenchen.onleihe.de",
        state="expected-state",
    )
    assert url.startswith("https://ssl.muenchen.de/oidcp/authorize?")
    assert "client_id=onleihe001" in url
    assert "redirect_uri=https%3A%2F%2Fmuenchen.onleihe.de" in url
    assert "state=expected-state" in url
    assert "unused" not in url


def test_login_open_id_exchanges_code_with_onleihe_api():
    client = OnleiheClient(host="muenchen.onleihe.de", onleihe_id="onleihe-id", library_id="library-id")

    def fake_post(path, *, params=None, json=None, auth=True):
        assert path == "/user-application/v1/auth/login"
        assert json == {
            "libraryId": "library-id",
            "onleiheId": "onleihe-id",
            "openIdCode": "one-time-code",
            "openIdRedirectURL": "https://muenchen.onleihe.de",
        }
        assert auth is False
        return {"accessToken": "access", "refreshToken": "refresh"}

    client._post = fake_post  # type: ignore[method-assign]
    session = client.login_open_id("one-time-code", redirect_url="https://muenchen.onleihe.de")
    assert session.access_token == "access"
    assert session.refresh_token == "refresh"


def test_domain_mappings_use_httpx2_encodings_and_decode_gzip() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Accept-Encoding"] == client.headers["Accept-Encoding"]
        return httpx2.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            content=gzip.compress(b'[{"onleiheId":"test"}]'),
        )

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        assert OnleiheClient(client=client).get_domain_mappings() == [{"onleiheId": "test"}]


def test_login_does_not_send_stale_bearer_token():
    authorization_headers = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        authorization_headers.append(request.headers.get("Authorization"))
        return httpx2.Response(
            200,
            json={"accessToken": "new-access", "refreshToken": "new-refresh"},
        )

    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        library_id="library-id",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    client.session = SessionState(access_token="stale-access", refresh_token="stale-refresh")

    client.login("user", "password")

    assert authorization_headers == [None]


@pytest.mark.parametrize("status_code", [401, 403])
def test_refresh_reclassifies_rejected_token_as_auth_error(status_code):
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status_code, json={"message": "rejected"})

    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        library_id="library-id",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    client.session = SessionState(access_token="access", refresh_token="refresh")

    with pytest.raises(OnleiheAuthError) as exc_info:
        client.refresh()

    assert exc_info.value.status_code == status_code


def test_login_reclassifies_rejected_credentials_as_auth_error():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"message": "rejected"})

    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        library_id="library-id",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )

    with pytest.raises(OnleiheAuthError) as exc_info:
        client.login("user", "wrong-password")

    assert exc_info.value.status_code == 401


def test_parse_job_status_keeps_api_error():
    job = parse_job_status(
        {
            "id": "job-1",
            "state": "FAILED",
            "apiError": {
                "statusCode": 409,
                "messageId": "no-available-licences",
            },
        }
    )

    assert job.state == "FAILED"
    assert job.api_error == {"statusCode": 409, "messageId": "no-available-licences"}


def test_refresh_preserves_existing_session_context():
    persisted = []
    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        library_id="library-id",
        session_callback=persisted.append,
    )
    client.session = SessionState(
        access_token="old-access",
        refresh_token="old-refresh",
        user_id="user-id",
        profile_id="master",
        library_id="library-id",
        onleihe_id="onleihe-id",
        username="user",
    )

    def fake_post(path, *, params=None, json=None, auth=True):
        assert path == "/user-application/v1/auth/refresh"
        assert json == {"token": "old-refresh"}
        assert auth is False
        return {"token": "new-access"}

    client._post = fake_post  # type: ignore[method-assign]

    session = client.refresh()

    assert session.access_token == "new-access"
    assert session.refresh_token == "old-refresh"
    assert session.user_id == "user-id"
    assert session.library_id == "library-id"
    assert persisted == [session]


def test_lend_raises_api_error_when_lend_job_fails():
    client = OnleiheClient(host="example.invalid", onleihe_id="onleihe-id", library_id="library-id")
    client.session = SessionState(
        access_token="access",
        refresh_token="refresh",
        user_id="user-id",
        profile_id="master",
        library_id="library-id",
        onleihe_id="onleihe-id",
    )

    def fake_post(path, *, params=None, json=None, auth=True):
        return {"id": "job-1", "state": "IN_PROGRESS"}

    def fake_wait_for_job(job_id, *, timeout=30.0, poll_interval=1.0):
        return JobStatus(
            id=job_id,
            completed=False,
            state="FAILED",
            api_error={"statusCode": 409, "messageId": "no-available-licences"},
        )

    client._post = fake_post  # type: ignore[method-assign]
    client.wait_for_job = fake_wait_for_job  # type: ignore[method-assign]

    with pytest.raises(OnleiheAPIError) as exc_info:
        client.lend("product-id")

    assert exc_info.value.status_code == 409
    assert exc_info.value.payload == {"statusCode": 409, "messageId": "no-available-licences"}


def test_return_lend_uses_authenticated_onleihe_v3_endpoint():
    client = OnleiheClient(host="example.invalid", onleihe_id="onleihe-id", library_id="library-id")
    client.session = SessionState(
        access_token="access",
        user_id="user-id",
        profile_id="master",
        library_id="library-id",
        onleihe_id="onleihe-id",
    )
    calls = []

    def fake_delete(path, *, params=None, auth=True):
        calls.append((path, auth))
        return {}

    client._delete = fake_delete  # type: ignore[method-assign]

    assert client.return_lend("lend-1") == {}
    assert calls == [("/ui/v1/onleihe/onleihe-id/users/user-id/lends/lend-1", True)]


def test_anonymous_search_preserves_library_context_without_user_id():
    client = OnleiheClient(host="example.invalid", onleihe_id="onleihe-id", library_id="library-id")
    client.session = SessionState(
        access_token="access",
        refresh_token="refresh",
        user_id="user-id",
        profile_id="master",
        library_id="library-id",
        onleihe_id="onleihe-id",
    )
    calls: list[dict[str, Any] | None] = []

    def fake_post(path, *, params=None, json=None, auth=True):
        assert path == "/ui/v1/onleihe/onleihe-id/search"
        calls.append(params)
        return {"content": []}

    client._post = fake_post  # type: ignore[method-assign]

    client.search_media(raw_body={"query": [], "size": 50}, require_login=False)

    assert calls == [{"libraryId": "library-id"}]


def test_transport_timeout_is_normalized_to_api_error():
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out")

    http_client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        client=http_client,
    )

    with pytest.raises(OnleiheAPIError, match="ConnectTimeout"):
        client.maintenance_active()


def test_cross_origin_download_does_not_send_onleihe_bearer_token():
    authorization_headers: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        authorization_headers.append(request.headers.get("Authorization"))
        return httpx2.Response(200, content=b"acsm")

    http_client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = OnleiheClient(host="example.invalid", client=http_client)
    client.session = SessionState(access_token="secret-access-token")

    result = client.download_acsm("https://external-download.invalid/book.acsm?ticket=secret")

    assert result == b"acsm"
    assert authorization_headers == [None]


def test_same_origin_download_keeps_onleihe_bearer_token():
    authorization_headers: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        authorization_headers.append(request.headers.get("Authorization"))
        return httpx2.Response(200, content=b"acsm")

    http_client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = OnleiheClient(host="example.invalid", client=http_client)
    client.session = SessionState(access_token="secret-access-token")

    result = client.download_acsm("https://api.onleihe.de/drm/book.acsm?ticket=secret")

    assert result == b"acsm"
    assert authorization_headers == ["Bearer secret-access-token"]


def test_download_error_does_not_expose_url_secrets():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="failure")

    http_client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = OnleiheClient(host="example.invalid", client=http_client)

    with pytest.raises(OnleiheAPIError) as exc_info:
        client.download_acsm(
            "https://external-download.invalid/book.acsm?ticket=secret-download-token"
        )

    assert "https://external-download.invalid/book.acsm" in str(exc_info.value)
    assert "secret-download-token" not in str(exc_info.value)


def test_download_rejects_insecure_http_url():
    client = OnleiheClient(host="example.invalid")

    with pytest.raises(ValueError, match="absolute HTTPS URL"):
        client.download_acsm("http://external-download.invalid/book.acsm")


def test_api_request_sends_default_user_agent() -> None:
    received: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        received.append(request.headers["User-Agent"])
        return httpx2.Response(404)

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as http_client:
        OnleiheClient(client=http_client).maintenance_active()

    assert received == [DEFAULT_USER_AGENT]


def test_maintenance_active_uses_rest_status_code():
    status_codes = [200, 404]

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url == "https://api.onleihe.de/maintenance"
        return httpx2.Response(status_codes.pop(0), text="Wartungsseite aktiviert")

    http_client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        client=http_client,
    )

    assert client.maintenance_active() is True
    assert client.maintenance_active() is False


def test_no_such_element_response_is_not_found_error():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            500,
            json={
                "message": "List is empty.",
                "messageId": "no-such-element",
                "status": "Internal Server Error",
                "statusCode": 500,
            },
        )

    http_client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        client=http_client,
    )

    with pytest.raises(OnleiheNotFoundError) as exc_info:
        client._get("/ui/v2/pages/product-details/missing")  # noqa: SLF001

    assert exc_info.value.status_code == 500
    assert exc_info.value.payload["messageId"] == "no-such-element"


def test_category_element_resolution_is_cached_per_client():
    client = OnleiheClient(host="example.invalid", onleihe_id="onleihe-id")
    calls: list[list[str]] = []

    def fake_get_category_elements(element_ids: list[str]) -> dict[str, Any]:
        calls.append(element_ids)
        return {
            "content": [
                {
                    "query": {
                        "query": [
                            {
                                "query": "A",
                                "fields": ["categories.id"],
                                "isWildcard": False,
                                "isExact": False,
                                "operator": "OR",
                            }
                        ]
                    }
                }
            ]
        }

    client.get_category_elements = fake_get_category_elements  # type: ignore[method-assign]

    client.build_category_search_body(["cat-a"])
    client.build_category_search_body(["cat-a"])

    assert calls == [["cat-a"]]


def test_category_element_cache_expires():
    client = OnleiheClient(
        host="example.invalid",
        onleihe_id="onleihe-id",
        category_elements_cache_ttl_secs=0,
    )
    calls: list[list[str]] = []

    def fake_get_category_elements(element_ids: list[str]) -> dict[str, Any]:
        calls.append(element_ids)
        return {
            "content": [
                {
                    "query": {
                        "query": [
                            {
                                "query": "A",
                                "fields": ["categories.id"],
                                "isWildcard": False,
                                "isExact": False,
                                "operator": "OR",
                            }
                        ]
                    }
                }
            ]
        }

    client.get_category_elements = fake_get_category_elements  # type: ignore[method-assign]

    client.build_category_search_body(["cat-a"])
    client.build_category_search_body(["cat-a"])

    assert calls == [["cat-a"], ["cat-a"]]


def test_read_failure_after_lend_is_distinct_from_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    with OnleiheClient(onleihe_id="oid", library_id="lid") as client:
        client.session = SessionState(access_token="access", user_id="uid")
        monkeypatch.setattr(client, "_post", lambda *args, **kwargs: {})

        def expired() -> None:
            raise OnleiheAuthError("expired", status_code=401)

        monkeypatch.setattr(client, "get_my_media_items", expired)
        with pytest.raises(OnleiheAuthError) as caught:
            client.lend("book")
        assert caught.value.after_lend


def test_unfinished_lending_job_is_unconfirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    with OnleiheClient(onleihe_id="oid", library_id="lid") as client:
        client.session = SessionState(access_token="access", user_id="uid")
        job = JobStatus(id=uuid4().hex, state="IN_PROGRESS", completed=False)
        monkeypatch.setattr(client, "_post", lambda *args, **kwargs: {"id": job.id, "state": job.state})
        monkeypatch.setattr(client, "wait_for_job", lambda *args, **kwargs: job)
        monkeypatch.setattr(client, "get_my_media_items", lambda: pytest.fail("premature account check"))
        assert client.lend(uuid4().hex)["lend_unconfirmed"] is True


@pytest.mark.parametrize("value", ["limit\nprivate", "https://example.org", "x" * 65, 123, None])
def test_unsafe_message_id_is_omitted(value: object) -> None:
    assert OnleiheAPIError("failed", payload={"messageId": value}).message_id is None
