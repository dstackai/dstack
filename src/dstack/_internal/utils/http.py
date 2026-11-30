import ssl
from collections.abc import Mapping
from typing import Optional, Union

import httpx2

from dstack import version
from dstack._internal.utils.tls import get_default_ssl_context

USER_AGENT = f"dstack/{version.__version__}"

# The httpx2 default.
_DEFAULT_LIMITS = httpx2.Limits(max_connections=100, max_keepalive_connections=20)


class HTTPClient(httpx2.Client):
    """
    The base class for dstack's sync HTTP clients: an `httpx2.Client` with dstack defaults.

    `timeout` is required: a number sets the connect, read, write, and pool timeouts, each of
    which limits one wait (e.g. for the next response bytes), not the whole request.
    `verify=True` trusts the system CA certificates, or the certifi bundle on systems without
    them (see `get_default_ssl_context()`). Requests send `User-Agent: dstack/<version>` unless
    `headers` set another one. Redirects are not followed by default, as in httpx2.
    """

    def __init__(
        self,
        *,
        base_url: str = "",
        headers: Optional[Mapping[str, str]] = None,
        timeout: Union[httpx2.Timeout, float, None],
        verify: Union[ssl.SSLContext, bool] = True,
        follow_redirects: bool = False,
        limits: httpx2.Limits = _DEFAULT_LIMITS,
        transport: Optional[httpx2.BaseTransport] = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            headers=_get_headers(headers),
            timeout=timeout,
            verify=_get_verify(verify, transport),
            follow_redirects=follow_redirects,
            limits=limits,
            transport=transport,
        )


class AsyncHTTPClient(httpx2.AsyncClient):
    """
    The base class for dstack's async HTTP clients: an `httpx2.AsyncClient` with the same
    defaults as `HTTPClient`.
    """

    def __init__(
        self,
        *,
        base_url: str = "",
        headers: Optional[Mapping[str, str]] = None,
        timeout: Union[httpx2.Timeout, float, None],
        verify: Union[ssl.SSLContext, bool] = True,
        follow_redirects: bool = False,
        limits: httpx2.Limits = _DEFAULT_LIMITS,
        transport: Optional[httpx2.AsyncBaseTransport] = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            headers=_get_headers(headers),
            timeout=timeout,
            verify=_get_verify(verify, transport),
            follow_redirects=follow_redirects,
            limits=limits,
            transport=transport,
        )


def make_uds_transport(path: str) -> httpx2.HTTPTransport:
    """
    Returns a transport for plain HTTP over a Unix socket. It builds no SSL context: with the
    default `verify=True`, httpx2 would load the CA certificates for every transport.
    """
    return httpx2.HTTPTransport(uds=path, verify=False)


def make_async_uds_transport(path: str) -> httpx2.AsyncHTTPTransport:
    """The async version of `make_uds_transport()`."""
    return httpx2.AsyncHTTPTransport(uds=path, verify=False)


def _get_headers(headers: Optional[Mapping[str, str]]) -> httpx2.Headers:
    result = httpx2.Headers({"User-Agent": USER_AGENT})
    if headers is not None:
        result.update(headers)  # case-insensitive, so a caller's user-agent replaces ours
    return result


def _get_verify(
    verify: Union[ssl.SSLContext, bool],
    transport: Union[httpx2.BaseTransport, httpx2.AsyncBaseTransport, None],
) -> Union[ssl.SSLContext, bool]:
    # httpx2 ignores `verify` when given a transport, so don't build a context for nothing.
    if verify is True and transport is None:
        return get_default_ssl_context()
    return verify
