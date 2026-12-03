import httpx2
import pytest

from dstack._internal.core.backends.digitalocean_base.api_client import (
    LIST_DROPLETS_MAX_PAGES,
    DigitalOceanAPIClient,
)
from dstack._internal.core.errors import ComputeError
from tests.http_mock import HTTPMock

API_URL = "https://api.digitalocean.com"
DROPLETS_URL = f"{API_URL}/v2/droplets"


def _client() -> DigitalOceanAPIClient:
    return DigitalOceanAPIClient("key", API_URL)


def _page(droplet_ids: list[int], has_next: bool) -> dict:
    pages = {"next": f"{DROPLETS_URL}?page=2"} if has_next else {}
    return {"droplets": [{"id": i} for i in droplet_ids], "links": {"pages": pages}}


class TestDigitalOceanAPIClientListDroplets:
    def test_lists_all_pages_of_regular_and_gpu_droplets(self, http_mock: HTTPMock):
        http_mock.get(
            DROPLETS_URL,
            [
                {"json": _page([1, 2], has_next=True)},
                {"json": _page([3], has_next=False)},
                {"json": _page([4], has_next=False)},
            ],
        )

        droplets = _client().list_droplets()

        assert [droplet["id"] for droplet in droplets] == [1, 2, 3, 4]
        assert [r.qs for r in http_mock.request_history] == [
            {"per_page": ["200"], "page": ["1"]},
            {"per_page": ["200"], "page": ["2"]},
            {"per_page": ["200"], "type": ["gpus"], "page": ["1"]},
        ]

    def test_raises_on_body_without_droplets(self, http_mock: HTTPMock):
        http_mock.get(DROPLETS_URL, json={"id": "unauthorized"})

        with pytest.raises(ComputeError):
            _client().list_droplets()

    def test_raises_on_error_status(self, http_mock: HTTPMock):
        http_mock.get(DROPLETS_URL, status_code=429)

        with pytest.raises(httpx2.HTTPError):
            _client().list_droplets()

    def test_raises_instead_of_returning_a_partial_listing(self, http_mock: HTTPMock):
        http_mock.get(DROPLETS_URL, json=_page([1], has_next=True))

        with pytest.raises(ComputeError):
            _client().list_droplets()

        assert len(http_mock.request_history) == LIST_DROPLETS_MAX_PAGES


class TestDigitalOceanAPIClientDeleteDroplet:
    def test_returns_true_if_deletion_requested(self, http_mock: HTTPMock):
        http_mock.delete(f"{DROPLETS_URL}/42", status_code=204)

        assert _client().delete_droplet("42")

    def test_returns_false_if_droplet_not_found(self, http_mock: HTTPMock):
        http_mock.delete(f"{DROPLETS_URL}/42", status_code=404)

        assert not _client().delete_droplet("42")


class TestDigitalOceanAPIClientDeleteTag:
    def test_deletes_tag(self, http_mock: HTTPMock):
        http_mock.delete(f"{API_URL}/v2/tags/dstack_provider_ref:abcdef123456", status_code=204)

        _client().delete_tag("dstack_provider_ref:abcdef123456")

        assert http_mock.request_history[0].method == "DELETE"

    def test_ignores_missing_tag(self, http_mock: HTTPMock):
        http_mock.delete(f"{API_URL}/v2/tags/dstack_provider_ref:abcdef123456", status_code=404)

        _client().delete_tag("dstack_provider_ref:abcdef123456")
