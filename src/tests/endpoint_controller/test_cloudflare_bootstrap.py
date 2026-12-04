"""Cloudflare ensure_wildcard is bootstrap-only; allocate path never writes DNS."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.cloudflare import CloudflareDNS


@pytest.mark.asyncio
async def test_ensure_wildcard_patches_when_changed():
    metrics.reset_for_tests()
    client = CloudflareDNS(zone_id="zone", api_token="token")

    mock_resp_get = MagicMock()
    mock_resp_get.raise_for_status = MagicMock()
    mock_resp_get.json.return_value = {
        "success": True,
        "result": [
            {
                "id": "rec1",
                "type": "CNAME",
                "content": "old.example.com",
                "proxied": True,
            }
        ],
    }
    mock_resp_patch = MagicMock()
    mock_resp_patch.raise_for_status = MagicMock()
    mock_resp_patch.json.return_value = {
        "success": True,
        "result": {"id": "rec1", "content": "gw.example.com"},
    }

    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.get = AsyncMock(return_value=mock_resp_get)
    mock_http.patch = AsyncMock(return_value=mock_resp_patch)

    with patch(
        "dstack._internal.server.services.endpoints.cloudflare.httpx2.AsyncClient",
        return_value=mock_http,
    ):
        result = await client.ensure_wildcard("mydomain.com", "gw.example.com")
    assert result["id"] == "rec1"
    assert metrics.dns_write_count() == 1


@pytest.mark.asyncio
async def test_ensure_wildcard_noop_when_unchanged():
    metrics.reset_for_tests()
    client = CloudflareDNS(zone_id="zone", api_token="token")

    mock_resp_get = MagicMock()
    mock_resp_get.raise_for_status = MagicMock()
    mock_resp_get.json.return_value = {
        "success": True,
        "result": [
            {
                "id": "rec1",
                "type": "CNAME",
                "content": "gw.example.com",
                "proxied": True,
            }
        ],
    }
    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.get = AsyncMock(return_value=mock_resp_get)

    with patch(
        "dstack._internal.server.services.endpoints.cloudflare.httpx2.AsyncClient",
        return_value=mock_http,
    ):
        await client.ensure_wildcard("mydomain.com", "gw.example.com")
    assert metrics.dns_write_count() == 0
