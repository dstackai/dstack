import httpx2
import pytest

from dstack._internal.core.backends.vastai.api_client import (
    LIST_INSTANCES_MAX_PAGES,
    VastAIAPIClient,
    VastAIRateLimitError,
)
from dstack._internal.core.errors import ComputeError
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


class TestVastAIAPIClientListInstances:
    def _page(self, instance_ids: list[int], next_token: str | None) -> dict:
        page: dict = {"success": True, "instances": [{"id": i} for i in instance_ids]}
        if next_token is not None:
            page["next_token"] = next_token
        return page

    def test_follows_next_token(self, http_mock: HTTPMock):
        http_mock.get(
            INSTANCES_URL,
            [
                {"json": self._page([1, 2], "token-1")},
                {"json": self._page([3], None)},
            ],
        )

        instances = VastAIAPIClient("key").list_instances()

        assert [instance["id"] for instance in instances] == [1, 2, 3]
        order_by = ['[{"col": "id", "dir": "asc"}]']
        assert [r.qs for r in http_mock.request_history] == [
            {"order_by": order_by, "limit": ["25"]},
            {"order_by": order_by, "limit": ["25"], "after_token": ["token-1"]},
        ]

    def test_raises_on_body_without_instances(self, http_mock: HTTPMock):
        http_mock.get(
            INSTANCES_URL,
            json={"success": False, "error": "deprecated_endpoint"},
        )

        with pytest.raises(ComputeError):
            VastAIAPIClient("key").list_instances()

    def test_raises_on_rate_limit(self, http_mock: HTTPMock):
        http_mock.get(INSTANCES_URL, status_code=429)

        with pytest.raises(VastAIRateLimitError):
            VastAIAPIClient("key").list_instances()

    def test_raises_on_server_error(self, http_mock: HTTPMock):
        http_mock.get(INSTANCES_URL, status_code=503)

        with pytest.raises(httpx2.HTTPError):
            VastAIAPIClient("key").list_instances()

    def test_raises_instead_of_returning_a_partial_listing(self, http_mock: HTTPMock):
        http_mock.get(INSTANCES_URL, json=self._page([1], "token-1"))

        with pytest.raises(ComputeError):
            VastAIAPIClient("key").list_instances()

        assert len(http_mock.request_history) == LIST_INSTANCES_MAX_PAGES
