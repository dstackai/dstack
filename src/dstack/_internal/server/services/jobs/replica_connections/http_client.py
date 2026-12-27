"""SSH-tunneled async HTTP client to a job's service port (same path as probes)."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from httpx2 import AsyncClient, Response

from dstack._internal.core.errors import DstackError
from dstack._internal.server.models import JobModel
from dstack._internal.server.services.jobs.replica_connections.tunnel import (
    get_service_replica_tunnel,
)
from dstack._internal.utils.http import AsyncHTTPClient, make_async_uds_transport

# Callers pass longer per-request timeouts where needed.
_TIMEOUT = 5

_DEFAULT_LIMITED_REQUEST_TIMEOUT = 10.0


@asynccontextmanager
async def get_service_replica_http_client_over_uds(
    uds_path: Path,
) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncHTTPClient(
        transport=make_async_uds_transport(str(uds_path)), timeout=_TIMEOUT
    ) as client:
        yield client


@asynccontextmanager
async def get_service_replica_client(
    job: JobModel,
) -> AsyncGenerator[AsyncClient, None]:
    async with get_service_replica_tunnel(job) as uds_path:
        async with get_service_replica_http_client_over_uds(uds_path) as client:
            yield client


class ResponseTooLargeError(DstackError):
    pass


async def request_limited(
    client: AsyncClient,
    method: str,
    url: str,
    *,
    max_response_bytes: int,
    json_body: Optional[dict] = None,
    timeout: float = _DEFAULT_LIMITED_REQUEST_TIMEOUT,
) -> tuple[int, bytes]:
    """
    Makes a request to a replica, which is not trusted to bound its responses.

    Returns:
        The status code and the response body.

    Raises:
        ResponseTooLargeError: the response body is larger than `max_response_bytes`.
        httpx2.RequestError: the request failed.
    """
    kwargs: dict[str, Any] = {"timeout": timeout}
    if json_body is not None:
        kwargs["json"] = json_body
    async with client.stream(method, url, **kwargs) as resp:
        cl = resp.headers.get("content-length")
        if cl is not None:
            try:
                if int(cl) > max_response_bytes:
                    raise ResponseTooLargeError()
            except ValueError:
                pass
        body = await _stream_response_body_bytes(resp, max_response_bytes)
        return resp.status_code, body


def format_response_body(body: bytes) -> str:
    """Formats a response body for logging, truncating it if it's long."""
    if len(body) <= _MAX_FORMATTED_RESPONSE_BODY_BYTES:
        return repr(body)
    return f"{body[:_MAX_FORMATTED_RESPONSE_BODY_BYTES]!r}... ({len(body)} bytes total)"


_MAX_FORMATTED_RESPONSE_BODY_BYTES = 1024


async def _stream_response_body_bytes(resp: Response, max_bytes: int) -> bytes:
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ResponseTooLargeError()
    return bytes(buf)
