from typing import Optional

import httpx2
import pytest

from dstack._internal.core.backends.digitalocean_base.api_client import (
    LIST_DROPLETS_MAX_PAGES,
    DigitalOceanAPIClient,
    MissingTagPermissionError,
)
from dstack._internal.core.errors import ComputeError
from tests.http_mock import HTTPMock

API_URL = "https://api.digitalocean.com"
DROPLETS_URL = f"{API_URL}/v2/droplets"


def _client() -> DigitalOceanAPIClient:
    return DigitalOceanAPIClient("key", API_URL)


def _page(droplet_ids: list[int], has_next: bool, total: Optional[int] = None) -> dict:
    pages = {"next": f"{DROPLETS_URL}?page=2"} if has_next else {}
    page = {"droplets": [{"id": i} for i in droplet_ids], "links": {"pages": pages}}
    if total is not None:
        page["meta"] = {"total": total}
    return page


class TestDigitalOceanAPIClientListDroplets:
    def test_lists_all_pages_of_regular_and_gpu_droplets(self, http_mock: HTTPMock):
        http_mock.get(
            DROPLETS_URL,
            [
                {"json": _page([1, 2], has_next=True, total=3)},
                {"json": _page([3], has_next=False, total=3)},
                {"json": _page([4], has_next=False, total=1)},
            ],
        )

        droplets = _client().list_droplets()

        assert [droplet["id"] for droplet in droplets] == [1, 2, 3, 4]
        assert [r.qs for r in http_mock.request_history] == [
            {"per_page": ["200"], "page": ["1"]},
            {"per_page": ["200"], "page": ["2"]},
            {"per_page": ["200"], "type": ["gpus"], "page": ["1"]},
        ]

    def test_deduplicates_droplets_listed_by_both_types(self, http_mock: HTTPMock):
        http_mock.get(DROPLETS_URL, json=_page([1], has_next=False, total=1))

        assert [droplet["id"] for droplet in _client().list_droplets()] == [1]

    def test_raises_if_droplets_change_while_listing(self, http_mock: HTTPMock):
        http_mock.get(
            DROPLETS_URL,
            [
                {"json": _page([1, 2], has_next=True, total=4)},
                {"json": _page([4], has_next=False, total=3)},
            ],
        )

        with pytest.raises(ComputeError):
            _client().list_droplets()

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


class TestDigitalOceanAPIClientCreateDroplet:
    def test_raises_missing_tag_permission(self, http_mock: HTTPMock):
        http_mock.post(
            DROPLETS_URL,
            status_code=403,
            json={
                "id": "Forbidden",
                "message": "You are missing the required permission tag:create.",
            },
        )

        with pytest.raises(MissingTagPermissionError):
            _client().create_droplet({"tags": ["dstack_provider_ref:abcdef123456"]})

    def test_raises_other_forbidden_as_http_error(self, http_mock: HTTPMock):
        http_mock.post(
            DROPLETS_URL,
            status_code=403,
            json={
                "id": "Forbidden",
                "message": "You are missing the required permission droplet:create.",
            },
        )

        with pytest.raises(httpx2.HTTPStatusError):
            _client().create_droplet({"tags": []})
