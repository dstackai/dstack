"""Cloudflare DNS client idempotency (mocked httpx)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.server.services.direct_endpoints.dns_controller import CloudflareDnsClient


@pytest.mark.asyncio
async def test_upsert_reuses_existing_record_id():
    client = CloudflareDnsClient(zone_id="zone", api_token="tok")

    put_resp = MagicMock()
    put_resp.status_code = 200
    put_resp.json.return_value = {"success": True, "result": {"id": "rec-existing"}}

    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.__aexit__.return_value = None
    mock_http.put = AsyncMock(return_value=put_resp)

    with patch("httpx2.AsyncClient", return_value=mock_http):
        rid = await client.upsert_a_record(
            hostname="ep-x.winsli.com",
            ipv4="1.2.3.4",
            existing_record_id="rec-existing",
        )
    assert rid == "rec-existing"
    mock_http.put.assert_awaited()
    mock_http.post = getattr(mock_http, "post", AsyncMock())
    assert not mock_http.post.await_count if hasattr(mock_http.post, "await_count") else True


@pytest.mark.asyncio
async def test_delete_404_ok():
    client = CloudflareDnsClient(zone_id="zone", api_token="tok")
    resp = MagicMock()
    resp.status_code = 404
    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.__aexit__.return_value = None
    mock_http.delete = AsyncMock(return_value=resp)
    with patch("httpx2.AsyncClient", return_value=mock_http):
        await client.delete_record("missing")
