import datetime
import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Container, Dict, Generator, List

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
        clients_count = 0

        # Try another replica after request errors; HTTP error responses are returned.
        for clients_count, client in enumerate(self._iter_clients_rand(), start=1):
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

        msg = f"Cannot request {request.url.path}: "
        if not clients_count:
            msg += f"no sockets found in {self._sockets_dir}"
        elif not errors:
            msg += f"all {clients_count} socket(s) in {self._sockets_dir} are disconnected"
        else:
            msg += f"{len(errors)} socket(s) failed. Last error: {errors[-1]!r}"
        raise httpx2.RequestError(msg, request=request)

    def _iter_clients_rand(self) -> Generator[CachedClientInfo, None, None]:
        sockets = list(self._sockets_dir.glob("*.sock"))
        self._evict_clients(stems_to_keep={s.stem for s in sockets})
        # Each socket forwards to a server replica; shuffle to distribute auth checks.
        random.shuffle(sockets)

        for socket in sockets:
            if socket.stem in self._clients_cache:
                cached_client = self._clients_cache[socket.stem]
            else:
                cached_client = self._clients_cache[socket.stem] = self._make_client(socket)
            yield cached_client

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

    def _evict_clients(self, stems_to_keep: Container[str]) -> None:
        self._clients_cache = {
            stem: client for stem, client in self._clients_cache.items() if stem in stems_to_keep
        }
