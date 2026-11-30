import httpx2
import pytest

from tests.http_mock import HTTPMock


class TestHTTPMock:
    def test_matches_method_path_and_query_subset(self, http_mock: HTTPMock):
        http_mock.get("https://api.test/items?kind=a", json={"kind": "a"})
        http_mock.post("https://api.test/items", status_code=201)
        with httpx2.Client() as client:
            resp = client.get("https://api.test/items", params={"kind": "a", "page": "2"})
            assert resp.json() == {"kind": "a"}
            assert client.post("https://api.test/items", json={"x": 1}).status_code == 201
        assert http_mock.call_count == 2
        assert http_mock.last_request.json() == {"x": 1}
        assert http_mock.request_history[0].qs == {"kind": ["a"], "page": ["2"]}

    def test_fails_unmatched_request(self, http_mock: HTTPMock):
        http_mock.get("https://api.test/items?kind=a")
        with httpx2.Client() as client, pytest.raises(AssertionError, match="No mocked response"):
            client.get("https://api.test/items", params={"kind": "b"})

    def test_later_registration_takes_precedence(self, http_mock: HTTPMock):
        http_mock.get("https://api.test/items", text="old")
        http_mock.get("https://api.test/items", text="new")
        with httpx2.Client() as client:
            assert client.get("https://api.test/items").text == "new"

    def test_responds_from_list_and_repeats_last(self, http_mock: HTTPMock):
        http_mock.get("https://api.test/items", [{"status_code": 503}, {"json": [1]}])
        with httpx2.Client() as client:
            statuses = [client.get("https://api.test/items").status_code for _ in range(3)]
        assert statuses == [503, 200, 200]

    @pytest.mark.parametrize("exc", [httpx2.ConnectError, httpx2.ReadTimeout("slow")])
    def test_raises_exc(self, http_mock: HTTPMock, exc):
        http_mock.get("https://api.test/items", exc=exc)
        with httpx2.Client() as client, pytest.raises(httpx2.TransportError):
            client.get("https://api.test/items")

    def test_mocks_unix_socket_transport(self, http_mock: HTTPMock):
        http_mock.get("http://localhost/api/healthcheck", json={"ok": True})
        transport = httpx2.HTTPTransport(uds="/nonexistent.sock")
        with httpx2.Client(transport=transport, base_url="http://localhost") as client:
            assert client.get("/api/healthcheck").json() == {"ok": True}

    @pytest.mark.asyncio
    async def test_mocks_async_clients(self, http_mock: HTTPMock):
        http_mock.get("https://api.test/items", json=[1])
        async with httpx2.AsyncClient() as client:
            assert (await client.get("https://api.test/items")).json() == [1]
        assert http_mock.last_request.timeout["read"] == 5.0
