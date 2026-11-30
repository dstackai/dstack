import ssl
from typing import Union

import httpx2
import pytest

from dstack._internal.utils import http
from dstack._internal.utils.http import USER_AGENT, AsyncHTTPClient, HTTPClient


class TestHTTPClient:
    def test_sends_dstack_user_agent(self):
        transport = httpx2.MockTransport(_echo_user_agent)
        with HTTPClient(timeout=5, transport=transport) as client:
            assert client.get("http://test/").text == USER_AGENT

    def test_keeps_user_agent_from_headers(self):
        transport = httpx2.MockTransport(_echo_user_agent)
        with HTTPClient(
            timeout=5, transport=transport, headers={"user-agent": "custom"}
        ) as client:
            assert client.get("http://test/").text == "custom"

    def test_uses_default_ssl_context(self, monkeypatch: pytest.MonkeyPatch):
        ctx = ssl.create_default_context()
        monkeypatch.setattr(http, "get_default_ssl_context", lambda: ctx)
        assert _get_ssl_context(HTTPClient(timeout=5)) is ctx

    @pytest.mark.parametrize("verify", [False, ssl.create_default_context()])
    def test_keeps_explicit_verify(
        self, monkeypatch: pytest.MonkeyPatch, verify: Union[ssl.SSLContext, bool]
    ):
        monkeypatch.setattr(http, "get_default_ssl_context", _fail)
        ctx = _get_ssl_context(HTTPClient(timeout=5, verify=verify))
        if isinstance(verify, ssl.SSLContext):
            assert ctx is verify
        else:
            assert ctx.verify_mode == ssl.CERT_NONE

    def test_does_not_build_ssl_context_with_transport(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(http, "get_default_ssl_context", _fail)
        HTTPClient(timeout=5, transport=httpx2.MockTransport(_echo_user_agent))


class TestAsyncHTTPClient:
    @pytest.mark.asyncio
    async def test_sends_dstack_user_agent(self):
        async def handler(request: httpx2.Request) -> httpx2.Response:
            return _echo_user_agent(request)

        async with AsyncHTTPClient(timeout=5, transport=httpx2.MockTransport(handler)) as client:
            assert (await client.get("http://test/")).text == USER_AGENT

    def test_uses_default_ssl_context(self, monkeypatch: pytest.MonkeyPatch):
        ctx = ssl.create_default_context()
        monkeypatch.setattr(http, "get_default_ssl_context", lambda: ctx)
        assert _get_ssl_context(AsyncHTTPClient(timeout=5)) is ctx


def _echo_user_agent(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, text=request.headers["User-Agent"])


def _fail() -> ssl.SSLContext:
    raise AssertionError("unexpected call")


def _get_ssl_context(client: Union[httpx2.Client, httpx2.AsyncClient]) -> ssl.SSLContext:
    return client._transport._pool._ssl_context  # type: ignore[attr-defined]


class TestMakeUDSTransport:
    def test_does_not_load_ca_certificates(self):
        sync_ctx = http.make_uds_transport("/tmp/test.sock")._pool._ssl_context  # type: ignore[attr-defined]
        async_ctx = http.make_async_uds_transport("/tmp/test.sock")._pool._ssl_context  # type: ignore[attr-defined]
        for ctx in (sync_ctx, async_ctx):
            assert ctx is not None
            assert ctx.verify_mode == ssl.CERT_NONE
            assert ctx.cert_store_stats()["x509_ca"] == 0
