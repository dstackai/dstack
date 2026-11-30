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
