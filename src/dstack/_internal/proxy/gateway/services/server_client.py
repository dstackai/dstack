import datetime
import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Container, Dict, List

import httpx2

from dstack._internal.utils.http import AsyncHTTPClient, make_async_uds_transport

logger = logging.getLogger(__name__)
BASE_URL = "http://dstack/"  # any hostname will work
TIMEOUT = 5


@dataclass
class CachedClientInfo:
    """HTTP client and connection-failure history for one server, owned by HTTPMultiClient."""

    client: httpx2.AsyncClient
    socket: Path
    connect_errors: List[datetime.datetime] = field(default_factory=lambda: [])
    requests_in_flight: int = 0
    evicted: bool = False
    """Set once removed from the cache. The client is closed when no requests are in flight."""

    def seems_disconnected(self) -> bool:
        # Only ConnectError is recorded; a returned HTTP response clears this history.
        if len(self.connect_errors) < 2:
            return False
        return self.connect_errors[-1] - self.connect_errors[0] >= datetime.timedelta(minutes=2)


class HTTPMultiClient(AsyncHTTPClient):
    """Gateway HTTP client for uncached project-access checks against dstack-server.

    GatewayProxyAuthProvider uses this client and owns authorization decisions and
    their cache. Return the server's HTTP response, including error statuses. Raise
    httpx2.RequestError when no connected server can complete the request.
    """

    def __init__(self, sockets_dir: Path):
        # Sends nothing itself, so it needs no SSL context.
        super().__init__(base_url=BASE_URL, timeout=TIMEOUT, verify=False)
        self._sockets_dir = sockets_dir.expanduser()
        self._clients_cache: Dict[str, CachedClientInfo] = {}

    async def send(self, request: httpx2.Request, *args, **kwargs) -> httpx2.Response:
        errors: List[httpx2.RequestError] = []
        sockets = list(self._sockets_dir.glob("*.sock"))
        await self._evict_clients(stems_to_keep={s.stem for s in sockets})
        # Each socket forwards to a server replica; shuffle to distribute auth checks.
        random.shuffle(sockets)

        # Try another replica after request errors; HTTP error responses are returned.
        for socket in sockets:
            client = self._get_client(socket)
            client.requests_in_flight += 1
            try:
                resp = await client.client.send(request, *args, **kwargs)
                client.connect_errors = []
                return resp
            except httpx2.ConnectError:
                client.connect_errors.append(datetime.datetime.now())
                if client.seems_disconnected():
                    logging.debug(
                        "Removing socket %s after several failed connection attempts",
                        client.socket,
                    )
                    client.socket.unlink()
            except httpx2.RequestError as e:
                errors.append(e)
                logger.warning("Request failed with socket %s: %r", client.socket, e)
            finally:
                client.requests_in_flight -= 1
                await self._close_client_if_unused(client)

        msg = f"Cannot request {request.url.path}: "
        if not sockets:
            msg += f"no sockets found in {self._sockets_dir}"
        elif not errors:
            msg += f"all {len(sockets)} socket(s) in {self._sockets_dir} are disconnected"
        else:
            msg += f"{len(errors)} socket(s) failed. Last error: {errors[-1]!r}"
        raise httpx2.RequestError(msg, request=request)

    async def aclose(self) -> None:
        await self._evict_clients(stems_to_keep=())
        await super().aclose()

    def _get_client(self, socket: Path) -> CachedClientInfo:
        client = self._clients_cache.get(socket.stem)
        if client is None:
            client = self._clients_cache[socket.stem] = self._make_client(socket)
        return client

    @staticmethod
    def _make_client(socket: Path) -> CachedClientInfo:
        client = AsyncHTTPClient(
            transport=make_async_uds_transport(str(socket.absolute())),
            base_url=BASE_URL,
            # Unused: the requests come from the outer client with its timeout.
            timeout=TIMEOUT,
        )
        return CachedClientInfo(
            client=client,
            socket=socket,
        )

    async def _evict_clients(self, stems_to_keep: Container[str]) -> None:
        # Remove all evicted clients before awaiting, so that concurrent calls don't race.
        evicted = [
            self._clients_cache.pop(stem)
            for stem in list(self._clients_cache)
            if stem not in stems_to_keep
        ]
        for info in evicted:
            info.evicted = True
            await self._close_client_if_unused(info)

    @staticmethod
    async def _close_client_if_unused(info: CachedClientInfo) -> None:
        # Closing a client under an in-flight request can fail that request with an error
        # other than httpx2.RequestError, which would bypass failover to other replicas.
        if info.evicted and info.requests_in_flight == 0:
            await info.client.aclose()
