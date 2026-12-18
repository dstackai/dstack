import asyncio
import os
import random
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict, Optional

import httpx2

from dstack._internal.core.services.ssh.tunnel import (
    SSH_DEFAULT_OPTIONS,
    IPSocket,
    SocketPair,
    SSHTunnel,
    UnixSocket,
)
from dstack._internal.proxy.lib.errors import UnexpectedProxyError
from dstack._internal.proxy.lib.models import Project, Replica, Service
from dstack._internal.proxy.lib.repo import BaseProxyRepo
from dstack._internal.utils.common import get_or_error, run_async
from dstack._internal.utils.http import AsyncHTTPClient, make_async_uds_transport
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import FileContent

logger = get_logger(__name__)
OPEN_TUNNEL_TIMEOUT = 10
# Bound SSH startup work during a shared outage, without limiting service requests.
MAX_CONCURRENT_TUNNEL_RECONNECTS = 8
MAX_TUNNEL_RECONNECT_DELAY = 30
# A drained connection stays open for at least this long, since Nginx workers may still route
# requests to a removed replica for a short while after a reload.
REPLICA_DRAIN_GRACE_PERIOD = 5
REPLICA_DRAIN_POLL_INTERVAL = 1
# Upper bound for draining, e.g. if a WebSocket connection keeps the replica busy.
# Matches the default `stop_duration`, the time a job is given to stop gracefully.
REPLICA_DRAIN_TIMEOUT = 300


class ServiceClient(AsyncHTTPClient):
    """
    The client that the requests to a service share.
    """

    def build_request(self, *args, **kwargs) -> httpx2.Request:
        self.cookies.clear()  # the client is shared by all users, don't leak cookies
        return super().build_request(*args, **kwargs)


class ServiceConnection:
    """Forward a replica's HTTP traffic over SSH to a stable local Unix socket.

    Gateways supervise and reconnect the SSH process so Nginx can keep
    using the same socket path. The in-server proxy opens connections on demand.
    """

    replica: Replica
    """Replica configuration applied to this connection, including its key for future SSH opens."""

    def __init__(
        self,
        project: Project,
        service: Service,
        replica: Replica,
        reconnect_semaphore: asyncio.Semaphore,
    ) -> None:
        self.replica = replica
        self._auto_reconnect = service.domain is not None
        self._temp_dir = TemporaryDirectory()
        options = {
            **SSH_DEFAULT_OPTIONS,
            "ConnectTimeout": str(OPEN_TUNNEL_TIMEOUT),
            "ServerAliveInterval": "60",
        }
        if service.domain is not None:
            # expose socket for Nginx
            os.chmod(self._temp_dir.name, 0o755)
            options["StreamLocalBindMask"] = "0111"
        self._app_socket_path = (Path(self._temp_dir.name) / "replica.sock").absolute()
        ssh_proxies = []
        if replica.ssh_head_proxy is not None:
            ssh_head_proxy_private_key = get_or_error(replica.ssh_head_proxy_private_key)
            ssh_proxies.append((replica.ssh_head_proxy, FileContent(ssh_head_proxy_private_key)))
        if replica.ssh_proxy is not None:
            if replica.ssh_proxy_private_key is not None:
                ssh_proxies.append((replica.ssh_proxy, FileContent(replica.ssh_proxy_private_key)))
            else:
                ssh_proxies.append((replica.ssh_proxy, None))
        self._tunnel = SSHTunnel(
            destination=replica.ssh_destination,
            port=replica.ssh_port,
            ssh_proxies=ssh_proxies,
            identity=FileContent(project.ssh_private_key),
            forwarded_sockets=[
                SocketPair(
                    remote=IPSocket("localhost", replica.app_port),
                    local=UnixSocket(self._app_socket_path),
                ),
            ],
            options=options,
            background=not (self._auto_reconnect or replica.ssh_head_proxy is not None),
        )
        self._client = ServiceClient(
            transport=make_async_uds_transport(str(self._app_socket_path)),
            # The hostname in base_url is there for troubleshooting, as it may appear in
            # logs and in the Host header. The actual destination is the Unix socket.
            base_url=f"http://{replica.id}-{service.run_name}/",
            timeout=service.read_timeout,
        )
        self._is_open = asyncio.locks.Event()
        self._lifecycle_lock = asyncio.Lock()
        self._closed = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._replica_id = replica.id
        self._reconnect_semaphore = reconnect_semaphore

    @property
    def app_socket_path(self) -> Path:
        return self._app_socket_path

    async def open(self) -> None:
        async with self._lifecycle_lock:
            if self._closed:
                raise UnexpectedProxyError("Cannot open a closed service connection")
            if self._is_open.is_set():
                return
            await self._tunnel.aopen()
            if self._closed:
                # Removal may have started while SSH was connecting.
                raise UnexpectedProxyError("Service connection was removed while opening")
            self._is_open.set()
            if self._auto_reconnect or self.replica.ssh_head_proxy is not None:
                self._monitor_task = asyncio.create_task(self._monitor_tunnel())

    async def close(self) -> None:
        self._closed = True
        # Removal must finish cleaning up even if its caller is cancelled.
        cleanup = asyncio.create_task(self._close())
        cancelled = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as e:
                cancelled = e
        cleanup.result()
        if cancelled is not None:
            raise cancelled

    async def client(self) -> ServiceClient:
        await asyncio.wait_for(self._is_open.wait(), timeout=OPEN_TUNNEL_TIMEOUT)
        return self._client

    async def update_proxy_jump_key(self, replica: Replica) -> None:
        """Replace the SSH fleet's `proxy_jump` key without reopening the tunnel or HTTP client.

        Callers must preserve all fields except the `proxy_jump` private key.
        Apply the key file before replacing that configuration,
        so a failed write leaves the previous configuration available for retry.
        The replacement key is used on the next SSH open; the socket path is unchanged.
        """
        async with self._lifecycle_lock:
            if self._closed:
                raise UnexpectedProxyError("Cannot update a closed service connection")
            self._tunnel.update_proxy_identity(0, get_or_error(replica.ssh_head_proxy_private_key))
            self.replica = replica

    async def _close(self) -> None:
        async with self._lifecycle_lock:
            if self._monitor_task is not None:
                self._monitor_task.cancel()
                await asyncio.gather(self._monitor_task, return_exceptions=True)
                self._monitor_task = None
            self._is_open.clear()
            try:
                await self._client.aclose()
            finally:
                await self._tunnel.aclose()

    async def _monitor_tunnel(self) -> None:
        loop = asyncio.get_running_loop()
        retry_delay = 0
        while True:
            started_at = loop.time()
            await self._tunnel.wait_closed()
            if not self._auto_reconnect:
                # The in-server pool retains stopped replicas. Reopen only when another
                # request selects this replica, rather than retrying stopped workloads.
                async with self._lifecycle_lock:
                    self._is_open.clear()
                    await self._tunnel.aclose()
                return
            if loop.time() - started_at >= MAX_TUNNEL_RECONNECT_DELAY:
                retry_delay = 0
            logger.warning("SSH tunnel to replica %s exited, reconnecting", self._replica_id)
            # Reap any surviving ProxyCommand children before opening a replacement.
            await self._tunnel.aclose()
            while True:
                if retry_delay:
                    await asyncio.sleep(random.uniform(retry_delay / 2, retry_delay))
                # Back off failed starts and tunnels that repeatedly exit just after startup.
                retry_delay = min(max(1, retry_delay * 2), MAX_TUNNEL_RECONNECT_DELAY)
                try:
                    async with self._reconnect_semaphore:
                        # Keep the socket path configured in Nginx. SSH replaces stale sockets.
                        await self._tunnel.aopen()
                except Exception as e:
                    logger.warning("Could not reconnect to replica %s: %s", self._replica_id, e)
                else:
                    logger.info("SSH tunnel to replica %s reconnected", self._replica_id)
                    break


class ServiceConnectionPool:
    def __init__(self) -> None:
        # TODO(#2238): remove connections to stopped replicas in-server
        self.connections: Dict[str, ServiceConnection] = {}
        self._draining: set[asyncio.Task] = set()
        self._reconnect_semaphore = asyncio.Semaphore(MAX_CONCURRENT_TUNNEL_RECONNECTS)
        self._nginx_clients: Dict[str, ServiceClient] = {}
        """Clients that forward requests to services via Nginx, by service domain.
        Only used on gateways."""

    async def get(self, replica_id: str) -> Optional[ServiceConnection]:
        return self.connections.get(replica_id)

    async def get_or_add(
        self, project: Project, service: Service, replica: Replica
    ) -> ServiceConnection:
        connection = self.connections.get(replica.id)
        if connection is not None:
            if (
                replica.ssh_head_proxy is not None
                and connection.replica.ssh_head_proxy_private_key
                != replica.ssh_head_proxy_private_key
                and connection.replica.model_copy(
                    update={"ssh_head_proxy_private_key": replica.ssh_head_proxy_private_key}
                )
                == replica
            ):
                await connection.update_proxy_jump_key(replica)
            if service.domain is None and replica.ssh_head_proxy is not None:
                await connection.open()
            return connection
        connection = ServiceConnection(project, service, replica, self._reconnect_semaphore)
        self.connections[replica.id] = connection
        try:
            await connection.open()
        except BaseException:
            if self.connections.get(replica.id) is connection:
                self.connections.pop(replica.id)
            try:
                await connection.close()
            except Exception:
                logger.exception("Error closing failed connection to replica %s", replica.id)
            raise
        return connection

    async def remove(self, replica_id: str, drain: bool = False) -> None:
        """
        Remove the replica's connection from the pool and close it.

        With `drain`, return right away and close the connection in the background once nothing
        is connected to its socket, so that requests already sent to the replica can finish.
        The caller must stop routing requests to the socket first, e.g. by reloading Nginx.
        """
        connection = self.connections.pop(replica_id, None)
        if connection is None:
            return
        if not drain:
            await connection.close()
            return
        task = asyncio.create_task(_close_after_drain(connection))
        # The event loop only keeps weak references to tasks
        self._draining.add(task)
        task.add_done_callback(self._draining.discard)

    async def drain(self) -> None:
        """Close all replica tunnels after their in-flight requests finish."""
        replica_ids = list(self.connections)
        await asyncio.gather(*(self.remove(replica_id, drain=True) for replica_id in replica_ids))
        draining = list(self._draining)
        if draining:
            await asyncio.gather(*draining)

    async def remove_all(self) -> None:
        draining = list(self._draining)
        for task in draining:
            task.cancel()  # closes the connection without waiting for the drain
        await asyncio.gather(*draining, return_exceptions=True)
        replica_ids = list(self.connections)
        results = await asyncio.gather(
            *(self.remove(replica_id) for replica_id in replica_ids), return_exceptions=True
        )
        for i, exc in enumerate(results):
            if isinstance(exc, Exception):
                logger.error(
                    "Error removing connection to service replica %s: %s", replica_ids[i], exc
                )
        for domain in list(self._nginx_clients):
            await self.remove_nginx_client(domain)

    def get_nginx_client(self, service: Service) -> ServiceClient:
        """
        Returns the client that forwards requests to the service via Nginx.
        All requests to the service share the client, so that their connections are reused.
        """
        domain = service.domain_safe
        client = self._nginx_clients.get(domain)
        if client is None:
            client = self._nginx_clients[domain] = ServiceClient(
                base_url="http://127.0.0.1",
                headers={"Host": domain},
                timeout=service.read_timeout,
                # Each request in flight holds a connection, and their number is not limited.
                limits=httpx2.Limits(max_connections=None, max_keepalive_connections=20),
            )
        return client

    async def remove_nginx_client(self, domain: str) -> None:
        client = self._nginx_clients.pop(domain, None)
        if client is not None:
            await client.aclose()


async def get_service_replica_client(
    service: Service, repo: BaseProxyRepo, service_conn_pool: ServiceConnectionPool
) -> httpx2.AsyncClient:
    """
    `service` must have at least one replica
    """
    if service.domain is not None:
        # Forward to Nginx so that requests are visible to StatsCollector in the access log
        return service_conn_pool.get_nginx_client(service)
    # Nginx not available, forward directly to the tunnel
    replica = random.choice(service.replicas)
    connection = await service_conn_pool.get(replica.id)
    if connection is None or replica.ssh_head_proxy is not None:
        project = await repo.get_project(service.project_name)
        if project is None:
            raise UnexpectedProxyError(
                f"Expected to find project {service.project_name} but could not"
            )
        connection = await service_conn_pool.get_or_add(project, service, replica)
    return await connection.client()


async def _close_after_drain(connection: ServiceConnection) -> None:
    replica_id = connection.replica.id
    try:
        if await _wait_until_idle(connection.app_socket_path):
            logger.debug("Connection to replica %s is drained, closing", replica_id)
        else:
            logger.warning(
                "Connection to replica %s is still in use after %ss, closing",
                replica_id,
                REPLICA_DRAIN_TIMEOUT,
            )
    finally:
        try:
            await connection.close()
        except Exception:
            logger.exception("Error closing drained connection to replica %s", replica_id)


async def _wait_until_idle(socket_path: Path) -> bool:
    """
    Wait until nothing is connected to the Unix socket, for at most `REPLICA_DRAIN_TIMEOUT`.

    Returns whether the socket became idle in time.
    """
    await asyncio.sleep(REPLICA_DRAIN_GRACE_PERIOD)
    waited = REPLICA_DRAIN_GRACE_PERIOD
    # `None` means the connections cannot be counted, so wait for the timeout
    while await _count_socket_connections(socket_path) != 0:
        if waited >= REPLICA_DRAIN_TIMEOUT:
            return False
        await asyncio.sleep(REPLICA_DRAIN_POLL_INTERVAL)
        waited += REPLICA_DRAIN_POLL_INTERVAL
    return True


# `SS_CONNECTED`, the state of a connected socket in `/proc/net/unix`
_SS_CONNECTED = "03"


async def _count_socket_connections(socket_path: Path) -> Optional[int]:
    """
    Count the connections accepted on a listening Unix socket, or return `None` if they cannot
    be counted.

    Accepted connections are listed in `/proc/net/unix` with the listening socket's path
    and the connected state. Linux-only, like the gateway. Not `psutil.net_connections()`:
    it reports no state for Unix sockets, so it cannot tell connections from the listener.
    """
    try:
        table = await run_async(Path("/proc/net/unix").read_text)
    except OSError:
        return None
    path = str(socket_path)
    count = 0
    # Columns: Num RefCount Protocol Flags Type St Inode [Path]
    for line in table.splitlines()[1:]:
        fields = line.split(maxsplit=7)
        if len(fields) == 8 and fields[7] == path and fields[5] == _SS_CONNECTED:
            count += 1
    return count
