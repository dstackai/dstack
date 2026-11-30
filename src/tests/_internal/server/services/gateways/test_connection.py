from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dstack._internal.core.errors import GatewayError
from dstack._internal.server import settings
from dstack._internal.server.services.gateways.connection import GatewayConnection


class TestGatewayConnection:
    @pytest.mark.asyncio
    async def test_close_closes_client_and_tunnel(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr(settings, "SERVER_DIR_PATH", tmp_path)
        conn = GatewayConnection(ip_address="10.0.0.1", id_rsa="key", server_port=3000)
        (tmp_path / "gateway-connections" / "10.0.0.1").mkdir(parents=True)
        tunnel_aclose = AsyncMock()
        monkeypatch.setattr(conn.tunnel, "aclose", tunnel_aclose)

        await conn.close()

        assert conn._client._client.is_closed
        tunnel_aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_client_raises_gateway_error_after_close(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr(settings, "SERVER_DIR_PATH", tmp_path)
        conn = GatewayConnection(ip_address="10.0.0.1", id_rsa="key", server_port=3000)
        monkeypatch.setattr(conn.tunnel, "aclose", AsyncMock())

        await conn.close()

        with pytest.raises(GatewayError):
            async with conn.client():
                pass

    @pytest.mark.asyncio
    async def test_does_not_reopen_tunnel_after_close(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr(settings, "SERVER_DIR_PATH", tmp_path)
        conn = GatewayConnection(ip_address="10.0.0.1", id_rsa="key", server_port=3000)
        monkeypatch.setattr(conn.tunnel, "aclose", AsyncMock())
        monkeypatch.setattr(conn.tunnel, "acheck", AsyncMock(return_value=False))
        tunnel_aopen = AsyncMock()
        monkeypatch.setattr(conn.tunnel, "aopen", tunnel_aopen)

        await conn.close()

        assert not await conn.check_or_restart()
        with pytest.raises(GatewayError):
            await conn.open()
        tunnel_aopen.assert_not_awaited()
