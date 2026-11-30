import httpx2
import pytest

from dstack._internal.core.backends.vastai.api_client import VastAIAPIClient
from tests.http_mock import HTTPMock

INSTANCES_URL = "https://console.vast.ai/api/v1/instances/"


class TestVastAIAPIClientAuthTest:
    def test_accepts_valid_key(self, http_mock: HTTPMock):
        http_mock.get(INSTANCES_URL, json={"instances": []})
        assert VastAIAPIClient("key").auth_test()

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_rejects_invalid_key(self, http_mock: HTTPMock, status_code: int):
        http_mock.get(INSTANCES_URL, status_code=status_code)
        assert not VastAIAPIClient("key").auth_test()

    @pytest.mark.parametrize(
        "response",
        [{"status_code": 503}, {"exc": httpx2.ConnectError("refused")}],
        ids=["server-error", "network-error"],
    )
    def test_raises_on_other_errors(self, http_mock: HTTPMock, response: dict):
        http_mock.get(INSTANCES_URL, **response)
        with pytest.raises(httpx2.HTTPError):
            VastAIAPIClient("key").auth_test()
