import asyncio
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import AsyncIterator
from unittest.mock import AsyncMock, create_autospec

import pytest
import pytest_asyncio

from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.core.services.ssh.tunnel import SSHTunnel
from dstack._internal.proxy.gateway.repo.repo import GatewayProxyRepo
from dstack._internal.proxy.lib.errors import UnexpectedProxyError
from dstack._internal.proxy.lib.services import service_connection
from dstack._internal.proxy.lib.services.service_connection import (
    ServiceConnectionPool,
    get_service_replica_client,
)
from dstack._internal.proxy.lib.testing.common import make_project, make_service


@pytest.fixture
def project():
    return make_project("test-project")


@pytest.fixture
def service():
    return make_service("test-project", "test-service", domain="service.gateway.test")


@pytest.fixture
def tunnel_factory(mocker):
    factory = mocker.patch.object(service_connection, "SSHTunnel", autospec=True)
    factory.return_value = _make_tunnel()
    return factory


@pytest.fixture
def monitor_clock(monkeypatch):
    clock = _MonitorClock()
    monkeypatch.setattr(service_connection.asyncio, "sleep", clock.sleep)
    return clock


@pytest_asyncio.fixture
async def pool() -> AsyncIterator[ServiceConnectionPool]:
    pool = ServiceConnectionPool()
    try:
        yield pool
    finally:
        await pool.remove_all()


@pytest.mark.asyncio
class TestServiceConnection:
    async def test_gateway_recovers_the_same_tunnel_and_socket_without_polling(
        self, project, service, pool, tunnel_factory, monitor_clock
    ):
        tunnel = tunnel_factory.return_value
        connection = await pool.get_or_add(project, service, service.replicas[0])
        socket_path = connection.app_socket_path
        await connection.open()
        await _yield_to_event_loop()
        tunnel.aopen.assert_awaited_once()
        tunnel.wait_closed.assert_awaited_once()

        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()

        # Recovery runs without an HTTP request and keeps Nginx's configured socket.
        tunnel_factory.assert_called_once()
        assert tunnel.aopen.await_count == 2
        tunnel.aclose.assert_awaited_once()
        tunnel.acheck.assert_not_awaited()
        assert monitor_clock.pending.empty()
        assert tunnel_factory.call_args.kwargs["background"] is False
        assert connection.app_socket_path == socket_path
        assert tunnel_factory.call_args.kwargs["forwarded_sockets"][0].local.path == socket_path

    async def test_failed_reconnects_back_off_and_then_recover(
        self, project, service, pool, tunnel_factory, monitor_clock
    ):
        tunnel = tunnel_factory.return_value
        await pool.get_or_add(project, service, service.replicas[0])
        tunnel.aopen.side_effect = [SSHError("offline"), SSHError("offline"), None]
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()

        assert 0.5 <= await monitor_clock.tick() <= 1
        assert 1 <= await monitor_clock.tick() <= 2

        assert tunnel.aopen.await_count == 4

    async def test_repeated_early_exits_back_off_to_a_bounded_delay(
        self, project, service, pool, tunnel_factory, monitor_clock
    ):
        tunnel = tunnel_factory.return_value
        await pool.get_or_add(project, service, service.replicas[0])
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()
        for maximum in (1, 2, 4, 8, 16, 30, 30):
            tunnel.exits.put_nowait(255)
            await _yield_to_event_loop()
            assert maximum / 2 <= await monitor_clock.tick() <= maximum

    async def test_stable_tunnel_resets_retry_delay(
        self, project, service, pool, tunnel_factory, monitor_clock, mocker
    ):
        clock = mocker.patch.object(asyncio.get_running_loop(), "time", return_value=0)
        tunnel = tunnel_factory.return_value
        await pool.get_or_add(project, service, service.replicas[0])
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()
        clock.return_value = service_connection.MAX_TUNNEL_RECONNECT_DELAY
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()

        assert tunnel.aopen.await_count == 3
        assert monitor_clock.pending.empty()

    async def test_in_server_connection_does_not_monitor(
        self, project, service, pool, tunnel_factory
    ):
        service = service.model_copy(update={"domain": None})
        connection = await pool.get_or_add(project, service, service.replicas[0])
        await _yield_to_event_loop()

        assert not (await connection.client()).is_closed
        tunnel_factory.return_value.aopen.assert_awaited_once()
        tunnel_factory.return_value.wait_closed.assert_not_awaited()
        assert tunnel_factory.call_args.kwargs["background"] is True

    async def test_in_server_jump_tunnel_reopens_only_on_a_new_request(
        self, project, service, pool, tunnel_factory, monitor_clock
    ):
        service = service.model_copy(update={"domain": None})
        replica = service.replicas[0].model_copy(
            update={
                "ssh_head_proxy": SSHConnectionParams(hostname="jump", username="ubuntu", port=22),
                "ssh_head_proxy_private_key": "key",
            }
        )
        connection = await pool.get_or_add(project, service, replica)
        tunnel = tunnel_factory.return_value
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()

        tunnel.aopen.assert_awaited_once()
        tunnel.aclose.assert_awaited_once()
        assert not connection._is_open.is_set()
        assert monitor_clock.pending.empty()
        assert tunnel_factory.call_args.kwargs["background"] is False

        assert await pool.get_or_add(project, service, replica) is connection
        assert tunnel.aopen.await_count == 2
        assert connection._is_open.is_set()

    async def test_removal_cancels_reconnect_before_final_tunnel_cleanup(
        self, project, service, pool, tunnel_factory
    ):
        tunnel = tunnel_factory.return_value
        connection = await pool.get_or_add(project, service, service.replicas[0])
        client = await connection.client()
        release_reconnect = asyncio.Event()
        lifecycle = []

        async def reconnect():
            lifecycle.append("reconnecting")
            try:
                await release_reconnect.wait()
            except asyncio.CancelledError:
                lifecycle.append("cancelled")
                raise

        async def close_tunnel():
            lifecycle.append("closed")

        tunnel.aopen.side_effect = reconnect
        tunnel.aclose.side_effect = close_tunnel
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()
        assert lifecycle == ["closed", "reconnecting"]

        await pool.remove(service.replicas[0].id)

        release_reconnect.set()
        await _yield_to_event_loop()
        assert await pool.get(service.replicas[0].id) is None
        assert lifecycle == ["closed", "reconnecting", "cancelled", "closed"]
        assert client.is_closed
        with pytest.raises(UnexpectedProxyError, match="closed"):
            await connection.open()
        assert tunnel.aopen.await_count == 2

    async def test_uses_replica_key_for_destination_and_instance(
        self, service, pool, tunnel_factory
    ):
        proxy = SSHConnectionParams(hostname="instance", username="ubuntu", port=22)
        replica = service.replicas[0].model_copy(
            update={"ssh_private_key": "replica-key", "ssh_proxy": proxy}
        )

        await pool.get_or_add(None, service, replica)

        kwargs = tunnel_factory.call_args.kwargs
        assert kwargs["identity"].content == "replica-key"
        # `None` makes the tunnel use `identity` for the instance as well
        assert kwargs["ssh_proxies"] == [(proxy, None)]

    async def test_falls_back_to_project_key(self, project, service, pool, tunnel_factory):
        await pool.get_or_add(project, service, service.replicas[0])

        assert tunnel_factory.call_args.kwargs["identity"].content == project.ssh_private_key

    async def test_fails_without_replica_and_project_keys(self, service, pool, tunnel_factory):
        with pytest.raises(UnexpectedProxyError, match="has no SSH key"):
            await pool.get_or_add(None, service, service.replicas[0])

        tunnel_factory.assert_not_called()
        assert await pool.get(service.replicas[0].id) is None


@pytest.mark.asyncio
class TestServiceConnectionPool:
    @pytest.mark.parametrize("gateway", [False, True])
    async def test_proxy_jump_key_update_preserves_client_socket_and_reconnects_with_new_key(
        self, project, service, pool, tunnel_factory, gateway
    ):
        service = service.model_copy(update={"domain": service.domain if gateway else None})
        replica = service.replicas[0].model_copy(
            update={
                "ssh_head_proxy": SSHConnectionParams(hostname="jump", username="ubuntu", port=22),
                "ssh_head_proxy_private_key": "old key",
            }
        )
        connection = await pool.get_or_add(project, service, replica)
        client = await connection.client()
        socket = connection.app_socket_path
        changed = replica.model_copy(update={"ssh_head_proxy_private_key": "new key"})
        assert await pool.get_or_add(project, service, changed) is connection
        assert await connection.client() is client
        assert not client.is_closed
        assert connection.app_socket_path == socket
        tunnel = tunnel_factory.return_value
        tunnel.update_proxy_identity.assert_called_once_with(0, "new key")
        tunnel.aclose.assert_not_awaited()
        tunnel.aopen.assert_awaited_once()
        assert await pool.get_or_add(project, service, changed) is connection
        tunnel.update_proxy_identity.assert_called_once()
        tunnel.exits.put_nowait(255)
        await _yield_to_event_loop()
        if not gateway:
            tunnel.aopen.assert_awaited_once()
            assert await pool.get_or_add(project, service, changed) is connection
        assert tunnel.aopen.await_count == 2
        assert await pool.get(replica.id) is connection

    async def test_failed_key_file_update_keeps_working_connection_and_can_retry(
        self, project, service, pool, tunnel_factory
    ):
        replica = service.replicas[0].model_copy(
            update={
                "ssh_head_proxy": SSHConnectionParams(hostname="jump", username="ubuntu", port=22),
                "ssh_head_proxy_private_key": "old key",
            }
        )
        connection = await pool.get_or_add(project, service, replica)
        client = await connection.client()
        changed = replica.model_copy(update={"ssh_head_proxy_private_key": "new key"})
        tunnel = tunnel_factory.return_value
        tunnel.update_proxy_identity.side_effect = OSError("write failed")
        with pytest.raises(OSError, match="write failed"):
            await pool.get_or_add(project, service, changed)
        assert connection.replica == replica
        assert not client.is_closed
        tunnel.aclose.assert_not_awaited()
        tunnel.update_proxy_identity.side_effect = None
        assert await pool.get_or_add(project, service, changed) is connection

    async def test_cancelled_removal_finishes_monitor_and_resource_cleanup(
        self, project, service, pool, tunnel_factory
    ):
        tunnel = tunnel_factory.return_value
        waiting = asyncio.Event()
        monitor_cancelled = asyncio.Event()
        release_monitor = asyncio.Event()

        async def wait_closed():
            waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                monitor_cancelled.set()
                await release_monitor.wait()
                raise

        tunnel.wait_closed.side_effect = wait_closed
        replica = service.replicas[0]
        connection = await pool.get_or_add(project, service, replica)
        client = await connection.client()
        await waiting.wait()
        removing = asyncio.create_task(pool.remove(replica.id))
        try:
            await monitor_cancelled.wait()
            for _ in range(2):
                removing.cancel()
                await _yield_to_event_loop()
                assert not removing.done()
        finally:
            release_monitor.set()
            with pytest.raises(asyncio.CancelledError):
                await removing

        assert await pool.get(replica.id) is None
        assert client.is_closed
        assert connection._monitor_task is None
        tunnel.aclose.assert_awaited_once()

    @pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
    async def test_initial_open_failure_closes_tunnel_and_removes_connection(
        self, project, service, pool, tunnel_factory, error
    ):
        tunnel = tunnel_factory.return_value
        tunnel.aopen.side_effect = error("cannot reach replica")

        with pytest.raises(error):
            await pool.get_or_add(project, service, service.replicas[0])

        assert await pool.get(service.replicas[0].id) is None
        tunnel.aclose.assert_awaited_once()
        tunnel.wait_closed.assert_not_awaited()

    async def test_removed_initial_open_succeeding_cannot_resurrect_or_remove_replacement(
        self, project, service, pool, tunnel_factory
    ):
        old_tunnel = tunnel_factory.return_value
        new_tunnel = _make_tunnel()
        tunnel_factory.side_effect = [old_tunnel, new_tunnel]
        replica = service.replicas[0]
        opening = asyncio.Event()
        release_open = asyncio.Event()

        async def open_tunnel():
            opening.set()
            await release_open.wait()

        old_tunnel.aopen.side_effect = open_tunnel
        adding = asyncio.create_task(pool.get_or_add(project, service, replica))
        removing = None
        try:
            await opening.wait()
            removing = asyncio.create_task(pool.remove(replica.id))
            await _yield_to_event_loop()
            replacement = await pool.get_or_add(project, service, replica)

            release_open.set()
            with pytest.raises(UnexpectedProxyError, match="removed while opening"):
                await adding
            await removing

            assert await pool.get(replica.id) is replacement
            assert not (await replacement.client()).is_closed
            old_tunnel.wait_closed.assert_not_awaited()
            old_tunnel.aclose.assert_awaited()
            new_tunnel.wait_closed.assert_awaited_once()
            new_tunnel.aclose.assert_not_awaited()
        finally:
            release_open.set()
            adding.cancel()
            await asyncio.gather(adding, return_exceptions=True)
            if removing is not None:
                await removing

    async def test_reconnect_limit_is_shared_and_removal_cancels_queued_reconnects(
        self, project, service, pool, tunnel_factory
    ):
        count = service_connection.MAX_CONCURRENT_TUNNEL_RECONNECTS + 3
        tunnels = [_make_tunnel() for _ in range(count)]
        tunnel_factory.side_effect = tunnels
        active = 0
        peak = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def reconnect():
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == service_connection.MAX_CONCURRENT_TUNNEL_RECONNECTS:
                started.set()
            try:
                await release.wait()
            finally:
                active -= 1

        for index, tunnel in enumerate(tunnels):
            replica = service.replicas[0].model_copy(update={"id": f"replica-{index}"})
            await pool.get_or_add(project, service, replica)
            tunnel.aopen.side_effect = reconnect
            tunnel.exits.put_nowait(255)
        await asyncio.wait_for(started.wait(), timeout=1)
        await _yield_to_event_loop()

        # All tunnels have exited, but only a bounded number are starting SSH processes.
        assert peak == service_connection.MAX_CONCURRENT_TUNNEL_RECONNECTS
        await pool.remove_all()
        release.set()
        await _yield_to_event_loop()
        assert active == 0
        assert not pool.connections
        assert sum(t.aopen.await_count - 1 for t in tunnels) == peak

    async def test_drained_removal_closes_connection_once_socket_is_idle(
        self, project, service, pool, tunnel_factory, monitor_clock, monkeypatch
    ):
        tunnel = tunnel_factory.return_value
        closed = asyncio.Event()
        tunnel.aclose.side_effect = closed.set
        count = AsyncMock(side_effect=[2, 0])
        monkeypatch.setattr(service_connection, "_count_socket_connections", count)
        replica = service.replicas[0]
        connection = await pool.get_or_add(project, service, replica)

        await pool.remove(replica.id, drain=True)

        # Gone from the pool right away, but the tunnel stays open while it is in use
        assert await pool.get(replica.id) is None
        assert await monitor_clock.tick() == service_connection.REPLICA_DRAIN_GRACE_PERIOD
        tunnel.aclose.assert_not_awaited()
        assert await monitor_clock.tick() == service_connection.REPLICA_DRAIN_POLL_INTERVAL
        await asyncio.wait_for(closed.wait(), timeout=1)
        count.assert_awaited_with(connection.app_socket_path)
        assert count.await_count == 2

    @pytest.mark.parametrize("connections", [1, None], ids=["in-use", "unknown"])
    async def test_drained_removal_closes_connection_after_timeout(
        self, project, service, pool, tunnel_factory, monitor_clock, monkeypatch, connections
    ):
        monkeypatch.setattr(service_connection, "REPLICA_DRAIN_GRACE_PERIOD", 5)
        monkeypatch.setattr(service_connection, "REPLICA_DRAIN_POLL_INTERVAL", 1)
        monkeypatch.setattr(service_connection, "REPLICA_DRAIN_TIMEOUT", 7)
        monkeypatch.setattr(
            service_connection,
            "_count_socket_connections",
            AsyncMock(return_value=connections),
        )
        tunnel = tunnel_factory.return_value
        closed = asyncio.Event()
        tunnel.aclose.side_effect = closed.set
        replica = service.replicas[0]
        await pool.get_or_add(project, service, replica)

        await pool.remove(replica.id, drain=True)

        assert [await monitor_clock.tick() for _ in range(2)] == [5, 1]
        tunnel.aclose.assert_not_awaited()
        assert await monitor_clock.tick() == 1
        await asyncio.wait_for(closed.wait(), timeout=1)
        assert monitor_clock.pending.empty()

    async def test_remove_all_closes_draining_connections_without_waiting(
        self, project, service, pool, tunnel_factory, monitor_clock, monkeypatch
    ):
        monkeypatch.setattr(
            service_connection, "_count_socket_connections", AsyncMock(return_value=1)
        )
        tunnel = tunnel_factory.return_value
        replica = service.replicas[0]
        await pool.get_or_add(project, service, replica)
        await pool.remove(replica.id, drain=True)
        await _yield_to_event_loop()

        await pool.remove_all()

        tunnel.aclose.assert_awaited_once()

    async def test_gateway_requests_to_service_share_client_until_it_is_removed(
        self, service, pool
    ):
        repo = GatewayProxyRepo()
        client = await get_service_replica_client(service, repo, pool)
        assert await get_service_replica_client(service, repo, pool) is client
        assert client.headers["Host"] == "service.gateway.test"

        await pool.remove_nginx_client("service.gateway.test")
        assert client.is_closed
        assert await get_service_replica_client(service, repo, pool) is not client


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/net/unix")
@pytest.mark.asyncio
class TestCountSocketConnections:
    async def test_counts_connections_accepted_on_the_socket(self):
        # A real socket, since the /proc/net/unix format is what this test is about.
        # Pyright doesn't know the test is skipped on Windows, which has no AF_UNIX.
        af_unix = socket.AF_UNIX  # pyright: ignore[reportAttributeAccessIssue]
        with TemporaryDirectory() as tmp_dir, socket.socket(af_unix) as server:
            path = Path(tmp_dir) / "replica.sock"
            server.bind(str(path))
            server.listen()
            assert await service_connection._count_socket_connections(path) == 0

            clients = [socket.socket(af_unix) for _ in range(2)]
            accepted = []
            try:
                for client in clients:
                    client.connect(str(path))
                    accepted.append(server.accept()[0])
                assert await service_connection._count_socket_connections(path) == 2
            finally:
                for sock in clients + accepted:
                    sock.close()
            assert await service_connection._count_socket_connections(path) == 0

    async def test_missing_socket_has_no_connections(self, tmp_path):
        assert await service_connection._count_socket_connections(tmp_path / "missing") == 0


class _MonitorClock:
    """Wake monitor timers explicitly, without waiting for wall-clock time."""

    def __init__(self):
        self.pending = asyncio.Queue()

    async def sleep(self, delay):
        wakeup = asyncio.get_running_loop().create_future()
        self.pending.put_nowait((delay, wakeup))
        await wakeup

    async def tick(self):
        await _yield_to_event_loop()
        delay, wakeup = self.pending.get_nowait()
        wakeup.set_result(None)
        await _yield_to_event_loop()
        return delay


def _make_tunnel():
    tunnel = create_autospec(SSHTunnel, instance=True)
    tunnel.exits = asyncio.Queue()
    tunnel.wait_closed.side_effect = tunnel.exits.get
    return tunnel


async def _yield_to_event_loop():
    ready = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(ready.set_result, None)
    await ready
