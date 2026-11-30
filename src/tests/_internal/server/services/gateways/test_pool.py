from unittest.mock import AsyncMock

import pytest

from dstack._internal.server.services.gateways import pool as pool_module
from dstack._internal.server.services.gateways.pool import GatewayConnectionsPool


class TestGatewayConnectionsPoolGetOrAdd:
    @pytest.mark.asyncio
    async def test_closes_and_forgets_connection_that_failed_to_open(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        connection = AsyncMock()
        connection.open.side_effect = RuntimeError("ssh failed")
        monkeypatch.setattr(pool_module, "GatewayConnection", lambda *args: connection)
        pool = GatewayConnectionsPool()

        with pytest.raises(RuntimeError, match="ssh failed"):
            await pool.get_or_add("gateway.test", "key")

        connection.close.assert_awaited_once()
        assert await pool.all() == []

    @pytest.mark.asyncio
    async def test_raises_open_error_if_close_fails(self, monkeypatch: pytest.MonkeyPatch):
        connection = AsyncMock()
        connection.open.side_effect = RuntimeError("ssh failed")
        connection.close.side_effect = OSError("close failed")
        monkeypatch.setattr(pool_module, "GatewayConnection", lambda *args: connection)
        pool = GatewayConnectionsPool()

        with pytest.raises(RuntimeError, match="ssh failed"):
            await pool.get_or_add("gateway.test", "key")

    @pytest.mark.asyncio
    async def test_failed_open_keeps_connection_that_replaced_it(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        pool = GatewayConnectionsPool()
        failed = AsyncMock()
        replacement = AsyncMock()
        connections = iter([failed, replacement])
        monkeypatch.setattr(pool_module, "GatewayConnection", lambda *args: next(connections))

        async def remove_and_replace(**kwargs):
            await pool.remove("gateway.test")
            await pool.get_or_add("gateway.test", "key")
            raise RuntimeError("ssh failed")

        failed.open.side_effect = remove_and_replace

        with pytest.raises(RuntimeError, match="ssh failed"):
            await pool.get_or_add("gateway.test", "key")

        failed.close.assert_awaited_once()  # by remove(), not again after the failed open
        replacement.close.assert_not_awaited()
        assert await pool.all() == [replacement]
