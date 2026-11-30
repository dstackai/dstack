from pathlib import Path
from unittest.mock import AsyncMock

import pytest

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
