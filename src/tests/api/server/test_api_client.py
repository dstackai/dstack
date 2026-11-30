import httpx2
import pytest

from dstack._internal.core.errors import ClientError, ResourceNotExistsError, URLNotFoundError
from dstack.api import server as server_module
from dstack.api.server import APIClient
from tests.http_mock import HTTPMock


class TestAPIClient:
    @pytest.fixture(autouse=True)
    def no_retry_sleep(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(server_module.time, "sleep", lambda _: None)

    def test_sends_requests_with_token(self, http_mock: HTTPMock):
        http_mock.post("https://server.test/api/users/get_my_user", json={})
        client = APIClient("https://server.test/", token="token")

        client._request("/api/users/get_my_user", body="{}")

        request = http_mock.last_request
        assert request.headers["Authorization"] == "Bearer token"
        assert request.headers["Content-Type"] == "application/json"
        assert request.content == b"{}"
        assert request.timeout == {"connect": 15, "read": 60, "write": 60, "pool": 60}

    def test_sends_requests_over_unix_socket(self, http_mock: HTTPMock):
        http_mock.post("http://localhost/prefix/api/users/get_my_user", json={})
        client = APIClient("http+unix://%2Frun%2Fdstack%2Fserver.sock/prefix", token="token")

        client._request("/api/users/get_my_user")

        assert client.base_url == "http+unix://%2Frun%2Fdstack%2Fserver.sock/prefix"
        transport = client._client._transport
        assert isinstance(transport, httpx2.HTTPTransport)
        assert transport._pool._uds == "/run/dstack/server.sock"
        assert http_mock.call_count == 1

    def test_follows_redirects(self, http_mock: HTTPMock):
        http_mock.post(
            "http://server.test/api/users/get_my_user",
            status_code=308,
            headers={"Location": "https://server.test/api/users/get_my_user"},
        )
        http_mock.post("https://server.test/api/users/get_my_user", json={"ok": True})
        client = APIClient("http://server.test", token="token")

        resp = client._request("/api/users/get_my_user")

        assert resp.json() == {"ok": True}
        assert http_mock.last_request.headers["Authorization"] == "Bearer token"

    def test_retries_connection_errors(self, http_mock: HTTPMock):
        http_mock.post(
            "https://server.test/api/users/get_my_user",
            [{"exc": httpx2.ConnectError("refused")}, {"json": {}}],
        )
        client = APIClient("https://server.test")

        client._request("/api/users/get_my_user")

        assert http_mock.call_count == 2

    @pytest.mark.parametrize(
        "exc", [httpx2.ConnectError("refused"), httpx2.ConnectTimeout("slow")]
    )
    def test_raises_client_error_when_cannot_connect(self, http_mock: HTTPMock, exc: Exception):
        http_mock.post("https://server.test/api/users/get_my_user", exc=exc)
        client = APIClient("https://server.test")

        with pytest.raises(ClientError, match="Failed to connect to dstack server"):
            client._request("/api/users/get_my_user")

        assert http_mock.call_count == server_module._MAX_RETRIES

    @pytest.mark.parametrize(
        "exc", [httpx2.ReadTimeout("slow"), httpx2.RemoteProtocolError("broken")]
    )
    def test_wraps_other_request_errors_without_retrying(
        self, http_mock: HTTPMock, exc: Exception
    ):
        http_mock.post("https://server.test/api/users/get_my_user", exc=exc)
        client = APIClient("https://server.test")

        with pytest.raises(ClientError, match="Failed to request") as exc_info:
            client._request("/api/users/get_my_user")

        assert exc_info.value.__cause__ is exc
        assert http_mock.call_count == 1

    def test_raises_client_error_for_url_without_scheme(self):
        # Without http_mock: httpx2's transport rejects the URL before any network access.
        client = APIClient("localhost:3000")

        with pytest.raises(ClientError, match="UnsupportedProtocol"):
            client._request("/api/users/get_my_user")

    @pytest.mark.parametrize(
        "response",
        [
            {"text": "<html>400 Bad Request</html>"},
            {"json": {"detail": "Bad request"}},
            {"json": {"detail": [{"code": "unknown_code", "msg": "x"}]}},
        ],
    )
    def test_raises_client_error_for_unexpected_400_bodies(
        self, http_mock: HTTPMock, response: dict
    ):
        http_mock.post("https://server.test/api/users/get_my_user", status_code=400, **response)
        client = APIClient("https://server.test")

        with pytest.raises(ClientError, match="status code 400"):
            client._request("/api/users/get_my_user")

    def test_raises_server_client_error_for_400_with_error_code(self, http_mock: HTTPMock):
        http_mock.post(
            "https://server.test/api/users/get_my_user",
            status_code=400,
            json={"detail": [{"code": "resource_not_exists", "msg": "Run not found"}]},
        )
        client = APIClient("https://server.test")

        with pytest.raises(ResourceNotExistsError, match="Run not found"):
            client._request("/api/users/get_my_user")

    def test_raises_client_error_for_non_json_422(self, http_mock: HTTPMock):
        http_mock.post("https://server.test/api/users/get_my_user", status_code=422, text="bad")
        client = APIClient("https://server.test")

        with pytest.raises(ClientError, match="Server validation error: \nbad"):
            client._request("/api/users/get_my_user")

    def test_maps_error_statuses(self, http_mock: HTTPMock):
        http_mock.post("https://server.test/api/missing", status_code=404)
        client = APIClient("https://server.test")

        with pytest.raises(URLNotFoundError):
            client._request("/api/missing")


class TestParseBaseURL:
    @pytest.mark.parametrize(
        ("base_url", "expected"),
        [
            ("https://server.test", ("https://server.test", None)),
            ("http+unix://%2Frun%2Fserver.sock", ("http://localhost", "/run/server.sock")),
            (
                "http+unix://%2Frun%2Fserver.sock/prefix",
                ("http://localhost/prefix", "/run/server.sock"),
            ),
        ],
    )
    def test_parses(self, base_url: str, expected: tuple):
        assert server_module._parse_base_url(base_url) == expected


class TestAPIClientClose:
    def test_closes_connections(self):
        client = APIClient("https://server.test")
        client.close()
        assert client._client.is_closed

    def test_closes_on_exiting_context(self):
        with APIClient("https://server.test") as client:
            pass
        assert client._client.is_closed
