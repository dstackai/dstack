import contextlib
import shutil
import uuid
from pathlib import Path
from typing import AsyncGenerator, Optional

import aiorwlock

from dstack._internal.core.errors import GatewayError
from dstack._internal.core.services.ssh.tunnel import (
    SSH_DEFAULT_OPTIONS,
    IPSocket,
    SocketPair,
    SSHTunnel,
    UnixSocket,
)
from dstack._internal.proxy.gateway.const import (
    PROXY_PORT_ON_GATEWAY,
    SERVER_CONNECTIONS_DIR_ON_GATEWAY,
)
from dstack._internal.proxy.gateway.schemas.stats import PerWindowStats
from dstack._internal.server import settings
from dstack._internal.server.services.gateways.client import GatewayClient
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import FileContent, make_tmp_symlink_to_dir

logger = get_logger(__name__)


def _get_connections_dir() -> Path:
    return settings.SERVER_DIR_PATH / "gateway-connections"


class GatewayConnection:
    """
    `GatewayConnection` instances persist for the lifetime of the gateway replica.

    The `GatewayConnection.tunnel` is responsible for establishing a bidirectional tunnel with the
    gateway replica. The local tunnel is used for the gateway replica management.
    The reverse tunnel is used for authorizing dstack tokens.
    """

    def __init__(self, ip_address: str, id_rsa: str, server_port: int):
        self._lock = aiorwlock.RWLock()
        self.stats: dict[tuple[str, str], PerWindowStats] = {}
        self.ip_address = ip_address
        self.server_port = server_port
        # a persistent connection_dir is needed to discover and close leftover connections
        # in case of server restarts w/o graceful shutdown
        self.connection_dir = _get_connections_dir() / ip_address
        # connection_dir can have a long path that won't be accepted by the ssh command,
        # so we create a short temporary symlink
        self.temp_dir, self.connection_symlink_dir = make_tmp_symlink_to_dir(
            self.connection_dir, "connection"
        )
        self.gateway_socket_path = self.connection_symlink_dir / "gateway.sock"
        self.tunnel = SSHTunnel(
            destination=f"ubuntu@{ip_address}",
            identity=FileContent(id_rsa),
            control_sock_path=self.connection_symlink_dir / "control.sock",
            options={
                **SSH_DEFAULT_OPTIONS,
                "ConnectTimeout": "1",
                "ServerAliveInterval": "60",
            },
            forwarded_sockets=[
                SocketPair(
                    local=UnixSocket(path=self.gateway_socket_path),
                    remote=IPSocket(host="localhost", port=PROXY_PORT_ON_GATEWAY),
                ),
            ],
            # reverse_forwarded_sockets are added later in .open()
        )
        self.tunnel_id = uuid.uuid4()
        self._client = GatewayClient(uds=str(self.gateway_socket_path))
        self._closed = False

    async def check_or_restart(self) -> bool:
        async with self._lock.writer_lock:
            if self._closed:
                return False
            if not await self.tunnel.acheck():
                logger.info("Connection to gateway %s is down, restarting", self.ip_address)
                await self._open_tunnel()
                return True
        return False

    async def open(self, close_existing_tunnel: bool = False) -> None:
        async with self._lock.writer_lock:
            if self._closed:
                raise GatewayError(f"Connection to gateway {self.ip_address} is closed")
            if close_existing_tunnel:
                # Close remaining tunnel if previous server process died w/o graceful shutdown
                if await self.tunnel.acheck():
                    await self.tunnel.aclose()
            await self._open_tunnel()

    async def _open_tunnel(self) -> None:
        self.connection_dir.mkdir(parents=True, exist_ok=True)
        remote_socket_path = f"{SERVER_CONNECTIONS_DIR_ON_GATEWAY}/{self.tunnel_id}.sock"

        # open w/o reverse forwarding and make sure reverse forwarding will be possible
        self.tunnel.reverse_forwarded_sockets = []
        await self.tunnel.aopen()
        await self.tunnel.aexec(f"mkdir -p {SERVER_CONNECTIONS_DIR_ON_GATEWAY}")
        await self.tunnel.aexec(f"rm -f {remote_socket_path}")

        # add reverse forwarding
        self.tunnel.reverse_forwarded_sockets = [
            SocketPair(
                local=IPSocket(host="localhost", port=self.server_port),
                remote=UnixSocket(path=remote_socket_path),
            ),
        ]
        await self.tunnel.aopen()

    async def close(self) -> None:
        async with self._lock.writer_lock:
            self._closed = True
            await self._client.aclose()
            await self.tunnel.aclose()
            shutil.rmtree(self.connection_dir, ignore_errors=True)

    async def try_collect_stats(self) -> None:
        if not self._client.is_server_ready:
            return

        async with self._lock.writer_lock:
            if self._closed:
                return
            stats = {}
            for service in await self._client.collect_stats():
                logger.debug(
                    "%s/%s stats: %s", service.project_name, service.run_name, service.stats
                )
                stats[(service.project_name, service.run_name)] = service.stats
            self.stats = stats

    async def get_stats(self, project_name: str, run_name: str) -> Optional[PerWindowStats]:
        async with self._lock.reader_lock:
            return self.stats.get((project_name, run_name))

    @contextlib.asynccontextmanager
    async def client(self) -> AsyncGenerator[GatewayClient, None]:
        async with self._lock.reader_lock:
            if self._closed:
                raise GatewayError(f"Connection to gateway {self.ip_address} is closed")
            yield self._client
